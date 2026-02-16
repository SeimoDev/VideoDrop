from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from .auth import is_authenticated, log_in, log_out, login_required, verify_pin
from .db import Database
from .dlna import DlnaError, DlnaManager
from .media import MediaError, MediaManager, infer_mime_from_url
from .models import SourceRecord


main_bp = Blueprint("main", __name__)
SCAN_SUBNETS_SETTING_KEY = "scan_subnets"


def _json_ok(data: Any = None, status: int = 200) -> tuple[Response, int]:
    payload = data if data is not None else {}
    return jsonify({"ok": True, "data": payload}), status


def _json_error(code: str, message: str, status: int = 400) -> tuple[Response, int]:
    return jsonify({"ok": False, "error": {"code": code, "message": message}}), status


def _error_code(error: Exception, default: str) -> str:
    value = getattr(error, "code", None)
    if isinstance(value, str) and value:
        return value
    return default


def _error_status(code: str, default: int) -> int:
    if code in {"VALIDATION_ERROR", "CONTROL_UNSUPPORTED"}:
        return 400
    if code == "AIRPLAY_PAIRING_REQUIRED":
        return 409
    return default


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db() -> Database:
    return current_app.extensions["videodrop_db"]


def _devices() -> DlnaManager:
    return current_app.extensions["videodrop_dlna"]


def _media() -> MediaManager:
    return current_app.extensions["videodrop_media"]


def _is_http_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _read_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return None


@main_bp.get("/login")
def login() -> Response:
    if is_authenticated():
        return redirect(url_for("main.index"))
    return render_template("login.html", error=None)


@main_bp.post("/login")
def login_post() -> tuple[Response, int] | Response:
    submitted_pin = request.form.get("pin", "")
    expected_pin = str(current_app.config["PIN_CODE"])
    if verify_pin(submitted_pin, expected_pin):
        log_in()
        return redirect(url_for("main.index"))
    return render_template("login.html", error="Invalid PIN, please try again."), 401


@main_bp.post("/logout")
@login_required
def logout() -> Response:
    log_out()
    return redirect(url_for("main.login"))


@main_bp.get("/")
@login_required
def index() -> Response:
    return render_template(
        "index.html",
        poll_interval_ms=int(current_app.config["UI_POLL_INTERVAL_MS"]),
    )


@main_bp.get("/api/devices")
@login_required
def api_devices() -> tuple[Response, int]:
    devices = [device.to_dict() for device in _devices().list_devices()]
    return _json_ok({"devices": devices})


@main_bp.post("/api/discover")
@login_required
def api_discover() -> tuple[Response, int]:
    try:
        devices = [device.to_dict() for device in _devices().discover_now(strict=True)]
    except DlnaError as exc:
        code = _error_code(exc, "DISCOVERY_FAILED")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"devices": devices})


@main_bp.get("/api/settings/scan-subnets")
@login_required
def api_get_scan_subnets() -> tuple[Response, int]:
    subnets = _devices().get_scan_subnets()
    return _json_ok({"subnets": subnets, "raw": ",".join(subnets)})


@main_bp.post("/api/settings/scan-subnets")
@login_required
def api_set_scan_subnets() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    incoming = payload.get("subnets", [])
    if not isinstance(incoming, (str, list, tuple)):
        return _json_error(
            "VALIDATION_ERROR",
            "subnets must be a string or a list of strings.",
        )

    try:
        subnets = _devices().set_scan_subnets(incoming)
    except DlnaError as exc:
        return _json_error(_error_code(exc, "VALIDATION_ERROR"), str(exc))

    _db().set_setting(SCAN_SUBNETS_SETTING_KEY, ",".join(subnets))
    try:
        _media().set_preferred_subnets(subnets)
    except MediaError as exc:
        return _json_error(_error_code(exc, "VALIDATION_ERROR"), str(exc))
    refreshed = [item.to_dict() for item in _devices().discover_now(strict=False)]
    return _json_ok({"subnets": subnets, "devices": refreshed})


@main_bp.get("/api/recent-sources")
@login_required
def api_recent_sources() -> tuple[Response, int]:
    records = [record.to_dict() for record in _db().list_recent_sources(limit=20)]
    return _json_ok({"sources": records})


@main_bp.post("/api/cast/url")
@login_required
def api_cast_url() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = str(payload.get("device_udn", "")).strip()
    url = str(payload.get("url", "")).strip()
    title = str(payload.get("title", "")).strip() or "VideoDrop Stream"

    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")
    if not _is_http_url(url):
        return _json_error("INVALID_URL", "Only http/https URLs are supported.")

    mime = infer_mime_from_url(url)
    try:
        _devices().cast_url(device_udn, url=url, title=title, mime=mime)
    except DlnaError as exc:
        code = _error_code(exc, "CAST_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))

    _db().add_recent_source(
        SourceRecord(
            kind="url",
            value=url,
            title=title,
            last_used_at=_utc_now_iso(),
        )
    )
    return _json_ok({"device_udn": device_udn, "url": url, "title": title, "mime": mime})


@main_bp.post("/api/cast/upload")
@login_required
def api_cast_upload() -> tuple[Response, int]:
    device_udn = str(request.form.get("device_udn", "")).strip()
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")

    if "file" not in request.files:
        return _json_error("VALIDATION_ERROR", "Missing upload field: file.")
    file_storage = request.files["file"]
    if not file_storage.filename:
        return _json_error("VALIDATION_ERROR", "Uploaded filename cannot be empty.")

    try:
        upload = _media().save_upload(file_storage)
    except MediaError as exc:
        return _json_error(_error_code(exc, "UPLOAD_FAILED"), str(exc), 400)

    try:
        target_ip = _devices().get_device_ip(device_udn)
        media_url = _media().build_media_url_for_device(target_ip, upload.media_id)
        _devices().cast_url(device_udn, url=media_url, title=upload.filename, mime=upload.mime)
    except MediaError as exc:
        code = _error_code(exc, "UPLOAD_FAILED")
        return _json_error(code, str(exc), _error_status(code, 400))
    except DlnaError as exc:
        code = _error_code(exc, "CAST_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))

    _db().add_recent_source(
        SourceRecord(
            kind="upload",
            value=media_url,
            title=upload.filename,
            last_used_at=_utc_now_iso(),
        )
    )
    return _json_ok(
        {
            "device_udn": device_udn,
            "media_id": upload.media_id,
            "media_url": media_url,
            "title": upload.filename,
            "mime": upload.mime,
        }
    )


def _read_device_udn(payload: dict[str, Any]) -> str:
    return str(payload.get("device_udn", "")).strip()


@main_bp.post("/api/control/play")
@login_required
def api_control_play() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")
    try:
        _devices().play(device_udn)
    except DlnaError as exc:
        code = _error_code(exc, "CONTROL_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn})


@main_bp.post("/api/control/pause")
@login_required
def api_control_pause() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")
    try:
        _devices().pause(device_udn)
    except DlnaError as exc:
        code = _error_code(exc, "CONTROL_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn})


@main_bp.post("/api/control/stop")
@login_required
def api_control_stop() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")
    try:
        _devices().stop(device_udn)
    except DlnaError as exc:
        code = _error_code(exc, "CONTROL_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn})


@main_bp.post("/api/control/seek")
@login_required
def api_control_seek() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")

    try:
        position_sec = int(payload.get("position_sec", -1))
    except (TypeError, ValueError):
        return _json_error("VALIDATION_ERROR", "position_sec must be an integer.")
    if position_sec < 0:
        return _json_error("VALIDATION_ERROR", "position_sec must be >= 0.")

    try:
        _devices().seek(device_udn, position_sec=position_sec)
    except DlnaError as exc:
        code = _error_code(exc, "CONTROL_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn, "position_sec": position_sec})


@main_bp.post("/api/control/volume")
@login_required
def api_control_volume() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")

    try:
        volume = int(payload.get("volume", -1))
    except (TypeError, ValueError):
        return _json_error("VALIDATION_ERROR", "volume must be an integer.")
    if not 0 <= volume <= 100:
        return _json_error("VALIDATION_ERROR", "volume must be in range 0..100.")

    try:
        _devices().set_volume(device_udn, volume=volume)
    except DlnaError as exc:
        code = _error_code(exc, "CONTROL_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn, "volume": volume})


@main_bp.post("/api/control/mute")
@login_required
def api_control_mute() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")

    mute = _read_bool(payload.get("mute"))
    if mute is None:
        return _json_error("VALIDATION_ERROR", "mute must be a boolean.")

    try:
        _devices().set_mute(device_udn, mute=mute)
    except DlnaError as exc:
        code = _error_code(exc, "CONTROL_ERROR")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn, "mute": mute})


@main_bp.post("/api/airplay/pair/start")
@login_required
def api_airplay_pair_start() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    device_udn = _read_device_udn(payload)
    if not device_udn:
        return _json_error("VALIDATION_ERROR", "device_udn is required.")
    try:
        result = _devices().start_airplay_pairing(device_udn)
    except DlnaError as exc:
        code = _error_code(exc, "AIRPLAY_PAIRING_FAILED")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok({"device_udn": device_udn, **result})


@main_bp.post("/api/airplay/pair/finish")
@login_required
def api_airplay_pair_finish() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    pairing_id = str(payload.get("pairing_id", "")).strip()
    pin = str(payload.get("pin", "")).strip()
    if not pairing_id:
        return _json_error("VALIDATION_ERROR", "pairing_id is required.")
    if not pin:
        return _json_error("VALIDATION_ERROR", "pin is required.")
    try:
        result = _devices().finish_airplay_pairing(pairing_id, pin)
    except DlnaError as exc:
        code = _error_code(exc, "AIRPLAY_PAIRING_FAILED")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok(result)


@main_bp.post("/api/airplay/pair/cancel")
@login_required
def api_airplay_pair_cancel() -> tuple[Response, int]:
    payload = request.get_json(silent=True) or {}
    pairing_id = str(payload.get("pairing_id", "")).strip()
    if not pairing_id:
        return _json_error("VALIDATION_ERROR", "pairing_id is required.")
    try:
        result = _devices().cancel_airplay_pairing(pairing_id)
    except DlnaError as exc:
        code = _error_code(exc, "AIRPLAY_PAIRING_FAILED")
        return _json_error(code, str(exc), _error_status(code, 502))
    return _json_ok(result)


@main_bp.get("/media/<media_id>")
def media_stream(media_id: str) -> Response:
    upload = _media().get_upload(media_id)
    if upload is None:
        abort(404)
    return send_file(
        upload.path,
        mimetype=upload.mime,
        as_attachment=False,
        conditional=True,
        download_name=upload.filename,
    )
