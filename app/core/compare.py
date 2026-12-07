"""新旧合计引用核对引擎（流式版）。

核对对象是归一化后的明细键 ``(水厂号, 月份, 指标)``：

- 两份工作簿的明细索引（:class:`~app.core.workbook.KeyIndex`）常驻内存，
  提供“坐标 -> 规范键”的映射；
- 每个合计项的引用矩形仍按批次展开坐标，但引用键只落成一张紧凑的
  全局 gid 位图（两版索引共享的键空间），不一次性持有整组键；
- 差异在扫描位图时逐键产出：计数、每项每类前 200 个预览键留在
  :class:`ItemResult`，全量差异通过 ``diff_sink`` 边算边写 CSV，
  处理差异时内存中只有当前批次与位图。

状态判定与业务规则与旧版一致：集合差集 + 重复键/缺项/公式/越界 -> 待复核。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .formula import RectRange
from .layout import iter_batches
from .workbook import KeyIndex, WorkbookBundle

# 状态
OK = "一致"
MISSING = "漏计"
EXTRA = "多计"
BOTH = "漏计+多计"
REVIEW = "待复核"
OLD_ONLY = "新版缺项"

# CSV“差异类型”列取值（保持原有中文列值）
KIND_MISSING = "漏计"
KIND_EXTRA = "多计"

DEFAULT_BATCH = 20000
# 页面上每个清单最多展示的明细键，完整清单走 CSV 下载
MAX_WEB_KEYS = 200


class DiffSink(Protocol):
    """全量差异接收器：引擎每发现一个差异键就回调一次，由实现方流式落盘。"""

    def write_diff(self, number: str, kind: str, key: tuple[str, str, str]) -> None: ...


@dataclass
class ItemResult:
    number: str
    status: str = REVIEW
    old_row: int | None = None
    new_row: int | None = None
    old_formula: str | None = None
    new_formula: str | None = None
    old_count: int = 0          # 旧版引用矩形触及的去重明细键数
    new_count: int = 0          # 新版引用矩形触及的去重明细键数
    missing_count: int = 0      # 旧引用、新未引用的键总数（新版漏计，全量）
    extra_count: int = 0        # 新引用、旧未引用的键总数（新版多计，全量）
    # 仅保留页面前 preview_limit 个键（默认 200）；小结果集时即全量
    missing_keys: list = field(default_factory=list)
    extra_keys: list = field(default_factory=list)
    review_reasons: list = field(default_factory=list)
    range_error: str | None = None


@dataclass
class CompareReport:
    old_detail_sheet: str
    new_detail_sheet: str
    old_orientation: str
    new_orientation: str
    item_results: list  # list[ItemResult]
    old_stats: dict
    new_stats: dict
    global_warnings: list

    @property
    def summary(self) -> dict:
        counts = {OK: 0, MISSING: 0, EXTRA: 0, BOTH: 0, REVIEW: 0, OLD_ONLY: 0}
        for item in self.item_results:
            counts[item.status] = counts.get(item.status, 0) + 1
        return counts


class KeySpace:
    """把两版索引里的规范键合并成统一的 gid 空间。

    键元组本身复用各 :class:`KeyIndex` 已持有的规范对象，这里只额外维护
    一张 ``键 -> gid`` 映射和 ``gid -> 键`` 列表，供每项的紧凑位图比较。
    """

    def __init__(self, *indexes: KeyIndex) -> None:
        self.key_to_gid: dict[tuple[str, str, str], int] = {}
        self.gid_to_key: list[tuple[str, str, str]] = []
        for index in indexes:
            for key in index.id_to_key.values():
                if key not in self.key_to_gid:
                    self.key_to_gid[key] = len(self.gid_to_key)
                    self.gid_to_key.append(key)

    def gid_of(self, key: tuple[str, str, str]) -> int:
        return self.key_to_gid[key]

    def __len__(self) -> int:
        return len(self.gid_to_key)


def collect_range_keys(
    rect: RectRange, layout, index: KeyIndex, batch_size: int = DEFAULT_BATCH
) -> tuple[set, list]:
    """把引用矩形分批展开为明细键集合（保留的兼容工具函数）。

    空值格同样计入（坐标在数据区内即有键）；落在明细标签区域之外的格子
    记录为越界坐标列表。返回 (键集合, 越界坐标列表)。主核对流程为控制内存
    改用 :func:`_mark_rect` 的位图路径，本函数供小范围调用/测试使用。
    """
    keys: set = set()
    out_of_range: list = []
    for batch in iter_batches(rect.coords(), batch_size):
        for row, col in batch:
            if row > layout.max_row or col > layout.max_col:
                out_of_range.append((row, col))
                continue
            item_id = index.id_of_coord(row, col)
            if item_id is None:
                out_of_range.append((row, col))
            else:
                keys.add(index.key_of_id(item_id))
    return keys, out_of_range


def _mark_rect(
    rect: RectRange,
    layout,
    index: KeyIndex,
    space: KeySpace,
    marks: bytearray,
    batch_size: int,
) -> tuple[int, int]:
    """分批展开矩形并在 gid 位图上标记触及的键。

    只保留当前批次的坐标；``marks`` 是紧凑的成员位图（每个 gid 1 字节），
    重复坐标/重复键只标记一次。返回 (去重键数, 越界格数)。
    """
    distinct = 0
    bad = 0
    for batch in iter_batches(rect.coords(), batch_size):
        for row, col in batch:
            if row > layout.max_row or col > layout.max_col:
                bad += 1
                continue
            item_id = index.id_of_coord(row, col)
            if item_id is None:
                bad += 1
                continue
            key = index.key_of_id(item_id)
            gid = space.gid_of(key)
            if not marks[gid]:
                marks[gid] = 1
                distinct += 1
    return distinct, bad


def compare_bundles(
    old: WorkbookBundle,
    new: WorkbookBundle,
    batch_size: int = DEFAULT_BATCH,
    *,
    diff_sink: DiffSink | None = None,
    preview_limit: int | None = MAX_WEB_KEYS,
) -> CompareReport:
    """核对两份工作簿的全部配对合计项。

    ``diff_sink`` 给定时，全量漏计/多计键会在核对过程中流式回调
    （例如直接写 CSV），本函数不再为单个合计项累积全量差异；
    :attr:`ItemResult.missing_keys` / ``extra_keys`` 只保留前
    ``preview_limit`` 个预览键（``None`` 表示保留全部，供离线小数据调用）。
    """
    old_by_number = {item.number: item for item in old.items}
    new_by_number = {item.number: item for item in new.items}
    warnings: list[str] = []

    if old.index.duplicate_keys:
        warnings.append(
            f"旧版明细存在 {len(old.index.duplicate_keys)} 个不唯一明细键"
            "（水厂号+月份+指标重复），相关合计项标记待复核"
        )
    if new.index.duplicate_keys:
        warnings.append(
            f"新版明细存在 {len(new.index.duplicate_keys)} 个不唯一明细键"
            "（水厂号+月份+指标重复），相关合计项标记待复核"
        )
    if old.index.non_numeric:
        warnings.append(f"旧版明细有 {len(old.index.non_numeric)} 个非数值格（不影响引用核对）")
    if new.index.non_numeric:
        warnings.append(f"新版明细有 {len(new.index.non_numeric)} 个非数值格（不影响引用核对）")

    space = KeySpace(old.index, new.index)
    space_size = len(space)

    results: list[ItemResult] = []
    all_numbers = list(old_by_number)  # 以旧版编号顺序为主线
    for number in new_by_number:
        if number not in old_by_number:
            all_numbers.append(number)

    for number in all_numbers:
        old_item = old_by_number.get(number)
        new_item = new_by_number.get(number)

        if new_item is None:
            results.append(ItemResult(
                number=number, status=OLD_ONLY,
                old_row=old_item.row, old_formula=old_item.formula,
                review_reasons=["新版合计页缺少该编号合计项"],
            ))
            continue
        if old_item is None:
            results.append(ItemResult(
                number=number, status=REVIEW,
                new_row=new_item.row, new_formula=new_item.formula,
                review_reasons=["旧版合计页缺少该编号合计项，无法配对核对"],
            ))
            continue

        result = ItemResult(
            number=number,
            old_row=old_item.row,
            new_row=new_item.row,
            old_formula=old_item.formula,
            new_formula=new_item.formula,
        )

        # 公式无法识别 -> 待复核
        if old_item.error:
            result.review_reasons.append(f"旧版公式无法识别：{old_item.error}")
        if new_item.error:
            result.review_reasons.append(f"新版公式无法识别：{new_item.error}")

        old_marks = bytearray(space_size)
        new_marks = bytearray(space_size)
        old_bad = 0
        new_bad = 0

        if old_item.parsed is not None:
            result.old_count, old_bad = _mark_rect(
                old_item.parsed, old.layout, old.index, space,
                old_marks, batch_size,
            )
            if old_bad:
                result.review_reasons.append(
                    f"旧版引用范围有 {old_bad} 个格子落在明细标签区域之外"
                )
        if new_item.parsed is not None:
            result.new_count, new_bad = _mark_rect(
                new_item.parsed, new.layout, new.index, space,
                new_marks, batch_size,
            )
            if new_bad:
                result.review_reasons.append(
                    f"新版引用范围有 {new_bad} 个格子落在明细标签区域之外"
                )

        # 重复键判定基于两版索引的“全局重复键集合”：只要引用矩形触及该键
        # （哪怕另一处重复坐标在本矩形之外），该合计项即待复核。
        touched_dup_old = 0
        touched_dup_new = 0
        for gid, key in enumerate(space.gid_to_key):
            if old_marks[gid] and key in old.index.duplicate_keys:
                touched_dup_old += 1
            if new_marks[gid] and key in new.index.duplicate_keys:
                touched_dup_new += 1
        if touched_dup_old:
            result.review_reasons.append(
                f"旧版引用触及 {touched_dup_old} 个不唯一明细键"
                "（该键在旧版明细中存在重复，重复位置可能不在本引用范围内）"
            )
        if touched_dup_new:
            result.review_reasons.append(
                f"新版引用触及 {touched_dup_new} 个不唯一明细键"
                "（该键在新版明细中存在重复，重复位置可能不在本引用范围内）"
            )

        # 第一遍：漏计（旧有新无）。先写漏计块、再写多计块，保持 CSV 原有
        # 行序结构（按合计项编号、每项先漏计后多计）。
        missing_preview = result.missing_keys
        extra_preview = result.extra_keys
        for gid, key in enumerate(space.gid_to_key):
            if old_marks[gid] and not new_marks[gid]:
                result.missing_count += 1
                if preview_limit is None or len(missing_preview) < preview_limit:
                    missing_preview.append(key)
                if diff_sink is not None:
                    diff_sink.write_diff(number, KIND_MISSING, key)

        # 第二遍：多计（新有旧无）
        for gid, key in enumerate(space.gid_to_key):
            if new_marks[gid] and not old_marks[gid]:
                result.extra_count += 1
                if preview_limit is None or len(extra_preview) < preview_limit:
                    extra_preview.append(key)
                if diff_sink is not None:
                    diff_sink.write_diff(number, KIND_EXTRA, key)

        if result.review_reasons:
            result.status = REVIEW
        elif result.missing_count and result.extra_count:
            result.status = BOTH
        elif result.missing_count:
            result.status = MISSING
        elif result.extra_count:
            result.status = EXTRA
        else:
            result.status = OK
        results.append(result)

    def stats(bundle: WorkbookBundle) -> dict:
        return {
            "detail_sheet": bundle.detail_sheet,
            "summary_sheet": bundle.summary_sheet,
            "orientation": bundle.orientation,
            "unique_keys": len(bundle.index.key_to_id),
            "data_cells": bundle.index.data_cells,
            "blank_cells": bundle.index.blank_cells,
            "duplicate_keys": len(bundle.index.duplicate_keys),
            "non_numeric": len(bundle.index.non_numeric),
            "summary_items": len(bundle.items),
        }

    return CompareReport(
        old_detail_sheet=old.detail_sheet,
        new_detail_sheet=new.detail_sheet,
        old_orientation=old.orientation,
        new_orientation=new.orientation,
        item_results=results,
        old_stats=stats(old),
        new_stats=stats(new),
        global_warnings=warnings,
    )


def keys_for_web(result: ItemResult) -> dict:
    """页面展示用：漏计/多计键（截断到 MAX_WEB_KEYS）与精确计数。"""
    missing = result.missing_keys[:MAX_WEB_KEYS]
    extra = result.extra_keys[:MAX_WEB_KEYS]
    missing_total = result.missing_count or len(result.missing_keys)
    extra_total = result.extra_count or len(result.extra_keys)
    return {
        "missing": missing,
        "missing_truncated": missing_total > len(missing),
        "missing_total": missing_total,
        "extra": extra,
        "extra_truncated": extra_total > len(extra),
        "extra_total": extra_total,
    }
