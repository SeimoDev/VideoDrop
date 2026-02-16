from __future__ import annotations

import ipaddress
import mimetypes
import socket
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import psutil
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from .db import Database
from .models import UploadMedia


class MediaError(RuntimeError):
    def __init__(self, message: str, code: str = "MEDIA_ERROR") -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True)
class _IPv4Candidate:
    ip: ipaddress.IPv4Address
    network: ipaddress.IPv4Network | None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_subnets(
    value: str | list[str] | tuple[str, ...] | None,
) -> list[ipaddress.IPv4Network]:
    if value is None:
        return []

    if isinstance(value, str):
        raw_items = value.replace("\n", ",").replace(";", ",").split(",")
    else:
        raw_items = list(value)

    networks: list[ipaddress.IPv4Network] = []
    seen: set[str] = set()
    for item in raw_items:
        token = str(item).strip()
        if not token:
            continue
        try:
            parsed = ipaddress.ip_network(token, strict=False)
        except ValueError as exc:
            raise MediaError(f"Invalid subnet: {token}", code="VALIDATION_ERROR") from exc
        if not isinstance(parsed, ipaddress.IPv4Network):
            raise MediaError(f"Only IPv4 subnet is supported: {token}", code="VALIDATION_ERROR")
        encoded = str(parsed)
        if encoded in seen:
            continue
        seen.add(encoded)
        networks.append(parsed)
    return networks


def infer_mime_from_url(url: str) -> str:
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    if path.endswith(".mp4"):
        return "video/mp4"
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "video/mp4"


def _candidate_priority(ip: ipaddress.IPv4Address) -> tuple[int, int]:
    # Prefer RFC1918 private addresses, and within private ranges prefer 192.168/16.
    is_private = 1 if ip.is_private else 0
    top_rank = 0
    first_octet = int(str(ip).split(".", maxsplit=1)[0])
    second_octet = int(str(ip).split(".")[1])
    if first_octet == 192 and second_octet == 168:
        top_rank = 3
    elif first_octet == 10:
        top_rank = 2
    elif first_octet == 172 and 16 <= second_octet <= 31:
        top_rank = 1
    return is_private, top_rank


class MediaManager:
    def __init__(
        self,
        db: Database,
        uploads_dir: Path,
        upload_ttl_hours: int,
        cleanup_interval_sec: int,
        host: str,
        port: int,
        public_host: str,
        public_scheme: str,
        preferred_subnets: str | list[str] | tuple[str, ...] | None = None,
        prefer_ipv4_private: bool = True,
    ) -> None:
        self._db = db
        self._uploads_dir = uploads_dir
        self._upload_ttl_hours = upload_ttl_hours
        self._cleanup_interval_sec = cleanup_interval_sec
        self._host = host
        self._port = port
        self._public_host = public_host
        self._public_scheme = public_scheme
        self._prefer_ipv4_private = bool(prefer_ipv4_private)
        self._preferred_networks: list[ipaddress.IPv4Network] = []
        self._lock = threading.RLock()
        self.set_preferred_subnets(preferred_subnets or [])

        self._uploads_dir.mkdir(parents=True, exist_ok=True)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.cleanup_expired_uploads()
        self._thread = threading.Thread(
            target=self._cleanup_loop,
            name="videodrop-media-cleanup",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(self._cleanup_interval_sec):
            self.cleanup_expired_uploads()

    def set_preferred_subnets(
        self, subnets: str | list[str] | tuple[str, ...]
    ) -> list[str]:
        networks = _parse_subnets(subnets)
        with self._lock:
            self._preferred_networks = networks
        return [str(item) for item in networks]

    def save_upload(self, file_storage: FileStorage) -> UploadMedia:
        if not file_storage or not file_storage.filename:
            raise MediaError("Upload file cannot be empty.")

        cleaned_name = secure_filename(file_storage.filename) or f"upload-{uuid.uuid4().hex}"
        suffix = Path(cleaned_name).suffix.lower() or ".bin"
        media_id = uuid.uuid4().hex
        target_path = self._uploads_dir / f"{media_id}{suffix}"

        try:
            file_storage.save(target_path)
        except Exception as exc:  # noqa: BLE001
            raise MediaError(f"Failed to save uploaded file: {exc}") from exc

        guessed_mime, _ = mimetypes.guess_type(cleaned_name)
        mime = file_storage.mimetype or guessed_mime or "video/mp4"
        created_at = _utc_now_iso()
        expires_at = (
            datetime.now(timezone.utc) + timedelta(hours=self._upload_ttl_hours)
        ).isoformat()
        upload = UploadMedia(
            media_id=media_id,
            filename=cleaned_name,
            mime=mime,
            path=str(target_path.resolve()),
            created_at=created_at,
            expires_at=expires_at,
        )
        self._db.save_upload(upload)
        return upload

    def get_upload(self, media_id: str) -> UploadMedia | None:
        upload = self._db.get_upload(media_id)
        if upload is None:
            return None

        if upload.expires_at <= _utc_now_iso():
            self._remove_upload(upload)
            return None

        path = Path(upload.path)
        if not path.exists():
            self._db.delete_upload(upload.media_id)
            return None
        return upload

    def cleanup_expired_uploads(self) -> int:
        expired = self._db.list_expired_uploads(_utc_now_iso())
        for upload in expired:
            self._remove_upload(upload)
        return len(expired)

    def _remove_upload(self, upload: UploadMedia) -> None:
        path = Path(upload.path)
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        self._db.delete_upload(upload.media_id)

    def build_media_url_for_device(self, target_device_ip: str, media_id: str) -> str:
        host = self._resolve_public_host(target_device_ip)
        return f"{self._public_scheme}://{host}:{self._port}/media/{media_id}"

    def _collect_local_ipv4_candidates(self) -> list[_IPv4Candidate]:
        candidates: list[_IPv4Candidate] = []
        seen: set[str] = set()
        for addresses in psutil.net_if_addrs().values():
            for item in addresses:
                if item.family != socket.AF_INET:
                    continue
                raw_ip = str(item.address or "").strip()
                if not raw_ip or raw_ip in seen:
                    continue
                try:
                    parsed_ip = ipaddress.ip_address(raw_ip)
                except ValueError:
                    continue
                if not isinstance(parsed_ip, ipaddress.IPv4Address):
                    continue
                if parsed_ip.is_loopback or parsed_ip.is_link_local:
                    continue

                network: ipaddress.IPv4Network | None = None
                raw_netmask = str(item.netmask or "").strip()
                if raw_netmask:
                    try:
                        network = ipaddress.ip_network(
                            f"{parsed_ip}/{raw_netmask}",
                            strict=False,
                        )
                    except ValueError:
                        network = None

                seen.add(raw_ip)
                candidates.append(_IPv4Candidate(ip=parsed_ip, network=network))
        return candidates

    def _resolve_public_host(self, target_device_ip: str) -> str:
        if self._public_host:
            return self._public_host

        if self._host not in {"0.0.0.0", "::", ""}:
            return self._host

        candidates = self._collect_local_ipv4_candidates()
        if not candidates:
            raise MediaError(
                "Unable to resolve local IPv4 for media URL.",
                code="NETWORK_ADDRESS_UNRESOLVED",
            )

        target_ip: ipaddress.IPv4Address | None = None
        try:
            parsed = ipaddress.ip_address(target_device_ip)
            if isinstance(parsed, ipaddress.IPv4Address):
                target_ip = parsed
        except ValueError:
            target_ip = None

        def _pick_best(items: list[_IPv4Candidate]) -> _IPv4Candidate:
            if not items:
                raise MediaError(
                    "Unable to resolve local IPv4 for media URL.",
                    code="NETWORK_ADDRESS_UNRESOLVED",
                )
            if self._prefer_ipv4_private:
                items = sorted(
                    items,
                    key=lambda it: _candidate_priority(it.ip),
                    reverse=True,
                )
            return items[0]

        if target_ip is not None:
            matched_same_subnet = [
                item
                for item in candidates
                if item.network is not None and target_ip in item.network
            ]
            if matched_same_subnet:
                return str(_pick_best(matched_same_subnet).ip)

        with self._lock:
            preferred_networks = tuple(self._preferred_networks)
        if preferred_networks:
            matched_preferred = [
                item
                for item in candidates
                if any(item.ip in network for network in preferred_networks)
            ]
            if matched_preferred:
                return str(_pick_best(matched_preferred).ip)

        candidate_map = {str(item.ip): item for item in candidates}
        for route_target in [target_device_ip, "8.8.8.8"]:
            if not route_target:
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.connect((route_target, 9))
                    local_ip = sock.getsockname()[0]
                if local_ip in candidate_map:
                    return local_ip
            except OSError:
                continue

        if self._prefer_ipv4_private:
            private_candidates = [item for item in candidates if item.ip.is_private]
            if private_candidates:
                return str(_pick_best(private_candidates).ip)

        return str(candidates[0].ip)
