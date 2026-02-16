from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(slots=True)
class DeviceInfo:
    udn: str
    friendly_name: str
    location: str
    av_transport: str
    rendering_control: str
    last_seen_at: str
    online: bool
    protocol: str = "dlna"
    ip: str = ""
    airplay_pairing_required: bool = False
    airplay_paired: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SourceRecord:
    kind: str
    value: str
    title: str
    last_used_at: str
    row_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["id"] = payload.pop("row_id")
        return payload


@dataclass(slots=True)
class UploadMedia:
    media_id: str
    filename: str
    mime: str
    path: str
    created_at: str
    expires_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
