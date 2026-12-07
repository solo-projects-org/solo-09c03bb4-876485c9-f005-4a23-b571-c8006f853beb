"""核对结果 CSV 导出：概要表 + 漏计/多计明细键全量清单。

列结构与历史版本保持一致：

* 核对概要.csv：``合计项编号,状态,旧版引用格数,新版引用格数,漏计数量,多计数量,
  待复核原因,旧版公式,新版公式``，行顺序与页面合计项顺序一致；
* 漏计多计明细键.csv：``合计项编号,差异类型,水厂号,月份,指标``，
  按合计项顺序、每项先“漏计”后“多计”写出全部差异键（不截断）。

大结果集走 :class:`KeyDetailCsvSink` 流式写入（核对引擎每产出一个差异键
回调一次），内存中只保留 csv 缓冲；``write_key_details_csv`` 保留为
“把报告中已持有的预览/全量键列表落盘”的兼容入口。
"""

from __future__ import annotations

import csv

from .compare import KIND_EXTRA, KIND_MISSING, CompareReport, ItemResult

SUMMARY_FILENAME = "核对概要.csv"
KEYS_FILENAME = "漏计多计明细键.csv"

_HEADER = ["合计项编号", "状态", "旧版引用格数", "新版引用格数",
           "漏计数量", "多计数量", "待复核原因", "旧版公式", "新版公式"]
_KEY_HEADER = ["合计项编号", "差异类型", "水厂号", "月份", "指标"]


def write_summary_csv(path: str, report: CompareReport) -> None:
    """写概要 CSV；计数直接取核对引擎的全量计数，保证与页面一致。"""
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(_HEADER)
        for item in report.item_results:
            writer.writerow([
                item.number,
                item.status,
                item.old_count,
                item.new_count,
                item.missing_count or len(item.missing_keys),
                item.extra_count or len(item.extra_keys),
                "；".join(item.review_reasons),
                item.old_formula or "",
                item.new_formula or "",
            ])


class KeyDetailCsvSink:
    """核对引擎的流式差异接收器：边核对边写全量明细键 CSV。

    实现 :class:`app.core.compare.DiffSink` 协议。每 ``flush_every`` 行
    flush 一次底层文件；调用方负责在 ``with`` 块结束时关闭（关闭会 flush）。
    """

    def __init__(self, path: str, *, flush_every: int = 20000) -> None:
        self.path = path
        self._fh = open(path, "w", newline="", encoding="utf-8-sig")
        self._writer = csv.writer(self._fh)
        self._writer.writerow(_KEY_HEADER)
        self.rows_written = 0
        self._since_flush = 0
        self._flush_every = max(1, flush_every)

    def write_diff(self, number: str, kind: str, key: tuple[str, str, str]) -> None:
        plant, month, metric = key
        self._writer.writerow([number, kind, plant, month, metric])
        self.rows_written += 1
        self._since_flush += 1
        if self._since_flush >= self._flush_every:
            self._fh.flush()
            self._since_flush = 0

    def flush(self) -> None:
        self._fh.flush()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.flush()
            self._fh.close()

    def __enter__(self) -> "KeyDetailCsvSink":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def write_key_details_csv(path: str, report: CompareReport,
                          batch_size: int = 10000) -> None:
    """把报告中各合计项持有的差异键列表写入明细 CSV。

    流式引擎默认只在 :attr:`ItemResult.missing_keys` 中保留前 200 个预览键；
    大批量全量导出请使用 :class:`KeyDetailCsvSink` 配合
    :func:`app.core.compare.compare_bundles` 的 ``diff_sink``，或直接使用
    :func:`app.core.pipeline.run_check`。本函数保留给小数据/兼容调用。
    """
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(_KEY_HEADER)
        for item in report.item_results:
            _write_batches(writer, item, item.missing_keys, KIND_MISSING, batch_size)
            _write_batches(writer, item, item.extra_keys, KIND_EXTRA, batch_size)


def _write_batches(writer, item: ItemResult, keys, kind: str, batch_size: int) -> None:
    start = 0
    while start < len(keys):
        for plant, month, metric in keys[start:start + batch_size]:
            writer.writerow([item.number, kind, plant, month, metric])
        start += batch_size
