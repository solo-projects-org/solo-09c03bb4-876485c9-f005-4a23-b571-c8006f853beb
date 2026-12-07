"""上传核对的统一流水线：加载索引 -> 流式核对 -> 两份 CSV 原子发布。

内存纪律（对应大规模月报场景）：

* 两份工作簿的 :class:`KeyIndex` 与每个合计项的状态/计数/前 200 预览留在内存；
* 引用键展开与差异计算在 :func:`compare_bundles` 内按批次/位图进行，
  全量差异通过 :class:`KeyDetailCsvSink` 直接写入键明细 CSV，不累积全量列表。

发布纪律：

* 两份 CSV 先写到目标目录内的临时文件，全部写完并 fsync 后才
  ``os.replace`` 成正式文件名；
* 任一写出步骤失败都会清理临时文件并抛出 :class:`ReportWriteError`
  （携带底层原因），调用方据此向用户说明；正式下载名在成功前不会出现，
  网页也只有在流水线成功返回后才渲染下载链接。
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

from .compare import CompareReport, compare_bundles
from .report import KEYS_FILENAME, SUMMARY_FILENAME, KeyDetailCsvSink, write_summary_csv
from .workbook import WorkbookBundle, load_bundle

DEFAULT_BATCH = 20000


class ReportWriteError(RuntimeError):
    """两份 CSV 报告写出/发布失败；消息面向最终用户说明原因。"""


@dataclass
class PublishedReport:
    report: CompareReport
    out_dir: str
    summary_csv: str
    keys_csv: str
    key_rows: int


@dataclass
class CheckResult(PublishedReport):
    job_id: str = ""


def _quiet_remove(path: str) -> None:
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _fsync_file(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_reports(
    old_bundle: WorkbookBundle,
    new_bundle: WorkbookBundle,
    out_dir: str,
    *,
    batch_size: int = DEFAULT_BATCH,
) -> PublishedReport:
    """对已加载的两份 bundle 做流式核对，并把两份 CSV 原子发布到 ``out_dir``。"""
    token = uuid.uuid4().hex[:12]
    summary_tmp = os.path.join(out_dir, f".{SUMMARY_FILENAME}.tmp-{token}")
    keys_tmp = os.path.join(out_dir, f".{KEYS_FILENAME}.tmp-{token}")
    summary_final = os.path.join(out_dir, SUMMARY_FILENAME)
    keys_final = os.path.join(out_dir, KEYS_FILENAME)

    sink: KeyDetailCsvSink | None = None
    try:
        os.makedirs(out_dir, exist_ok=True)
        # 1) 全量差异边核对边写键明细 CSV（临时文件）
        sink = KeyDetailCsvSink(keys_tmp)
        report = compare_bundles(
            old_bundle, new_bundle, batch_size=batch_size, diff_sink=sink
        )
        key_rows = sink.rows_written
        sink.close()
        sink = None

        # 2) 概要 CSV（每个合计项一行，体量小）
        write_summary_csv(summary_tmp, report)

        # 3) 落盘，确保崩溃/断电时内容完整
        _fsync_file(keys_tmp)
        _fsync_file(summary_tmp)

        # 4) 两份都写完后才原子改名为下载文件名
        os.replace(keys_tmp, keys_final)
        os.replace(summary_tmp, summary_final)
    except OSError as exc:
        if sink is not None:
            try:
                sink.close()
            except OSError:
                pass
        _quiet_remove(summary_tmp)
        _quiet_remove(keys_tmp)
        raise ReportWriteError(
            f"报告 CSV 写出失败：{exc.__class__.__name__}：{exc}。"
            "请检查报告目录的磁盘剩余空间与写入权限后重试。"
        ) from exc
    except Exception:
        if sink is not None:
            try:
                sink.close()
            except OSError:
                pass
        _quiet_remove(summary_tmp)
        _quiet_remove(keys_tmp)
        raise

    return PublishedReport(
        report=report,
        out_dir=out_dir,
        summary_csv=summary_final,
        keys_csv=keys_final,
        key_rows=key_rows,
    )


def run_check(
    old_path: str,
    new_path: str,
    out_dir: str,
    *,
    job_id: str | None = None,
    old_orientation: str | None = None,
    new_orientation: str | None = None,
    batch_size: int = DEFAULT_BATCH,
) -> CheckResult:
    """加载两份 XLSX 并完成核对、出表的一站式入口（网页/CLI 共用）。

    工作簿解析/核对本身的异常（文件损坏、工作表缺失、版面未知等）原样抛出，
    由调用方提示“核对失败”；只有 CSV 写出/发布失败包装为
    :class:`ReportWriteError`。
    """
    job_id = job_id or uuid.uuid4().hex
    old_bundle = load_bundle(
        old_path, orientation=old_orientation, batch_size=batch_size
    )
    new_bundle = load_bundle(
        new_path, orientation=new_orientation, batch_size=batch_size
    )
    published = publish_reports(
        old_bundle, new_bundle, out_dir, batch_size=batch_size
    )
    return CheckResult(
        report=published.report,
        out_dir=published.out_dir,
        summary_csv=published.summary_csv,
        keys_csv=published.keys_csv,
        key_rows=published.key_rows,
        job_id=job_id,
    )
