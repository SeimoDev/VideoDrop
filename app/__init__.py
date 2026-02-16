from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request

from .config import load_config
from .db import Database
from .dlna import DlnaManager
from .media import MediaManager
from .routes import main_bp


SCAN_SUBNETS_SETTING_KEY = "scan_subnets"


def _should_start_background_workers(app: Flask) -> bool:
    if app.config.get("TESTING"):
        return False
    if app.debug:
        return os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    return True


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    base_dir = Path(__file__).resolve().parent.parent
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.update(load_config(base_dir))
    if test_config:
        app.config.update(test_config)

    app.config["SECRET_KEY"] = app.config["SECRET_KEY"]
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.permanent_session_lifetime = timedelta(hours=12)

    storage_root = Path(app.config["STORAGE_ROOT"])
    uploads_dir = Path(app.config["UPLOADS_DIR"])
    database_path = Path(app.config["DATABASE_PATH"])
    storage_root.mkdir(parents=True, exist_ok=True)
    uploads_dir.mkdir(parents=True, exist_ok=True)

    db = Database(database_path)
    db.init_schema()

    configured_scan_subnets = app.config.get("SCAN_SUBNETS", [])
    stored_scan_subnets = db.get_setting(SCAN_SUBNETS_SETTING_KEY)
    active_scan_subnets: str | list[str]
    if stored_scan_subnets is not None:
        active_scan_subnets = stored_scan_subnets
    else:
        active_scan_subnets = configured_scan_subnets

    configured_source_subnets = app.config.get("SOURCE_SUBNETS", [])
    active_source_subnets: str | list[str]
    if configured_source_subnets:
        active_source_subnets = configured_source_subnets
    else:
        active_source_subnets = active_scan_subnets

    device_manager = DlnaManager(
        db=db,
        discovery_timeout_sec=int(app.config["DISCOVERY_TIMEOUT_SEC"]),
        discovery_interval_sec=int(app.config["DISCOVERY_INTERVAL_SEC"]),
        scan_subnets=active_scan_subnets,
        discovery_debug=bool(app.config["DISCOVERY_DEBUG"]),
    )
    db.set_setting(
        SCAN_SUBNETS_SETTING_KEY,
        ",".join(device_manager.get_scan_subnets()),
    )

    media_manager = MediaManager(
        db=db,
        uploads_dir=uploads_dir,
        upload_ttl_hours=int(app.config["UPLOAD_TTL_HOURS"]),
        cleanup_interval_sec=int(app.config["UPLOAD_CLEANUP_INTERVAL_SEC"]),
        host=str(app.config["HOST"]),
        port=int(app.config["PORT"]),
        public_host=str(app.config["PUBLIC_HOST"]),
        public_scheme=str(app.config["PUBLIC_SCHEME"]),
        preferred_subnets=active_source_subnets,
        prefer_ipv4_private=bool(app.config["PREFER_IPV4_PRIVATE"]),
    )

    if not configured_source_subnets:
        media_manager.set_preferred_subnets(device_manager.get_scan_subnets())

    app.extensions["videodrop_db"] = db
    app.extensions["videodrop_dlna"] = device_manager
    app.extensions["videodrop_media"] = media_manager

    app.register_blueprint(main_bp)

    @app.errorhandler(413)
    def file_too_large(_error: Exception) -> tuple[Any, int]:
        if request.path.startswith("/api/"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": {
                            "code": "PAYLOAD_TOO_LARGE",
                            "message": "File exceeds upload size limit.",
                        },
                    }
                ),
                413,
            )
        return "File exceeds upload size limit.", 413

    if _should_start_background_workers(app):
        device_manager.start()
        media_manager.start()

    return app
