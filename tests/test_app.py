from __future__ import annotations

import io
import uuid
from pathlib import Path

import pytest

from app import create_app
from app.dlna import DlnaError
from app.dlna import parse_scan_subnets
from app.models import DeviceInfo, UploadMedia


class FakeDlnaManager:
    def __init__(self) -> None:
        self.device = DeviceInfo(
            udn="uuid:test-device",
            friendly_name="Test TV",
            location="http://192.168.1.100:1400/desc.xml",
            av_transport="urn:schemas-upnp-org:service:AVTransport:1",
            rendering_control="urn:schemas-upnp-org:service:RenderingControl:1",
            last_seen_at="2026-01-01T00:00:00+00:00",
            online=True,
        )
        self.commands: list[tuple[str, dict[str, object]]] = []
        self.scan_subnets: list[str] = []
        self.protocol = "dlna"

    def list_devices(self) -> list[DeviceInfo]:
        return [DeviceInfo(**{**self.device.to_dict(), "protocol": self.protocol})]

    def discover_now(self, strict: bool = True) -> list[DeviceInfo]:
        _ = strict
        return self.list_devices()

    def get_scan_subnets(self) -> list[str]:
        return list(self.scan_subnets)

    def set_scan_subnets(self, subnets) -> list[str]:
        self.scan_subnets = parse_scan_subnets(subnets)
        return list(self.scan_subnets)

    def get_device_ip(self, udn: str) -> str:
        if udn != self.device.udn:
            raise RuntimeError("unknown device")
        return "192.168.1.100"

    def cast_url(self, udn: str, url: str, title: str, mime: str) -> None:
        self.commands.append(
            (
                "cast_url",
                {
                    "udn": udn,
                    "url": url,
                    "title": title,
                    "mime": mime,
                },
            )
        )

    def play(self, udn: str) -> None:
        self.commands.append(("play", {"udn": udn}))

    def pause(self, udn: str) -> None:
        self.commands.append(("pause", {"udn": udn}))

    def stop(self, udn: str) -> None:
        self.commands.append(("stop", {"udn": udn}))

    def seek(self, udn: str, position_sec: int) -> None:
        self.commands.append(("seek", {"udn": udn, "position_sec": position_sec}))

    def set_volume(self, udn: str, volume: int) -> None:
        self.commands.append(("set_volume", {"udn": udn, "volume": volume}))

    def set_mute(self, udn: str, mute: bool) -> None:
        self.commands.append(("set_mute", {"udn": udn, "mute": mute}))

    def start_airplay_pairing(self, udn: str) -> dict[str, object]:
        if udn != self.device.udn:
            raise DlnaError("unknown device", code="VALIDATION_ERROR")
        return {
            "pairing_id": "pair-id-1",
            "device_provides_pin": True,
            "expires_at": "2099-01-01T00:00:00+00:00",
        }

    def finish_airplay_pairing(self, pairing_id: str, pin: str) -> dict[str, object]:
        if pairing_id != "pair-id-1" or pin != "1234":
            raise DlnaError("pairing failed", code="AIRPLAY_PAIRING_FAILED")
        return {"device_udn": self.device.udn, "paired": True}

    def cancel_airplay_pairing(self, pairing_id: str) -> dict[str, object]:
        if pairing_id != "pair-id-1":
            raise DlnaError("pairing failed", code="AIRPLAY_PAIRING_FAILED")
        return {"cancelled": True}


class FakeMediaManager:
    def __init__(self, tmp_path: Path) -> None:
        self.base = tmp_path
        self.base.mkdir(parents=True, exist_ok=True)
        self.uploads: dict[str, UploadMedia] = {}

    def save_upload(self, file_storage) -> UploadMedia:
        media_id = uuid.uuid4().hex
        target_path = self.base / f"{media_id}.mp4"
        file_storage.save(target_path)
        upload = UploadMedia(
            media_id=media_id,
            filename=file_storage.filename,
            mime=file_storage.mimetype or "video/mp4",
            path=str(target_path),
            created_at="2026-01-01T00:00:00+00:00",
            expires_at="2099-01-01T00:00:00+00:00",
        )
        self.uploads[media_id] = upload
        return upload

    def get_upload(self, media_id: str) -> UploadMedia | None:
        return self.uploads.get(media_id)

    def build_media_url_for_device(self, target_device_ip: str, media_id: str) -> str:
        _ = target_device_ip
        return f"http://127.0.0.1:5000/media/{media_id}"

    def set_preferred_subnets(self, subnets) -> list[str]:
        return parse_scan_subnets(subnets)


@pytest.fixture()
def app(tmp_path: Path):
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "PIN_CODE": "123456",
            "HOST": "127.0.0.1",
            "PORT": 5000,
            "PUBLIC_HOST": "127.0.0.1",
            "STORAGE_ROOT": tmp_path / "storage",
            "UPLOADS_DIR": tmp_path / "storage" / "uploads",
            "DATABASE_PATH": tmp_path / "storage" / "test.db",
        }
    )
    app.extensions["videodrop_dlna"] = FakeDlnaManager()
    app.extensions["videodrop_media"] = FakeMediaManager(tmp_path / "uploads")
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


def _login(client) -> None:
    response = client.post("/login", data={"pin": "123456"})
    assert response.status_code in {302, 303}


def test_api_requires_login(client) -> None:
    response = client.get("/api/devices")
    payload = response.get_json()
    assert response.status_code == 401
    assert payload["ok"] is False
    assert payload["error"]["code"] == "UNAUTHORIZED"


def test_login_and_devices_endpoint(client) -> None:
    _login(client)
    response = client.get("/api/devices")
    payload = response.get_json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["data"]["devices"][0]["friendly_name"] == "Test TV"


def test_cast_url_validation(client) -> None:
    _login(client)
    response = client.post(
        "/api/cast/url",
        json={
            "device_udn": "uuid:test-device",
            "url": "ftp://example.com/video.mp4",
        },
    )
    payload = response.get_json()
    assert response.status_code == 400
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_URL"


def test_volume_validation(client) -> None:
    _login(client)
    response = client.post(
        "/api/control/volume",
        json={"device_udn": "uuid:test-device", "volume": 101},
    )
    payload = response.get_json()
    assert response.status_code == 400
    assert payload["ok"] is False
    assert payload["error"]["code"] == "VALIDATION_ERROR"


def test_upload_cast_and_media_stream(client) -> None:
    _login(client)
    response = client.post(
        "/api/cast/upload",
        data={
            "device_udn": "uuid:test-device",
            "file": (io.BytesIO(b"fake-video"), "sample.mp4"),
        },
        content_type="multipart/form-data",
    )
    payload = response.get_json()
    assert response.status_code == 200
    assert payload["ok"] is True
    media_id = payload["data"]["media_id"]

    media_response = client.get(f"/media/{media_id}")
    assert media_response.status_code == 200
    assert media_response.data == b"fake-video"

    recent_response = client.get("/api/recent-sources")
    recent_payload = recent_response.get_json()
    assert recent_response.status_code == 200
    assert recent_payload["ok"] is True
    assert recent_payload["data"]["sources"][0]["kind"] == "upload"


def test_scan_subnets_get_and_set(client) -> None:
    _login(client)

    initial = client.get("/api/settings/scan-subnets")
    initial_payload = initial.get_json()
    assert initial.status_code == 200
    assert initial_payload["ok"] is True
    assert initial_payload["data"]["subnets"] == []

    update = client.post(
        "/api/settings/scan-subnets",
        json={"subnets": "192.168.1.0/24\n10.0.0.0/24"},
    )
    update_payload = update.get_json()
    assert update.status_code == 200
    assert update_payload["ok"] is True
    assert update_payload["data"]["subnets"] == ["192.168.1.0/24", "10.0.0.0/24"]
    assert len(update_payload["data"]["devices"]) == 1


def test_scan_subnets_invalid_value(client) -> None:
    _login(client)
    response = client.post(
        "/api/settings/scan-subnets",
        json={"subnets": "192.168.1.999/24"},
    )
    payload = response.get_json()
    assert response.status_code == 400
    assert payload["ok"] is False
    assert payload["error"]["code"] == "VALIDATION_ERROR"


def test_airplay_pairing_endpoints(client, app) -> None:
    _login(client)
    fake_manager = app.extensions["videodrop_dlna"]
    fake_manager.protocol = "airplay2"

    start = client.post(
        "/api/airplay/pair/start",
        json={"device_udn": "uuid:test-device"},
    )
    start_payload = start.get_json()
    assert start.status_code == 200
    assert start_payload["ok"] is True
    assert start_payload["data"]["pairing_id"] == "pair-id-1"

    finish = client.post(
        "/api/airplay/pair/finish",
        json={"pairing_id": "pair-id-1", "pin": "1234"},
    )
    finish_payload = finish.get_json()
    assert finish.status_code == 200
    assert finish_payload["ok"] is True
    assert finish_payload["data"]["paired"] is True

    cancel = client.post(
        "/api/airplay/pair/cancel",
        json={"pairing_id": "pair-id-1"},
    )
    cancel_payload = cancel.get_json()
    assert cancel.status_code == 200
    assert cancel_payload["ok"] is True
    assert cancel_payload["data"]["cancelled"] is True
