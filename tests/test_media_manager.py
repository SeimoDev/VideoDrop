from __future__ import annotations

import ipaddress
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import Database
from app.media import MediaError, MediaManager


def _build_manager(tmp_path: Path, preferred_subnets=None) -> MediaManager:
    db = Database(tmp_path / "videodrop.db")
    db.init_schema()
    return MediaManager(
        db=db,
        uploads_dir=tmp_path / "uploads",
        upload_ttl_hours=24,
        cleanup_interval_sec=3600,
        host="0.0.0.0",
        port=5000,
        public_host="",
        public_scheme="http",
        preferred_subnets=preferred_subnets or [],
        prefer_ipv4_private=True,
    )


def _candidate(ip: str, network: str) -> SimpleNamespace:
    return SimpleNamespace(
        ip=ipaddress.ip_address(ip),
        network=ipaddress.ip_network(network, strict=False),
    )


def test_media_url_prefers_same_subnet(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path, preferred_subnets=["10.0.0.0/24"])
    monkeypatch.setattr(
        manager,
        "_collect_local_ipv4_candidates",
        lambda: [
            _candidate("10.0.0.5", "10.0.0.0/24"),
            _candidate("192.168.1.40", "192.168.1.0/24"),
        ],
    )

    url = manager.build_media_url_for_device("192.168.1.66", "media-1")
    assert url.startswith("http://192.168.1.40:5000/media/media-1")


def test_media_url_uses_preferred_subnet_when_no_same_subnet(
    monkeypatch, tmp_path: Path
) -> None:
    manager = _build_manager(tmp_path, preferred_subnets=["192.168.1.0/24"])
    monkeypatch.setattr(
        manager,
        "_collect_local_ipv4_candidates",
        lambda: [
            _candidate("10.0.0.5", "10.0.0.0/24"),
            _candidate("192.168.1.40", "192.168.1.0/24"),
        ],
    )

    url = manager.build_media_url_for_device("172.20.10.9", "media-2")
    assert url.startswith("http://192.168.1.40:5000/media/media-2")


def test_media_url_fails_when_no_local_ipv4(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    monkeypatch.setattr(manager, "_collect_local_ipv4_candidates", lambda: [])

    with pytest.raises(MediaError) as err:
        manager.build_media_url_for_device("192.168.1.66", "media-3")
    assert err.value.code == "NETWORK_ADDRESS_UNRESOLVED"
