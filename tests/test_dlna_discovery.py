from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import Database
from app.dlna import DlnaManager


class _FakeService:
    def __init__(self, service_type: str) -> None:
        self.name = service_type.split(":")[-2]
        self.service_type = service_type
        self.service_id = f"urn:upnp-org:serviceId:{self.name}"


class _FakeDlnaDevice:
    def __init__(
        self,
        *,
        location: str,
        friendly_name: str = "Mock TV",
        UDN: str | None = None,
        udn: str | None = None,
        with_services: bool = True,
    ) -> None:
        self.location = location
        self.friendly_name = friendly_name
        self.UDN = UDN
        self.udn = udn
        if with_services:
            self.services = [
                _FakeService("urn:schemas-upnp-org:service:AVTransport:1"),
                _FakeService("urn:schemas-upnp-org:service:RenderingControl:1"),
            ]
        else:
            self.services = []


def _build_manager(tmp_path: Path, discovery_debug: bool = False) -> DlnaManager:
    db = Database(tmp_path / "videodrop.db")
    db.init_schema()
    return DlnaManager(
        db=db,
        discovery_timeout_sec=1,
        discovery_interval_sec=60,
        discovery_debug=discovery_debug,
    )


def test_dlna_discovery_uses_lowercase_udn(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    device = _FakeDlnaDevice(
        location="http://192.168.1.52:49153/description.xml",
        UDN=None,
        udn="uuid:lowercase-udn-1",
    )
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [device])
    monkeypatch.setattr(manager, "_discover_airplay_legacy", lambda strict: [])
    monkeypatch.setattr(manager, "_discover_airplay2", lambda strict: [])

    devices = manager.discover_now(strict=True)
    assert len(devices) == 1
    assert devices[0].protocol == "dlna"
    assert devices[0].udn == "uuid:lowercase-udn-1"


def test_extract_udn_from_description_xml(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    device = _FakeDlnaDevice(
        location="http://192.168.1.53:49153/description.xml",
        UDN=None,
        udn=None,
    )
    xml_body = """<?xml version='1.0'?>
    <root>
      <device>
        <UDN>uuid:from-xml-123</UDN>
      </device>
    </root>
    """
    response = SimpleNamespace(
        text=xml_body,
        raise_for_status=lambda: None,
    )
    monkeypatch.setattr("app.dlna.requests.get", lambda *args, **kwargs: response)
    extracted = manager._extract_dlna_udn(device)
    assert extracted == "uuid:from-xml-123"


def test_extract_udn_falls_back_to_location_hash(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    location = "http://192.168.1.54:49153/description.xml"
    device = _FakeDlnaDevice(location=location, UDN=None, udn=None)
    monkeypatch.setattr(manager, "_extract_udn_from_description", lambda _location: "")
    extracted = manager._extract_dlna_udn(device)
    assert extracted.startswith("uuid:loc:")
    assert extracted == manager._extract_dlna_udn(device)


def test_hostname_subnet_filter_uses_dns_resolution(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    manager.set_scan_subnets(["192.168.1.0/24"])

    def _fake_getaddrinfo(host, *_args, **_kwargs):
        if host == "tv.local":
            return [(None, None, None, None, ("192.168.1.77", 0))]
        return [(None, None, None, None, ("10.0.0.20", 0))]

    monkeypatch.setattr("app.dlna.socket.getaddrinfo", _fake_getaddrinfo)
    assert manager._is_ip_allowed_by_subnets("tv.local") is True
    assert manager._is_ip_allowed_by_subnets("other.local") is False


def test_dlna_discovery_triggers_directed_fallback(monkeypatch, tmp_path: Path) -> None:
    manager = _build_manager(tmp_path)
    fallback_device = _FakeDlnaDevice(
        location="http://192.168.1.60:1400/description.xml",
        udn="uuid:fallback-tv-1",
    )
    monkeypatch.setattr("app.dlna.upnpclient.discover", lambda timeout: [])
    monkeypatch.setattr(
        manager,
        "_discover_dlna_via_directed_ssdp",
        lambda strict: [fallback_device],
    )
    discovered = manager._discover_dlna(strict=True)
    assert len(discovered) == 1
    assert discovered[0].udn == "uuid:fallback-tv-1"


def test_discovery_debug_emits_summary_logs(
    monkeypatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = _build_manager(tmp_path, discovery_debug=True)
    monkeypatch.setattr(manager, "_discover_dlna", lambda strict: [])
    monkeypatch.setattr(manager, "_discover_airplay_legacy", lambda strict: [])
    monkeypatch.setattr(manager, "_discover_airplay2", lambda strict: [])

    caplog.set_level(logging.WARNING)
    manager.discover_now(strict=False)

    assert any("discover summary" in record.message for record in caplog.records)
