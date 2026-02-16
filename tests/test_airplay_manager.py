from __future__ import annotations

from pathlib import Path

import pytest

from app.db import Database
from app.dlna import DlnaError, DlnaManager


def _build_manager(tmp_path: Path) -> DlnaManager:
    db = Database(tmp_path / "videodrop.db")
    db.init_schema()
    return DlnaManager(
        db=db,
        discovery_timeout_sec=1,
        discovery_interval_sec=60,
    )


def test_airplay_legacy_discovery_is_visible_in_device_list(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [])
    monkeypatch.setattr(
        manager,
        "_discover_airplay_legacy",
        lambda strict: [
            {
                "udn": "airplay:test-device",
                "friendly_name": "Living Room AirPlay",
                "host": "192.168.1.66",
                "port": 7000,
                "device_id": "00:11:22:33:44:55",
            }
        ],
    )
    monkeypatch.setattr(manager, "_discover_airplay2", lambda strict: [])

    devices = manager.discover_now(strict=True)
    assert len(devices) == 1
    assert devices[0].protocol == "airplay_legacy"
    assert devices[0].friendly_name == "Living Room AirPlay"
    assert manager.get_device_ip("airplay:test-device") == "192.168.1.66"


def test_airplay2_discovery_marks_pairing_required(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [])
    monkeypatch.setattr(manager, "_discover_airplay_legacy", lambda strict: [])
    monkeypatch.setattr(
        manager,
        "_discover_airplay2",
        lambda strict: [
            {
                "udn": "airplay:appletv",
                "friendly_name": "Bedroom Apple TV",
                "host": "192.168.1.88",
                "port": 7000,
                "identifier": "AA:BB:CC:DD:EE:FF",
                "config": object(),
                "paired": False,
            }
        ],
    )

    devices = manager.discover_now(strict=True)
    assert len(devices) == 1
    assert devices[0].protocol == "airplay2"
    assert devices[0].airplay_pairing_required is True
    assert devices[0].airplay_paired is False


def test_airplay2_cast_returns_pairing_required(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [])
    monkeypatch.setattr(manager, "_discover_airplay_legacy", lambda strict: [])
    monkeypatch.setattr(
        manager,
        "_discover_airplay2",
        lambda strict: [
            {
                "udn": "airplay:appletv",
                "friendly_name": "Apple TV",
                "host": "192.168.1.90",
                "port": 7000,
                "identifier": "AA:BB:CC:DD:EE:11",
                "config": object(),
                "paired": False,
            }
        ],
    )
    manager.discover_now(strict=True)

    def _raise_auth(coro, timeout=None):
        _ = timeout
        coro.close()
        raise RuntimeError("auth failed")

    monkeypatch.setattr(
        manager,
        "_run_async",
        _raise_auth,
    )
    monkeypatch.setattr(
        manager,
        "_translate_airplay2_exception",
        lambda exc: DlnaError("pairing required", code="AIRPLAY_PAIRING_REQUIRED"),
    )

    with pytest.raises(DlnaError) as err:
        manager.cast_url(
            "airplay:appletv",
            url="http://example.com/video.mp4",
            title="Test",
            mime="video/mp4",
        )
    assert err.value.code == "AIRPLAY_PAIRING_REQUIRED"


def test_airplay2_can_fallback_to_legacy(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [])
    monkeypatch.setattr(
        manager,
        "_discover_airplay_legacy",
        lambda strict: [
            {
                "udn": "airplay:legacy",
                "friendly_name": "Apple TV Legacy",
                "host": "192.168.1.70",
                "port": 7000,
                "device_id": "legacy-device",
            }
        ],
    )
    monkeypatch.setattr(
        manager,
        "_discover_airplay2",
        lambda strict: [
            {
                "udn": "airplay:airplay2",
                "friendly_name": "Apple TV AirPlay2",
                "host": "192.168.1.70",
                "port": 7000,
                "identifier": "AA:BB:CC:DD:EE:22",
                "config": object(),
                "paired": True,
            }
        ],
    )
    manager.discover_now(strict=True)

    def _raise_connect(coro, timeout=None):
        _ = timeout
        coro.close()
        raise RuntimeError("connect failed")

    monkeypatch.setattr(
        manager,
        "_run_async",
        _raise_connect,
    )
    monkeypatch.setattr(
        manager,
        "_translate_airplay2_exception",
        lambda exc: DlnaError("connect failed", code="AIRPLAY2_CONNECT_FAILED"),
    )
    captured: dict[str, str] = {}

    def _fake_airplay_request(udn, method, path, **kwargs):
        captured["udn"] = udn
        captured["method"] = method
        captured["path"] = path
        return None

    monkeypatch.setattr(manager, "_airplay_request", _fake_airplay_request)

    manager.cast_url(
        "airplay:airplay2",
        url="http://example.com/video.mp4",
        title="Test",
        mime="video/mp4",
    )
    assert captured["udn"] == "airplay:airplay2"
    assert captured["method"] == "POST"
    assert captured["path"] == "/play"


def test_airplay2_volume_control_is_unsupported(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [])
    monkeypatch.setattr(manager, "_discover_airplay_legacy", lambda strict: [])
    monkeypatch.setattr(
        manager,
        "_discover_airplay2",
        lambda strict: [
            {
                "udn": "airplay:appletv",
                "friendly_name": "Apple TV",
                "host": "192.168.1.91",
                "port": 7000,
                "identifier": "AA:BB:CC:DD:EE:33",
                "config": object(),
                "paired": True,
            }
        ],
    )
    manager.discover_now(strict=True)

    with pytest.raises(DlnaError) as err:
        manager.set_volume("airplay:appletv", 30)
    assert err.value.code == "CONTROL_UNSUPPORTED"
