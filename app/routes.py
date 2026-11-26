"""HTTP routes for the CSI attach/detach drill (HTML pages + JSON API)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from .normalize import SnapshotError, normalize_snapshot
from .store import DrillError, NotFoundError, RejectError

bp = Blueprint("views", __name__)


def _store():
    return current_app.extensions["drill_store"]


def _load_json_text(raw_text: str | None) -> Any:
    if not raw_text or not raw_text.strip():
        raise SnapshotError("请上传 JSON 文件，或在文本框中粘贴 JSON 快照")
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SnapshotError(
            f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列附近，{exc.msg}"
        ) from exc


def _read_snapshot_from_form() -> Any:
    upload = request.files.get("snapshot_file")
    if upload is not None and upload.filename:
        raw_bytes = upload.read()
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SnapshotError("JSON 文件必须使用 UTF-8 编码") from exc
        return _load_json_text(raw_text)
    return _load_json_text(request.form.get("snapshot_text"))


# ---------------------------------------------------------------------------
# HTML pages
# ---------------------------------------------------------------------------
@bp.get("/")
def index():
    view = _store().snapshot_view()
    return render_template("index.html", drill=view if view.get("active") else None, error=None)


@bp.post("/drill")
def start_drill():
    try:
        payload = _read_snapshot_from_form()
        snapshot = normalize_snapshot(payload)
    except SnapshotError as exc:
        view = _store().snapshot_view()
        return (
            render_template(
                "index.html",
                drill=view if view.get("active") else None,
                error=str(exc),
            ),
            400,
        )
    view = _store().start_drill(snapshot)
    flash(
        f"演练已开始：驱动 {view['driver']}，{len(view['nodes'])} 台节点，"
        f"{len(view['volumes'])} 个独占卷。",
        "success",
    )
    return redirect(url_for("views.console"))


@bp.get("/console")
def console():
    view = _store().snapshot_view()
    if not view.get("active"):
        flash("当前没有进行中的演练，请先提交快照。", "error")
        return redirect(url_for("views.index"))
    return render_template("console.html", drill=view)


@bp.post("/requests")
def submit_request_form():
    try:
        req = _store().submit_request(
            request.form.get("op"),
            request.form.get("volume"),
            request.form.get("node"),
        )
        op_label = "挂载" if req["op"] == "attach" else "卸载"
        flash(
            f"申请 {req['id']} 已受理：{op_label}卷 {req['volume']}"
            + (f" → 节点 {req['node']}。" if req["op"] == "attach" else "。")
            + "等待登记回执。",
            "success",
        )
    except RejectError as exc:
        flash(f"申请被拒绝：{exc}", "error")
    except DrillError as exc:
        flash(str(exc), "error")
    return redirect(url_for("views.console"))


@bp.post("/receipts")
def register_receipt_form():
    try:
        outcome = _store().register_receipt(
            request.form.get("request_id"),
            request.form.get("result"),
        )
        flash(outcome["message"], "success" if not outcome["noop"] else "info")
    except (DrillError, NotFoundError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("views.console"))


@bp.post("/reset")
def reset_drill():
    _store().reset()
    flash("演练已结束，全部状态已清空。", "info")
    return redirect(url_for("views.index"))


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------
def _api_error(message: str, status: int, **extra: Any):
    payload = {"ok": False, "error": message}
    payload.update(extra)
    return jsonify(payload), status


@bp.get("/api/state")
def api_state():
    return jsonify(_store().snapshot_view())


@bp.post("/api/snapshot")
def api_start_drill():
    data = request.get_json(silent=True)
    if data is None:
        return _api_error("请求体必须是 JSON 快照对象", 400)
    if isinstance(data, dict) and isinstance(data.get("snapshot"), (dict, list)):
        data = data["snapshot"]
    try:
        snapshot = normalize_snapshot(data)
    except SnapshotError as exc:
        return _api_error(str(exc), 400)
    view = _store().start_drill(snapshot)
    return jsonify({"ok": True, "drill": view})


@bp.post("/api/requests")
def api_submit_request():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _api_error("请求体必须是 JSON 对象", 400)
    try:
        req = _store().submit_request(
            data.get("op") or data.get("operation") or data.get("action"),
            data.get("volume") or data.get("volumeName"),
            data.get("node") or data.get("nodeName"),
        )
    except RejectError as exc:
        return _api_error(str(exc), 409, rejected=True)
    except DrillError as exc:
        return _api_error(str(exc), 400)
    return jsonify({"ok": True, "accepted": True, "request": req}), 201


@bp.post("/api/receipts")
def api_register_receipt():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _api_error("请求体必须是 JSON 对象", 400)
    request_id = (
        data.get("requestId")
        or data.get("request_id")
        or data.get("id")
        or data.get("request")
    )
    result = data.get("result") or data.get("outcome") or data.get("status")
    try:
        outcome = _store().register_receipt(request_id, result)
    except NotFoundError as exc:
        return _api_error(str(exc), 404)
    except DrillError as exc:
        return _api_error(str(exc), 400)
    return jsonify({"ok": True, **outcome, "state": _store().snapshot_view()})


@bp.post("/api/reset")
def api_reset():
    _store().reset()
    return jsonify({"ok": True, "active": False})


# ---------------------------------------------------------------------------
# misc
# ---------------------------------------------------------------------------
@bp.get("/examples/<path:filename>")
def examples(filename: str):
    examples_dir = Path(current_app.root_path).parent / "examples"
    return send_from_directory(examples_dir, filename)


@bp.get("/healthz")
def healthz():
    return jsonify({"status": "ok", "drillActive": _store().is_active()})


@bp.get("/favicon.ico")
def favicon():
    return "", 204


@bp.app_errorhandler(RequestEntityTooLarge)
def too_large(_error: RequestEntityTooLarge):
    message = "快照过大：请控制在 2 MiB 以内"
    if request.path.startswith("/api/"):
        return _api_error(message, 413)
    flash(message, "error")
    return redirect(url_for("views.index")), 413
