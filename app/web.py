"""Flask 路由：上传新旧 XLSX、执行核对、展示结果、下载 CSV。

核对与出表走 :mod:`app.core.pipeline` 流式流水线：上传后同步完成核对，
两份 CSV 全部写出并原子发布后才渲染结果页（页面上的下载链接此时才出现）。
"""

from __future__ import annotations

import os
import time
import uuid

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.utils import secure_filename

from .core.compare import keys_for_web
from .core.layout import METRIC_ROWS, ORIENTATIONS, PLANT_ROWS
from .core.pipeline import ReportWriteError, run_check
from .core.report import KEYS_FILENAME, SUMMARY_FILENAME

ALLOWED_EXT = ".xlsx"
MAX_CONTENT_LENGTH = 200 * 1024 * 1024  # 单请求 200MB，覆盖数十万格工作簿
REPORT_TTL_SECONDS = 24 * 3600
DOWNLOAD_FILES = (SUMMARY_FILENAME, KEYS_FILENAME)


def _cleanup_old(directory: str) -> None:
    if not os.path.isdir(directory):
        return
    now = time.time()
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        try:
            if os.path.isdir(path) and now - os.path.getmtime(path) > REPORT_TTL_SECONDS:
                for inner in os.listdir(path):
                    try:
                        os.remove(os.path.join(path, inner))
                    except OSError:
                        pass
                os.rmdir(path)
        except OSError:
            pass


def create_app(instance_path: str | None = None) -> Flask:
    app = Flask(__name__, instance_path=instance_path)
    # flash 消息需要会话签名；容器场景可用环境变量覆盖
    app.secret_key = os.environ.get("APP_SECRET_KEY", "dev-water-warehouse-check-secret")
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
    instance = app.instance_path
    upload_dir = os.path.join(instance, "uploads")
    report_dir = os.path.join(instance, "reports")
    os.makedirs(upload_dir, exist_ok=True)
    os.makedirs(report_dir, exist_ok=True)
    app.config["UPLOAD_DIR"] = upload_dir
    app.config["REPORT_DIR"] = report_dir
    _cleanup_old(report_dir)
    _cleanup_old(upload_dir)

    @app.errorhandler(413)
    def too_large(_exc):
        flash("上传文件过大：单个请求上限 200MB，请拆分或精简月报后再试。", "error")
        return redirect(url_for("index"))

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            orientations=ORIENTATIONS,
            plant_rows=PLANT_ROWS,
            metric_rows=METRIC_ROWS,
        )

    @app.post("/compare")
    def compare():
        old_file = request.files.get("old_file")
        new_file = request.files.get("new_file")
        if not old_file or not new_file or not old_file.filename or not new_file.filename:
            flash("请同时选择旧版和新版 XLSX 文件。", "error")
            return redirect(url_for("index"))
        if not (old_file.filename.lower().endswith(ALLOWED_EXT)
                and new_file.filename.lower().endswith(ALLOWED_EXT)):
            flash("仅支持 .xlsx 格式文件。", "error")
            return redirect(url_for("index"))

        job_id = uuid.uuid4().hex
        job_dir = os.path.join(app.config["UPLOAD_DIR"], job_id)
        os.makedirs(job_dir, exist_ok=True)
        old_path = os.path.join(job_dir, f"old_{secure_filename(old_file.filename)}")
        new_path = os.path.join(job_dir, f"new_{secure_filename(new_file.filename)}")
        old_file.save(old_path)
        new_file.save(new_path)

        def orientation_of(prefix: str):
            value = request.form.get(f"{prefix}_orientation", "auto")
            return value if value in ORIENTATIONS else None

        out_dir = os.path.join(app.config["REPORT_DIR"], job_id)
        try:
            outcome = run_check(
                old_path,
                new_path,
                out_dir,
                job_id=job_id,
                old_orientation=orientation_of("old"),
                new_orientation=orientation_of("new"),
            )
        except ReportWriteError as exc:
            # 两份 CSV 未能完整写出/发布：说明原因，不渲染结果页、不开放下载
            app.logger.exception("报告 CSV 写出失败 job=%s", job_id)
            flash(str(exc), "error")
            return redirect(url_for("index"))
        except Exception as exc:  # 解析/核对失败直接回到上传页说明原因
            app.logger.exception("核对失败 job=%s", job_id)
            flash(f"核对失败：{exc}", "error")
            return redirect(url_for("index"))

        web_items = [
            {"item": item, **keys_for_web(item)}
            for item in outcome.report.item_results
        ]

        return render_template(
            "result.html",
            report=outcome.report,
            web_items=web_items,
            job_id=job_id,
            old_name=old_file.filename,
            new_name=new_file.filename,
            key_rows=outcome.key_rows,
        )

    @app.get("/reports/<job_id>/<filename>")
    def download(job_id: str, filename: str):
        if filename not in DOWNLOAD_FILES:
            abort(404)
        safe_job = secure_filename(job_id)
        if not safe_job or safe_job != job_id:
            abort(404)
        directory = os.path.join(app.config["REPORT_DIR"], safe_job)
        # 两份 CSV 都正式发布后才允许下载其中任意一份，避免半成品报告外流
        if not all(os.path.isfile(os.path.join(directory, name))
                   for name in DOWNLOAD_FILES):
            abort(404)
        if not os.path.isfile(os.path.join(directory, filename)):
            abort(404)
        return send_from_directory(directory, filename, as_attachment=True)

    return app
