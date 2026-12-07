"""流式核对/出表修复的回归测试。

覆盖任务要求：
* 重复明细键的另一处副本落在引用范围外时，引用该键的合计仍判待复核（新旧两版）；
* 页面每项每类只展示前 200 个差异键，CSV 含全部差异，概要/页面/CSV 计数一致；
* 漏计、多计两类各自独立截断；
* CSV 写出失败时页面给出原因且不发布任何下载文件；
* 两份 CSV 都存在才允许下载；
* CLI --out-dir 走流式全量写出；
* 十多万格 × 多项各漏十多万条的大规模场景可完成且内存中只留预览。
"""

from __future__ import annotations

import csv
import io
import os
import re
from pathlib import Path

import pytest
from openpyxl.utils import get_column_letter

from app.core.compare import BOTH, MISSING, OK, REVIEW, compare_bundles
from app.core.pipeline import ReportWriteError, run_check
from app.core.workbook import load_bundle
from app.web import create_app
from tests.builders import make_metric_rows_wb, make_plant_rows_wb


def _read_csv_bytes(data: bytes) -> list[dict]:
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))


def _post_pair(client, old_path: Path, new_path: Path):
    with open(old_path, "rb") as fo, open(new_path, "rb") as fn:
        return client.post(
            "/compare",
            data={
                "old_file": (fo, "old.xlsx"),
                "new_file": (fn, "new.xlsx"),
                "old_orientation": "auto",
                "new_orientation": "auto",
            },
            content_type="multipart/form-data",
        )


def _job_id_from_page(page: str) -> str:
    return re.search(r"/reports/([a-f0-9]+)/", page).group(1)


# ---------------------------------------------------------------------------
# 重复键：另一处重复落在引用范围外，仍须待复核
# ---------------------------------------------------------------------------

def test_duplicate_key_second_copy_outside_old_range_still_review(tmp_path):
    detail = {
        ("W1", "2026-01", "供水量"): 10,
        ("W2", "2026-01", "供水量"): 20,
    }
    old_path = tmp_path / "old_dup.xlsx"
    new_path = tmp_path / "new_ok.xlsx"
    # 旧版追加了一行重复水厂 W1（第 5 行）；合计项只引 B3:B4（第 3-4 行），
    # 重复坐标 B5 在引用范围之外。
    make_plant_rows_wb(
        str(old_path), detail=detail, plants=["W1", "W2"],
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", "=SUM(明细!B3:B4)")],
        dup_extra=["W1"],
    )
    make_metric_rows_wb(
        str(new_path), detail=detail, plants=["W1", "W2"],
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", "=SUM(明细!C2:D2)")],
    )
    old = load_bundle(str(old_path))
    new = load_bundle(str(new_path))
    assert ("W1", "2026-01", "供水量") in old.index.duplicate_keys

    item = compare_bundles(old, new).item_results[0]
    assert item.status == REVIEW
    assert any("不唯一" in reason for reason in item.review_reasons)


def test_duplicate_key_second_copy_outside_new_range_still_review(tmp_path):
    detail = {
        ("W1", "2026-01", "供水量"): 10,
        ("W2", "2026-01", "供水量"): 20,
    }
    old_path = tmp_path / "old_ok.xlsx"
    new_path = tmp_path / "new_dup.xlsx"
    make_plant_rows_wb(
        str(old_path), detail=detail, plants=["W1", "W2"],
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", "=SUM(明细!B3:B4)")],
    )
    wb, _pos = make_metric_rows_wb(
        str(new_path), detail=detail, plants=["W1", "W2"],
        months=["2026-01"], metrics=["供水量", "售水量"],
        summary_rows=[("1", "=SUM(明细!C2:D2)")],
    )
    # 在换位明细底部追加一行重复的 (2026-01, 供水量)：C4 是 W1 重复键的
    # 另一处坐标，位于新版引用 C2:D2 之外。
    ws = wb["明细"]
    extra_row = ws.max_row + 1
    ws.cell(extra_row, 1, "2026-01")
    ws.cell(extra_row, 2, "供水量")
    ws.cell(extra_row, 3, 99)
    wb.save(str(new_path))

    old = load_bundle(str(old_path))
    new = load_bundle(str(new_path))
    assert ("W1", "2026-01", "供水量") in new.index.duplicate_keys
    item = compare_bundles(old, new).item_results[0]
    assert item.status == REVIEW
    assert any("不唯一" in reason for reason in item.review_reasons)


# ---------------------------------------------------------------------------
# 页面 200 预览 + CSV 全量 + 计数一致
# ---------------------------------------------------------------------------

def _build_cap_pair(tmp_path: Path, *, n_plants: int = 260):
    plants = [f"W{i:04d}" for i in range(n_plants)]
    old_path = tmp_path / "old_cap.xlsx"
    new_path = tmp_path / "new_cap.xlsx"
    make_plant_rows_wb(
        str(old_path), detail={}, plants=plants,
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", f"=SUM(明细!B3:B{2 + n_plants})")],
    )
    make_metric_rows_wb(
        str(new_path), detail={}, plants=plants,
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", "=SUM(明细!C2)")],  # 只引 W0000
    )
    return old_path, new_path


def test_engine_preview_caps_200_but_counts_all(tmp_path):
    old_path, new_path = _build_cap_pair(tmp_path)
    report = compare_bundles(load_bundle(str(old_path)), load_bundle(str(new_path)))
    item = report.item_results[0]
    assert item.status == MISSING
    assert item.old_count == 260 and item.new_count == 1
    assert item.missing_count == 259 and item.extra_count == 0
    assert len(item.missing_keys) == 200          # 内存只留预览
    assert item.missing_keys[0] == ("W0001", "2026-01", "供水量")
    assert item.missing_keys[-1] == ("W0200", "2026-01", "供水量")


def test_web_page_shows_200_and_csv_contains_all(tmp_path):
    old_path, new_path = _build_cap_pair(tmp_path)
    app = create_app(instance_path=str(tmp_path / "inst"))
    client = app.test_client()
    resp = _post_pair(client, old_path, new_path)
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    assert "共 <b>259</b> 个漏计键" in page
    assert "仅展示前 200 条，全部 259 条见 CSV" in page
    assert page.count("<li>") == 200  # 每项每类恰好前 200

    job_id = _job_id_from_page(page)
    summary = _read_csv_bytes(
        client.get(f"/reports/{job_id}/核对概要.csv").data
    )
    keys = _read_csv_bytes(
        client.get(f"/reports/{job_id}/漏计多计明细键.csv").data
    )
    assert len(summary) == 1
    assert summary[0]["状态"] == MISSING
    assert int(summary[0]["漏计数量"]) == 259
    assert len(keys) == 259                      # CSV 全量不截断
    assert all(r["差异类型"] == "漏计" for r in keys)
    assert {r["水厂号"] for r in keys} == {f"W{i:04d}" for i in range(1, 260)}
    assert any(r["水厂号"] == "W0259" for r in keys)  # 预览之外的尾部键在 CSV 中


def test_both_categories_each_capped_and_csv_complete(tmp_path):
    old_plants = [f"W{i:04d}" for i in range(500)]          # W0000..W0499
    new_plants = [f"W{i:04d}" for i in range(300, 800)]     # W0300..W0799
    old_path = tmp_path / "old_both.xlsx"
    new_path = tmp_path / "new_both.xlsx"
    old_last_row = 2 + len(old_plants)               # 502
    new_last_col = get_column_letter(2 + len(new_plants))  # 502 -> SH
    make_plant_rows_wb(
        str(old_path), detail={}, plants=old_plants,
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", f"=SUM(明细!B3:B{old_last_row})")],
    )
    make_metric_rows_wb(
        str(new_path), detail={}, plants=new_plants,
        months=["2026-01"], metrics=["供水量"],
        summary_rows=[("1", f"=SUM(明细!C2:{new_last_col}2)")],
    )
    report = compare_bundles(load_bundle(str(old_path)), load_bundle(str(new_path)))
    item = report.item_results[0]
    assert item.status == BOTH
    assert item.missing_count == 300             # W0000..W0299
    assert item.extra_count == 300              # W0500..W0799
    assert len(item.missing_keys) == 200
    assert len(item.extra_keys) == 200

    app = create_app(instance_path=str(tmp_path / "inst"))
    client = app.test_client()
    page = _post_pair(client, old_path, new_path).get_data(as_text=True)
    assert "共 <b>300</b>" in page
    assert page.count("共 <b>300</b>") == 2
    assert page.count("<li>") == 400            # 两类各 200
    job_id = _job_id_from_page(page)
    keys = _read_csv_bytes(
        client.get(f"/reports/{job_id}/漏计多计明细键.csv").data
    )
    missing = {r["水厂号"] for r in keys if r["差异类型"] == "漏计"}
    extra = {r["水厂号"] for r in keys if r["差异类型"] == "多计"}
    assert missing == {f"W{i:04d}" for i in range(0, 300)}
    assert extra == {f"W{i:04d}" for i in range(500, 800)}


# ---------------------------------------------------------------------------
# 写出失败说明原因 + 下载门禁
# ---------------------------------------------------------------------------

def _build_tiny_pair(tmp_path: Path):
    old_path = tmp_path / "old.xlsx"
    new_path = tmp_path / "new.xlsx"
    detail = {("W1", "2026-01", "供水量"): 1}
    make_plant_rows_wb(
        str(old_path), detail=detail, plants=["W1"], months=["2026-01"],
        metrics=["供水量"], summary_rows=[("1", "=SUM(明细!B3)")],
    )
    make_metric_rows_wb(
        str(new_path), detail=detail, plants=["W1"], months=["2026-01"],
        metrics=["供水量"], summary_rows=[("1", "=SUM(明细!C2)")],
    )
    return old_path, new_path


def test_report_write_failure_shows_reason_and_publishes_nothing(tmp_path, monkeypatch):
    old_path, new_path = _build_tiny_pair(tmp_path)
    app = create_app(instance_path=str(tmp_path / "inst"))
    client = app.test_client()

    class BoomSink:
        def __init__(self, path, **kwargs):
            raise OSError("模拟磁盘已满 [Errno 28]")

        def write_diff(self, *args, **kwargs):
            pass

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("app.core.pipeline.KeyDetailCsvSink", BoomSink)

    resp = _post_pair(client, old_path, new_path)
    # _post_pair 不跟随重定向；失败时 302 回上传页，再取首页看 flash
    assert resp.status_code == 302
    page = client.get("/").get_data(as_text=True)
    assert "报告 CSV 写出失败" in page
    assert "模拟磁盘已满" in page

    reports_root = tmp_path / "inst" / "reports"
    published = list(reports_root.rglob("核对概要.csv")) + \
        list(reports_root.rglob("漏计多计明细键.csv"))
    assert published == []
    assert list(reports_root.rglob("*.tmp-*")) == []


def test_download_404_when_companion_csv_not_ready(tmp_path):
    app = create_app(instance_path=str(tmp_path / "inst"))
    client = app.test_client()
    job = "a" * 32
    job_dir = tmp_path / "inst" / "reports" / job
    job_dir.mkdir(parents=True)
    (job_dir / "核对概要.csv").write_text("合计项编号,状态\n", encoding="utf-8-sig")
    assert client.get(f"/reports/{job}/核对概要.csv").status_code == 404
    assert client.get(f"/reports/{job}/漏计多计明细键.csv").status_code == 404


def test_run_check_wraps_makedirs_failure(tmp_path):
    # out_dir 的父路径是一个普通文件 -> 创建报告目录失败，应包装成 ReportWriteError
    blocker = tmp_path / "afile"
    blocker.write_text("x", encoding="utf-8")
    old_path, new_path = _build_tiny_pair(tmp_path)
    with pytest.raises(ReportWriteError, match="报告 CSV 写出失败"):
        run_check(str(old_path), str(new_path), str(blocker / "reports"))


# ---------------------------------------------------------------------------
# CLI 流式入口
# ---------------------------------------------------------------------------

def test_cli_streaming_writes_full_csv(tmp_path):
    import cli_compare

    old_path = tmp_path / "old.xlsx"
    new_path = tmp_path / "new.xlsx"
    plants = ["W1", "W2", "W3"]
    detail = {
        ("W1", "2026-01", "供水量"): 1,
        ("W2", "2026-01", "供水量"): 2,
    }
    make_plant_rows_wb(
        str(old_path), detail=detail, plants=plants, months=["2026-01"],
        metrics=["供水量"], summary_rows=[("1", "=SUM(明细!B3:B5)")],
    )
    make_metric_rows_wb(
        str(new_path), detail=detail, plants=plants, months=["2026-01"],
        metrics=["供水量"], summary_rows=[("1", "=SUM(明细!C2)")],
    )
    out_dir = tmp_path / "cli_out"
    rc = cli_compare.main([str(old_path), str(new_path), "--out-dir", str(out_dir)])
    assert rc == 0
    keys = _read_csv_bytes((out_dir / "漏计多计明细键.csv").read_bytes())
    # 旧引 W1/W2/W3 三键，新只引 W1 -> 漏 W2（有值）与 W3（空值照计）
    assert {(r["水厂号"], r["差异类型"]) for r in keys} == {
        ("W2", "漏计"), ("W3", "漏计")
    }
    summary = _read_csv_bytes((out_dir / "核对概要.csv").read_bytes())
    assert summary[0]["状态"] == MISSING
    assert int(summary[0]["漏计数量"]) == 2


# ---------------------------------------------------------------------------
# 大规模回归：14.4 万格/版，4 个合计项各漏 10 万+，总计 45 万+ 差异
# ---------------------------------------------------------------------------

def _build_large_pair(tmp_path: Path, *, plants: int = 2000):
    from openpyxl import Workbook

    months, metrics = 12, 6
    old_path = tmp_path / "old_large.xlsx"
    new_path = tmp_path / "new_large.xlsx"
    last_col = get_column_letter(1 + months * metrics)        # BU
    old_last_row = 2 + plants                                # 2002
    new_last_col = get_column_letter(2 + plants)             # BXZ
    col_10m = get_column_letter(1 + 10 * metrics)            # BI
    col_600p = get_column_letter(2 + 600)                    # WD

    wb = Workbook()
    ws = wb.active
    ws.title = "明细"
    ws.cell(1, 1, "水厂号")
    ws.merge_cells(start_row=1, start_column=1, end_row=2, end_column=1)
    col = 2
    for m in range(months):
        start = col
        for k in range(metrics):
            ws.cell(2, col, f"指标{k}")
            col += 1
        ws.cell(1, start, f"2026-{m + 1:02d}")
        ws.merge_cells(start_row=1, start_column=start, end_row=1, end_column=col - 1)
    for p in range(plants):
        r = 3 + p
        ws.cell(r, 1, f"W{p:04d}")
        c = 2
        for m in range(months):
            for k in range(metrics):
                ws.cell(r, c, None if (p + m + k) % 53 == 0 else p * 100 + m * 10 + k)
                c += 1
    sm = wb.create_sheet("合计")
    sm.append(["编号", "名称", "公式"])
    sm.append(["1", "全量", f"=SUM(明细!B3:{last_col}{old_last_row})"])
    sm.append(["2", "前1500厂", f"=SUM(明细!B3:{last_col}1502)"])
    sm.append(["3", "前10月", f"=SUM(明细!B3:{col_10m}{old_last_row})"])
    sm.append(["4", "前1700厂", f"=SUM(明细!B3:{last_col}1702)"])
    sm.append(["5", "全量5", f"=SUM(明细!B3:{last_col}{old_last_row})"])
    wb.save(str(old_path))

    wb = Workbook()
    ws = wb.active
    ws.title = "明细"
    ws.cell(1, 1, "月份")
    ws.cell(1, 2, "指标")
    for p in range(plants):
        ws.cell(1, 3 + p, f"W{p:04d}")
    r = 2
    for m in range(months):
        first = r
        for k in range(metrics):
            ws.cell(r, 1, f"2026-{m + 1:02d}" if k == 0 else None)
            ws.cell(r, 2, f"指标{k}")
            r += 1
        ws.merge_cells(start_row=first, start_column=1, end_row=r - 1, end_column=1)
    for p in range(plants):
        c = 3 + p
        rr = 2
        for m in range(months):
            for k in range(metrics):
                ws.cell(rr, c, None if (p + m + k) % 53 == 0 else p * 100 + m * 10 + k)
                rr += 1
    sm = wb.create_sheet("合计")
    sm.append(["编号", "名称", "公式"])
    sm.append(["1", "全量换位", f"=SUM(明细!C2:{new_last_col}73)"])
    sm.append(["2", "一格", "=SUM(明细!C2)"])
    sm.append(["3", "一格", "=SUM(明细!C2)"])
    sm.append(["4", "一格", "=SUM(明细!C2)"])
    sm.append(["5", "前600厂", f"=SUM(明细!C2:{col_600p}73)"])
    wb.save(str(new_path))
    return old_path, new_path


def test_large_multi_item_streaming(tmp_path):
    old_path, new_path = _build_large_pair(tmp_path)
    out_dir = tmp_path / "reports"
    result = run_check(str(old_path), str(new_path), str(out_dir), job_id="large")

    report = result.report
    assert report.summary[OK] == 1 and report.summary[MISSING] == 4
    by = {i.number: i for i in report.item_results}
    assert (by["1"].old_count, by["1"].new_count) == (144000, 144000)
    assert by["1"].status == OK
    assert by["2"].missing_count == 107999
    assert by["3"].missing_count == 119999
    assert by["4"].missing_count == 122399
    assert by["5"].missing_count == 100800
    # 内存中每项每类最多 200 预览，绝不再持有十万级差异列表
    for item in report.item_results:
        assert len(item.missing_keys) <= 200
        assert len(item.extra_keys) <= 200

    keys = _read_csv_bytes((out_dir / "漏计多计明细键.csv").read_bytes())
    assert len(keys) == result.key_rows == 451197
    summary = _read_csv_bytes((out_dir / "核对概要.csv").read_bytes())
    assert sum(int(r["漏计数量"]) for r in summary) == 451197
    # 临时文件已清理，正式文件齐备
    assert not [n for n in os.listdir(out_dir) if n.startswith(".")]
