"""命令行核对入口，便于无浏览器环境试跑。

用法：
    python3 -I cli_compare.py 旧版.xlsx 新版.xlsx [--old-orient plant_rows|metric_rows]
                                                  [--new-orient ...] [--out-dir 报告目录]

带 ``--out-dir`` 时走流式流水线：全量差异直接写入
``漏计多计明细键.csv``（不把所有差异键留在内存），两份 CSV 全部写完后
原子发布；写出失败会打印原因并以退出码 2 结束。
"""

from __future__ import annotations

import argparse
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_VENDOR = os.path.join(_PROJECT_ROOT, "vendor")
if os.path.isdir(_VENDOR):  # 本地无虚拟环境时使用项目内依赖，-I 模式同样生效
    sys.path.insert(0, _VENDOR)
sys.path.insert(0, _PROJECT_ROOT)

from app.core.compare import compare_bundles, keys_for_web  # noqa: E402
from app.core.pipeline import ReportWriteError, publish_reports  # noqa: E402
from app.core.workbook import load_bundle  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="水务月报模板换位核对（CLI）")
    parser.add_argument("old_xlsx")
    parser.add_argument("new_xlsx")
    parser.add_argument("--old-orient", choices=["plant_rows", "metric_rows"], default=None)
    parser.add_argument("--new-orient", choices=["plant_rows", "metric_rows"], default=None)
    parser.add_argument("--out-dir", default=None)
    args = parser.parse_args(argv)

    old = load_bundle(args.old_xlsx, orientation=args.old_orient)
    new = load_bundle(args.new_xlsx, orientation=args.new_orient)
    print(f"旧版: 明细页={old.detail_sheet} 方向={old.orientation} "
          f"唯一键={len(old.index.key_to_id)} 空值格={old.index.blank_cells} "
          f"合计项={len(old.items)}")
    print(f"新版: 明细页={new.detail_sheet} 方向={new.orientation} "
          f"唯一键={len(new.index.key_to_id)} 空值格={new.index.blank_cells} "
          f"合计项={len(new.items)}")
    if old.index.duplicate_keys or new.index.duplicate_keys:
        print(f"重复键: 旧={len(old.index.duplicate_keys)} 新={len(new.index.duplicate_keys)}")

    published = None
    if args.out_dir:
        os.makedirs(args.out_dir, exist_ok=True)
        try:
            published = publish_reports(old, new, args.out_dir)
        except ReportWriteError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        report = published.report
    else:
        report = compare_bundles(old, new)

    for warning in report.global_warnings:
        print("提示:", warning)
    print("-" * 72)
    for item in report.item_results:
        view = keys_for_web(item)
        print(f"[{item.status}] 编号 {item.number}: 引用键数 {item.old_count} -> {item.new_count}"
              f"；漏计 {item.missing_count}，多计 {item.extra_count}")
        for plant, month, metric in view["missing"]:
            print(f"    漏计: {plant} / {month} / {metric}")
        if view["missing_truncated"]:
            print(f"    ...漏计共 {item.missing_count} 条，页面/预览仅前 200，详见 CSV")
        for plant, month, metric in view["extra"]:
            print(f"    多计: {plant} / {month} / {metric}")
        if view["extra_truncated"]:
            print(f"    ...多计共 {item.extra_count} 条，页面/预览仅前 200，详见 CSV")
        for reason in item.review_reasons:
            print("    待复核:", reason)
    print("-" * 72)
    print("状态汇总:", report.summary)

    if published is not None:
        print("CSV 已写出（两份均完整写完后发布）:")
        print("  ", published.summary_csv)
        print("  ", published.keys_csv, f"（差异 {published.key_rows} 行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
