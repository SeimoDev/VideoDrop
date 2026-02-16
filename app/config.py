from __future__ import annotations

import os
from pathlib import Path


GIB = 1024 * 1024 * 1024


def _split_values(raw: str) -> list[str]:
    normalized = raw.replace("\n", ",").replace(";", ",")
    values = []
    for item in normalized.split(","):
        token = item.strip()
        if token:
            values.append(token)
    return values


def _read_int(name: str, default: int, min_value: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < min_value:
        return default
    return value


def _read_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config(base_dir: Path) -> dict[str, object]:
    storage_root = Path(
        os.getenv("VIDEODROP_STORAGE_ROOT", str(base_dir / "storage"))
    ).resolve()
    uploads_dir = Path(
        os.getenv("VIDEODROP_UPLOADS_DIR", str(storage_root / "uploads"))
    ).resolve()
    database_path = Path(
        os.getenv("VIDEODROP_DATABASE_PATH", str(storage_root / "videodrop.db"))
    ).resolve()

    return {
        "HOST": os.getenv("VIDEODROP_HOST", "0.0.0.0"),
        "PORT": _read_int("VIDEODROP_PORT", 5000),
        "DEBUG": _read_bool("VIDEODROP_DEBUG", False),
        "SECRET_KEY": os.getenv("VIDEODROP_SECRET_KEY", "videodrop-dev-secret"),
        "PIN_CODE": os.getenv("VIDEODROP_PIN", "123456"),
        "DISCOVERY_INTERVAL_SEC": _read_int(
            "VIDEODROP_DISCOVERY_INTERVAL_SEC", 30
        ),
        "DISCOVERY_TIMEOUT_SEC": _read_int("VIDEODROP_DISCOVERY_TIMEOUT_SEC", 4),
        "DISCOVERY_DEBUG": _read_bool("VIDEODROP_DISCOVERY_DEBUG", False),
        "UPLOAD_TTL_HOURS": _read_int("VIDEODROP_UPLOAD_TTL_HOURS", 24),
        "UPLOAD_CLEANUP_INTERVAL_SEC": _read_int(
            "VIDEODROP_UPLOAD_CLEANUP_INTERVAL_SEC", 3600
        ),
        "MAX_CONTENT_LENGTH": _read_int(
            "VIDEODROP_MAX_CONTENT_LENGTH", 2 * GIB, min_value=1024
        ),
        "UI_POLL_INTERVAL_MS": _read_int("VIDEODROP_UI_POLL_INTERVAL_MS", 10000),
        "PUBLIC_HOST": os.getenv("VIDEODROP_PUBLIC_HOST", "").strip(),
        "PUBLIC_SCHEME": os.getenv("VIDEODROP_PUBLIC_SCHEME", "http").strip() or "http",
        "SCAN_SUBNETS": _split_values(os.getenv("VIDEODROP_SCAN_SUBNETS", "")),
        "SOURCE_SUBNETS": _split_values(os.getenv("VIDEODROP_SOURCE_SUBNETS", "")),
        "PREFER_IPV4_PRIVATE": _read_bool("VIDEODROP_PREFER_IPV4_PRIVATE", True),
        "STORAGE_ROOT": storage_root,
        "UPLOADS_DIR": uploads_dir,
        "DATABASE_PATH": database_path,
    }
