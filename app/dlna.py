from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
import select
import socket
import threading
import time
import uuid
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape
import xml.etree.ElementTree as ET

import psutil
import requests
import upnpclient
from zeroconf import IPVersion, ServiceBrowser, ServiceStateChange, Zeroconf

from .db import Database
from .models import DeviceInfo

try:
    import pyatv
    from pyatv import exceptions as pyatv_exceptions
    from pyatv.const import Protocol

    PYATV_AVAILABLE = True
except Exception:  # noqa: BLE001
    pyatv = None
    pyatv_exceptions = None
    Protocol = None
    PYATV_AVAILABLE = False


class DlnaError(RuntimeError):
    def __init__(self, message: str, code: str = "DLNA_ERROR") -> None:
        super().__init__(message)
        self.code = code


AIRPLAY_SERVICE_TYPE = "_airplay._tcp.local."
AIRPLAY_PAIR_TTL_SEC = 300
SSDP_TARGET = ("239.255.255.250", 1900)
SSDP_DISCOVERY_ST = ("ssdp:all", "upnp:rootdevice")

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class _AirPlayPairSession:
    pairing_id: str
    udn: str
    identifier: str
    config: Any
    handler: Any
    expires_at_ts: float


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _from_timestamp_iso(value: float) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def parse_scan_subnets(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = value.replace("\n", ",").replace(";", ",").split(",")
    else:
        raw_items = list(value)

    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        token = str(item).strip()
        if not token:
            continue
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError as exc:
            raise DlnaError(f"Invalid scan subnet: {token}", code="VALIDATION_ERROR") from exc
        encoded = str(network)
        if encoded not in seen:
            seen.add(encoded)
            normalized.append(encoded)
    return normalized


def _ssdp_request_payload(st: str, mx: int) -> bytes:
    return "\r\n".join(
        [
            "M-SEARCH * HTTP/1.1",
            f"ST: {st}",
            f"MX: {max(int(mx), 1)}",
            'MAN: "ssdp:discover"',
            f"HOST: {SSDP_TARGET[0]}:{SSDP_TARGET[1]}",
            "",
            "",
        ]
    ).encode("utf-8")


def _ssdp_extract_location(response: str) -> str | None:
    match = re.search(r"(?im)^location:\s*(\S+)\s*$", response)
    if not match:
        return None
    return str(match.group(1)).strip()


def _extract_udn_from_description_xml(xml_text: str) -> str:
    if not xml_text.strip():
        return ""
    try:
        root = ET.fromstring(xml_text)
        for node in root.iter():
            if str(node.tag).lower().endswith("udn"):
                value = str(node.text or "").strip()
                if value:
                    return value
    except ET.ParseError:
        pass
    match = re.search(r"(?is)<UDN>\s*(.*?)\s*</UDN>", xml_text)
    if match:
        return str(match.group(1)).strip()
    return ""


def _find_service(device: Any, keyword: str) -> Any | None:
    token = keyword.lower()
    for service in getattr(device, "services", []):
        name = str(getattr(service, "name", "")).lower()
        service_type = str(getattr(service, "service_type", "")).lower()
        service_id = str(getattr(service, "service_id", "")).lower()
        if token in name or token in service_type or token in service_id:
            return service
    return None


def _format_rel_time(position_sec: int) -> str:
    total = max(position_sec, 0)
    hours = total // 3600
    minutes = (total % 3600) // 60
    seconds = total % 60
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def _build_didl_metadata(url: str, title: str, mime: str) -> str:
    safe_url = escape(url)
    safe_title = escape(title or "VideoDrop Stream")
    safe_mime = escape(mime or "video/mp4")
    return (
        '<?xml version="1.0"?>'
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{safe_title}</dc:title>"
        "<upnp:class>object.item.videoItem</upnp:class>"
        f'<res protocolInfo="http-get:*:{safe_mime}:*">{safe_url}</res>'
        "</item>"
        "</DIDL-Lite>"
    )


def _airplay_name_from_service(service_name: str) -> str:
    suffix = f".{AIRPLAY_SERVICE_TYPE}"
    if service_name.endswith(suffix):
        return service_name[: -len(suffix)] or "AirPlay Device"
    return service_name or "AirPlay Device"


def _sanitize_airplay_token(token: str) -> str:
    return token.replace(":", "").replace("-", "").replace(" ", "").lower()


def _airplay_udn(token: str, host: str, port: int) -> str:
    cleaned = _sanitize_airplay_token(token)
    if cleaned:
        return f"airplay:{cleaned}"
    return f"airplay:{host}:{port}"


def _volume_percent_to_airplay_db(volume: int) -> float:
    return -30.0 + (max(0, min(100, volume)) / 100.0) * 30.0


class DlnaManager:
    def __init__(
        self,
        db: Database,
        discovery_timeout_sec: int = 4,
        discovery_interval_sec: int = 30,
        scan_subnets: list[str] | tuple[str, ...] | None = None,
        discovery_debug: bool = False,
    ) -> None:
        self._db = db
        self._discovery_timeout_sec = discovery_timeout_sec
        self._discovery_interval_sec = discovery_interval_sec
        self._discovery_debug = bool(discovery_debug)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._async_loop_thread: threading.Thread | None = None
        self._async_loop_ready = threading.Event()

        self._devices: dict[str, DeviceInfo] = {}
        self._dlna_live_devices: dict[str, Any] = {}
        self._device_protocols: dict[str, str] = {}
        self._airplay_targets: dict[str, tuple[str, int]] = {}
        self._airplay_last_volume_db: dict[str, float] = {}
        self._airplay2_configs: dict[str, Any] = {}
        self._airplay2_identifiers: dict[str, str] = {}
        self._airplay2_legacy_available: dict[str, bool] = {}
        self._airplay_pair_sessions: dict[str, _AirPlayPairSession] = {}
        self._udn_by_location_cache: dict[str, str] = {}

        self._scan_subnets: list[str] = []
        self._scan_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        self.set_scan_subnets(scan_subnets or [])

        for info in self._db.list_known_devices():
            self._devices[info.udn] = info
            self._device_protocols[info.udn] = info.protocol or "dlna"

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._start_async_loop()
        self.discover_now(strict=False)
        self._thread = threading.Thread(
            target=self._discovery_loop,
            name="videodrop-discovery",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._close_all_pairing_sessions()
        self._stop_async_loop()

    def _start_async_loop(self) -> None:
        if self._async_loop_thread and self._async_loop_thread.is_alive():
            return

        self._async_loop_ready.clear()

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self._lock:
                self._async_loop = loop
            self._async_loop_ready.set()
            try:
                loop.run_forever()
            finally:
                pending = asyncio.all_tasks(loop)
                if pending:
                    for task in pending:
                        task.cancel()
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
                with self._lock:
                    self._async_loop = None

        self._async_loop_thread = threading.Thread(
            target=_worker,
            name="videodrop-airplay2-loop",
            daemon=True,
        )
        self._async_loop_thread.start()
        self._async_loop_ready.wait(timeout=2.0)

    def _stop_async_loop(self) -> None:
        with self._lock:
            loop = self._async_loop
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        if self._async_loop_thread and self._async_loop_thread.is_alive():
            self._async_loop_thread.join(timeout=2.0)

    def _run_async(self, coro: Any, timeout: float | None = None) -> Any:
        with self._lock:
            loop = self._async_loop
        if loop is None:
            raise DlnaError(
                "AirPlay2 runtime loop is not available.",
                code="AIRPLAY2_RUNTIME_ERROR",
            )
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError as exc:
            future.cancel()
            raise DlnaError("AirPlay2 operation timed out.", code="AIRPLAY2_TIMEOUT") from exc

    def _discovery_loop(self) -> None:
        while not self._stop_event.wait(self._discovery_interval_sec):
            self.discover_now(strict=False)

    def list_devices(self) -> list[DeviceInfo]:
        with self._lock:
            items = list(self._devices.values())
        items.sort(key=lambda item: (not item.online, item.protocol, item.friendly_name.lower()))
        return items

    def get_scan_subnets(self) -> list[str]:
        with self._lock:
            return list(self._scan_subnets)

    def set_scan_subnets(self, subnets: str | list[str] | tuple[str, ...]) -> list[str]:
        parsed = parse_scan_subnets(subnets)
        networks = [ipaddress.ip_network(item, strict=False) for item in parsed]
        with self._lock:
            self._scan_subnets = parsed
            self._scan_networks = networks
        return parsed

    def _debug_log(self, message: str, *args: Any) -> None:
        if not self._discovery_debug:
            return
        LOGGER.warning("[discovery] " + message, *args)

    def _resolve_host_ipv4(self, host: str) -> list[str]:
        token = str(host or "").strip()
        if not token:
            return []
        try:
            parsed = ipaddress.ip_address(token)
            if isinstance(parsed, ipaddress.IPv4Address):
                return [str(parsed)]
            return []
        except ValueError:
            pass

        addresses: list[str] = []
        seen: set[str] = set()
        try:
            infos = socket.getaddrinfo(token, None, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            return []
        for info in infos:
            ip_value = str(info[4][0]).strip()
            if not ip_value or ip_value in seen:
                continue
            seen.add(ip_value)
            addresses.append(ip_value)
        return addresses

    def _is_ip_allowed_by_subnets_detailed(
        self,
        ip_value: str | None,
    ) -> tuple[bool, str, list[str]]:
        if not ip_value:
            return False, "invalid_location", []
        with self._lock:
            networks = tuple(self._scan_networks)
        resolved = self._resolve_host_ipv4(ip_value)
        if not networks:
            return True, "allowed_no_filter", resolved
        if not resolved:
            return False, "invalid_location", resolved

        for token in resolved:
            try:
                parsed = ipaddress.ip_address(token)
            except ValueError:
                continue
            if any(parsed in network for network in networks):
                return True, "allowed", resolved
        return False, "subnet_filtered", resolved

    def _is_ip_allowed_by_subnets(self, ip_value: str | None) -> bool:
        allowed, _reason, _resolved = self._is_ip_allowed_by_subnets_detailed(ip_value)
        return allowed

    def _discover_dlna(self, strict: bool) -> list[Any]:
        started = time.perf_counter()
        try:
            primary = upnpclient.discover(timeout=self._discovery_timeout_sec)
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise DlnaError(f"DLNA discovery failed: {exc}", code="DISCOVERY_FAILED") from exc
            self._debug_log("DLNA primary discover failed: %s", exc)
            primary = []

        primary_usable = self._estimate_usable_dlna_count(primary)
        fallback: list[Any] = []
        if not primary or primary_usable == 0:
            fallback = self._discover_dlna_via_directed_ssdp(strict=strict)

        merged: list[Any] = []
        seen_udns: set[str] = set()
        seen_locations: set[str] = set()
        for device in [*primary, *fallback]:
            udn_hint = ""
            try:
                udn_hint = self._extract_dlna_udn(device)
            except Exception:  # noqa: BLE001
                udn_hint = ""
            location = str(getattr(device, "location", "") or "").strip()
            if udn_hint and udn_hint in seen_udns:
                continue
            if location and location in seen_locations:
                continue
            if udn_hint:
                seen_udns.add(udn_hint)
            if location:
                seen_locations.add(location)
            merged.append(device)

        self._debug_log(
            "DLNA discover finished: primary=%d usable_primary=%d fallback=%d merged=%d elapsed=%.2fs",
            len(primary),
            primary_usable,
            len(fallback),
            len(merged),
            time.perf_counter() - started,
        )
        return merged

    def _estimate_usable_dlna_count(self, devices: list[Any]) -> int:
        total = 0
        for raw_device in devices:
            av_transport = _find_service(raw_device, "AVTransport")
            rendering_control = _find_service(raw_device, "RenderingControl")
            if av_transport is None or rendering_control is None:
                continue
            location = str(getattr(raw_device, "location", "")).strip()
            host = urlparse(location).hostname
            if not self._is_ip_allowed_by_subnets(host):
                continue
            total += 1
        return total

    def _iter_scan_source_ips(self) -> list[str]:
        with self._lock:
            networks = tuple(self._scan_networks)
        candidates: list[str] = []
        seen: set[str] = set()
        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family != socket.AF_INET:
                    continue
                ip_value = str(addr.address or "").strip()
                if not ip_value or ip_value in seen or ip_value == "127.0.0.1":
                    continue
                try:
                    parsed = ipaddress.ip_address(ip_value)
                except ValueError:
                    continue
                if not isinstance(parsed, ipaddress.IPv4Address):
                    continue
                if parsed.is_loopback or parsed.is_link_local:
                    continue
                if networks and not any(parsed in network for network in networks):
                    continue
                seen.add(ip_value)
                candidates.append(ip_value)
        return candidates

    def _discover_dlna_via_directed_ssdp(self, strict: bool) -> list[Any]:
        source_ips = self._iter_scan_source_ips()
        if not source_ips:
            self._debug_log("DLNA directed SSDP skipped: no eligible source IPv4 addresses")
            return []

        payloads = [
            _ssdp_request_payload(st=service_type, mx=self._discovery_timeout_sec)
            for service_type in SSDP_DISCOVERY_ST
        ]
        sockets: list[socket.socket] = []
        locations: set[str] = set()
        deadline = time.time() + float(self._discovery_timeout_sec)

        try:
            for ip_value in source_ips:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                    sock.bind((ip_value, 0))
                    sock.setblocking(False)
                    sockets.append(sock)
                except OSError as exc:
                    self._debug_log("DLNA directed SSDP bind failed: ip=%s error=%s", ip_value, exc)

            if not sockets:
                self._debug_log("DLNA directed SSDP skipped: no sockets available")
                return []

            for sock in sockets:
                for payload in payloads:
                    try:
                        sock.sendto(payload, SSDP_TARGET)
                    except OSError:
                        continue

            while sockets:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                ready, _w, _e = select.select(sockets, [], [], remaining)
                if not ready:
                    break
                for sock in ready:
                    try:
                        raw_data, _peer = sock.recvfrom(65535)
                    except OSError:
                        continue
                    text = raw_data.decode("utf-8", errors="ignore")
                    location = _ssdp_extract_location(text)
                    if location:
                        locations.add(location)
        finally:
            for sock in sockets:
                try:
                    sock.close()
                except OSError:
                    pass

        devices: list[Any] = []
        for location in sorted(locations):
            try:
                devices.append(upnpclient.Device(location))
            except Exception as exc:  # noqa: BLE001
                self._debug_log("DLNA directed SSDP ignored invalid location=%s error=%s", location, exc)
                continue

        self._debug_log(
            "DLNA directed SSDP finished: source_ips=%d locations=%d devices=%d",
            len(source_ips),
            len(locations),
            len(devices),
        )
        return devices

    def _extract_udn_from_description(self, location: str) -> str:
        token = str(location or "").strip()
        if not token:
            return ""
        cached = self._udn_by_location_cache.get(token)
        if cached is not None:
            return cached
        try:
            response = requests.get(token, timeout=min(self._discovery_timeout_sec, 4))
            response.raise_for_status()
            extracted = _extract_udn_from_description_xml(response.text)
        except Exception as exc:  # noqa: BLE001
            self._debug_log("DLNA description fetch failed: location=%s error=%s", token, exc)
            extracted = ""
        self._udn_by_location_cache[token] = extracted
        return extracted

    def _extract_dlna_udn(self, raw_device: Any) -> str:
        for attr in ["UDN", "udn"]:
            value = str(getattr(raw_device, attr, "") or "").strip()
            if value:
                return value
        location = str(getattr(raw_device, "location", "") or "").strip()
        extracted = self._extract_udn_from_description(location)
        if extracted:
            return extracted
        if location:
            digest = hashlib.sha1(location.encode("utf-8"), usedforsecurity=False).hexdigest()
            return f"uuid:loc:{digest}"
        return ""

    def _discover_airplay_legacy(self, strict: bool) -> list[dict[str, Any]]:
        names: set[str] = set()
        names_lock = threading.Lock()
        records: list[dict[str, Any]] = []
        zeroconf: Zeroconf | None = None
        browser: ServiceBrowser | None = None

        def _handler(*args: Any, **kwargs: Any) -> None:
            if kwargs:
                service_type = str(kwargs.get("service_type", ""))
                name = str(kwargs.get("name", ""))
                state = kwargs.get("state_change", kwargs.get("state"))
            elif len(args) >= 4:
                _zc, service_type, name, state = args[:4]
                _ = _zc
            else:
                return

            if service_type != AIRPLAY_SERVICE_TYPE:
                return

            if isinstance(state, ServiceStateChange):
                is_added_or_updated = state in {
                    ServiceStateChange.Added,
                    ServiceStateChange.Updated,
                }
            else:
                state_text = str(state)
                is_added_or_updated = state_text in {
                    "ServiceStateChange.Added",
                    "ServiceStateChange.Updated",
                    "Added",
                    "Updated",
                }

            if is_added_or_updated and name:
                with names_lock:
                    names.add(name)

        try:
            zeroconf = Zeroconf(ip_version=IPVersion.V4Only)
            browser = ServiceBrowser(
                zeroconf,
                AIRPLAY_SERVICE_TYPE,
                handlers=[_handler],
            )
            time.sleep(self._discovery_timeout_sec)

            with names_lock:
                discovered_names = list(names)

            for name in discovered_names:
                info = zeroconf.get_service_info(AIRPLAY_SERVICE_TYPE, name, timeout=1000)
                if info is None:
                    continue
                addresses = info.parsed_addresses(IPVersion.V4Only)
                if not addresses:
                    continue
                host = addresses[0]
                if not self._is_ip_allowed_by_subnets(host):
                    continue
                port = int(info.port or 7000)
                properties: dict[str, str] = {}
                for key, value in info.properties.items():
                    raw_key = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
                    raw_value = (
                        value.decode("utf-8", errors="ignore")
                        if isinstance(value, bytes)
                        else str(value)
                    )
                    properties[raw_key] = raw_value

                device_id = properties.get("deviceid", "").strip()
                udn = _airplay_udn(token=device_id, host=host, port=port)
                records.append(
                    {
                        "udn": udn,
                        "friendly_name": _airplay_name_from_service(name),
                        "host": host,
                        "port": port,
                        "device_id": device_id,
                    }
                )
            return records
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise DlnaError(
                    f"AirPlay (legacy) discovery failed: {exc}",
                    code="DISCOVERY_FAILED",
                ) from exc
            return []
        finally:
            if browser is not None:
                browser.cancel()
            if zeroconf is not None:
                zeroconf.close()

    def _airplay_identifier_from_config(self, config: Any, host: str, port: int) -> str:
        service = None
        try:
            service = config.get_service(Protocol.AirPlay) if PYATV_AVAILABLE else None
        except Exception:  # noqa: BLE001
            service = None

        for candidate in [
            getattr(service, "identifier", None),
            getattr(config, "identifier", None),
        ]:
            token = str(candidate or "").strip()
            if token:
                return token

        try:
            all_ids = list(getattr(config, "all_identifiers", []) or [])
        except Exception:  # noqa: BLE001
            all_ids = []
        for candidate in all_ids:
            token = str(candidate or "").strip()
            if token:
                return token

        return f"{host}:{port}"

    def _discover_airplay2(self, strict: bool) -> list[dict[str, Any]]:
        if not PYATV_AVAILABLE:
            return []

        with self._lock:
            loop = self._async_loop
        if loop is None:
            if strict:
                raise DlnaError(
                    "AirPlay2 runtime loop is not available.",
                    code="DISCOVERY_FAILED",
                )
            return []

        async def _scan(target_loop: asyncio.AbstractEventLoop) -> list[Any]:
            return await pyatv.scan(
                target_loop,
                timeout=self._discovery_timeout_sec,
                protocol=Protocol.AirPlay,
            )

        try:
            configs = self._run_async(
                _scan(loop),
                timeout=float(self._discovery_timeout_sec + 4),
            )
        except DlnaError:
            if strict:
                raise
            return []
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise DlnaError(
                    f"AirPlay2 discovery failed: {exc}",
                    code="DISCOVERY_FAILED",
                ) from exc
            return []

        records: list[dict[str, Any]] = []
        now = _utc_now_iso()
        for config in configs:
            host = str(getattr(config, "address", "")).strip()
            if not host or not self._is_ip_allowed_by_subnets(host):
                continue

            service = None
            try:
                service = config.get_service(Protocol.AirPlay)
            except Exception:  # noqa: BLE001
                service = None
            port = int(getattr(service, "port", 7000) or 7000)
            identifier = self._airplay_identifier_from_config(config, host=host, port=port)
            friendly_name = str(getattr(config, "name", "") or "").strip() or "AirPlay Device"
            udn = _airplay_udn(token=identifier, host=host, port=port)

            paired = False
            stored_credentials = self._db.get_airplay_credentials(identifier)
            if stored_credentials:
                try:
                    if config.set_credentials(Protocol.AirPlay, stored_credentials):
                        paired = True
                    else:
                        paired = True
                except Exception:  # noqa: BLE001
                    paired = False
            else:
                credentials = str(getattr(service, "credentials", "") or "").strip()
                if credentials:
                    self._db.set_airplay_credentials(identifier, credentials, now)
                    paired = True

            records.append(
                {
                    "udn": udn,
                    "friendly_name": friendly_name,
                    "host": host,
                    "port": port,
                    "identifier": identifier,
                    "config": config,
                    "paired": paired,
                }
            )
        return records

    def _cleanup_expired_pairing_sessions(self) -> None:
        now = time.time()
        with self._lock:
            expired_ids = [
                pairing_id
                for pairing_id, session in self._airplay_pair_sessions.items()
                if session.expires_at_ts <= now
            ]
        for pairing_id in expired_ids:
            self.cancel_airplay_pairing(pairing_id, silent=True)

    def _close_all_pairing_sessions(self) -> None:
        with self._lock:
            pairing_ids = list(self._airplay_pair_sessions.keys())
        for pairing_id in pairing_ids:
            self.cancel_airplay_pairing(pairing_id, silent=True)

    def discover_now(self, strict: bool = True) -> list[DeviceInfo]:
        self._cleanup_expired_pairing_sessions()

        dlna_error: DlnaError | None = None
        airplay_legacy_error: DlnaError | None = None
        airplay2_error: DlnaError | None = None

        try:
            dlna_raw_devices = self._discover_dlna(strict=strict)
        except DlnaError as exc:
            dlna_error = exc
            dlna_raw_devices = []

        try:
            airplay_legacy_devices = self._discover_airplay_legacy(strict=strict)
        except DlnaError as exc:
            airplay_legacy_error = exc
            airplay_legacy_devices = []

        try:
            airplay2_devices = self._discover_airplay2(strict=strict)
        except DlnaError as exc:
            airplay2_error = exc
            airplay2_devices = []

        if strict and dlna_error is not None and airplay_legacy_error is not None and airplay2_error is not None:
            raise DlnaError(
                f"{dlna_error}; {airplay_legacy_error}; {airplay2_error}",
                code="DISCOVERY_FAILED",
            )

        now = _utc_now_iso()
        seen_udns: set[str] = set()
        seen_persistent_dlna_udns: set[str] = set()
        dlna_rejected: dict[str, int] = {
            "invalid_udn": 0,
            "missing_service": 0,
            "subnet_filtered": 0,
            "invalid_location": 0,
            "exception": 0,
        }
        dlna_accepted = 0

        legacy_by_ip: dict[str, dict[str, Any]] = {}
        for item in airplay_legacy_devices:
            legacy_by_ip[item["host"]] = item

        consumed_legacy_ips: set[str] = set()

        with self._lock:
            for raw_device in dlna_raw_devices:
                try:
                    udn = self._extract_dlna_udn(raw_device)
                except Exception as exc:  # noqa: BLE001
                    self._debug_log("DLNA UDN extraction failed: error=%s", exc)
                    dlna_rejected["exception"] += 1
                    continue
                if not udn:
                    dlna_rejected["invalid_udn"] += 1
                    continue
                av_transport = _find_service(raw_device, "AVTransport")
                rendering_control = _find_service(raw_device, "RenderingControl")
                if av_transport is None or rendering_control is None:
                    dlna_rejected["missing_service"] += 1
                    continue
                location = str(getattr(raw_device, "location", "")).strip()
                host = urlparse(location).hostname
                allowed, reason, resolved_hosts = self._is_ip_allowed_by_subnets_detailed(host)
                if not allowed:
                    if reason in dlna_rejected:
                        dlna_rejected[reason] += 1
                    else:
                        dlna_rejected["subnet_filtered"] += 1
                    continue

                info = DeviceInfo(
                    udn=udn,
                    friendly_name=(
                        str(getattr(raw_device, "friendly_name", "")).strip()
                        or "Unknown DLNA Device"
                    ),
                    location=location,
                    av_transport=str(
                        getattr(av_transport, "service_type", "AVTransport")
                    ),
                    rendering_control=str(
                        getattr(rendering_control, "service_type", "RenderingControl")
                    ),
                    last_seen_at=now,
                    online=True,
                    protocol="dlna",
                    ip=str(resolved_hosts[0] if resolved_hosts else (host or "")),
                    airplay_pairing_required=False,
                    airplay_paired=False,
                )
                self._devices[udn] = info
                self._device_protocols[udn] = "dlna"
                self._dlna_live_devices[udn] = raw_device
                self._airplay_targets.pop(udn, None)
                self._airplay2_configs.pop(udn, None)
                self._airplay2_identifiers.pop(udn, None)
                self._airplay2_legacy_available.pop(udn, None)
                self._db.upsert_known_device(info)
                seen_udns.add(udn)
                seen_persistent_dlna_udns.add(udn)
                dlna_accepted += 1

            for item in airplay2_devices:
                host = item["host"]
                legacy = legacy_by_ip.get(host)
                if legacy is not None:
                    consumed_legacy_ips.add(host)
                location_port = int(legacy["port"]) if legacy is not None else int(item["port"])
                udn = item["udn"]
                info = DeviceInfo(
                    udn=udn,
                    friendly_name=str(item["friendly_name"]),
                    location=f"http://{host}:{location_port}/",
                    av_transport="",
                    rendering_control="",
                    last_seen_at=now,
                    online=True,
                    protocol="airplay2",
                    ip=str(host),
                    airplay_pairing_required=not bool(item["paired"]),
                    airplay_paired=bool(item["paired"]),
                )
                self._devices[udn] = info
                self._device_protocols[udn] = "airplay2"
                self._airplay_targets[udn] = (host, location_port)
                self._airplay2_configs[udn] = item["config"]
                self._airplay2_identifiers[udn] = str(item["identifier"])
                self._airplay2_legacy_available[udn] = legacy is not None
                self._dlna_live_devices.pop(udn, None)
                seen_udns.add(udn)

            for host, legacy in legacy_by_ip.items():
                if host in consumed_legacy_ips:
                    continue
                udn = str(legacy["udn"])
                port = int(legacy["port"])
                info = DeviceInfo(
                    udn=udn,
                    friendly_name=str(legacy["friendly_name"]),
                    location=f"http://{host}:{port}/",
                    av_transport="",
                    rendering_control="",
                    last_seen_at=now,
                    online=True,
                    protocol="airplay_legacy",
                    ip=str(host),
                    airplay_pairing_required=False,
                    airplay_paired=False,
                )
                self._devices[udn] = info
                self._device_protocols[udn] = "airplay_legacy"
                self._airplay_targets[udn] = (host, port)
                self._airplay2_configs.pop(udn, None)
                self._airplay2_identifiers.pop(udn, None)
                self._airplay2_legacy_available.pop(udn, None)
                self._dlna_live_devices.pop(udn, None)
                seen_udns.add(udn)

            self._db.set_all_devices_offline_not_in(seen_persistent_dlna_udns)

            for udn, info in list(self._devices.items()):
                if udn in seen_udns:
                    continue
                self._devices[udn] = replace(info, online=False)
                protocol = self._device_protocols.get(udn, info.protocol)
                if protocol in {"airplay_legacy", "airplay2"}:
                    self._airplay_targets.pop(udn, None)
                    self._airplay_last_volume_db.pop(udn, None)
                    if protocol == "airplay2":
                        self._airplay2_configs.pop(udn, None)
                        self._airplay2_identifiers.pop(udn, None)
                        self._airplay2_legacy_available.pop(udn, None)
                else:
                    self._dlna_live_devices.pop(udn, None)

        self._debug_log(
            "discover summary: dlna_raw=%d dlna_ok=%d dlna_rejected=%s airplay_legacy_raw=%d airplay2_raw=%d",
            len(dlna_raw_devices),
            dlna_accepted,
            dlna_rejected,
            len(airplay_legacy_devices),
            len(airplay2_devices),
        )

        return self.list_devices()

    def _resolve_device(self, udn: str) -> tuple[str, DeviceInfo]:
        with self._lock:
            info = self._devices.get(udn)
            protocol = self._device_protocols.get(udn, info.protocol if info else "dlna")
        if info is None:
            raise DlnaError("Device not found. Please discover devices first.")
        if not info.online:
            raise DlnaError("Device is offline. Please discover devices again.")
        return protocol, info

    def _get_live_dlna_device(self, udn: str) -> Any:
        live_device = self._dlna_live_devices.get(udn)
        if live_device is None:
            raise DlnaError("DLNA device is offline or unreachable.")
        return live_device

    def _airplay_request(
        self,
        udn: str,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        with self._lock:
            endpoint = self._airplay_targets.get(udn)
        if endpoint is None:
            raise DlnaError("AirPlay device is offline or unreachable.")
        host, port = endpoint
        url = f"http://{host}:{port}{path}"
        try:
            response = requests.request(
                method=method,
                url=url,
                params=params,
                data=data,
                headers=headers,
                timeout=self._discovery_timeout_sec,
            )
        except requests.RequestException as exc:
            raise DlnaError(f"AirPlay request failed: {exc}") from exc

        if response.status_code >= 400:
            if response.status_code in {401, 403, 404}:
                raise DlnaError(
                    "AirPlay control was rejected. The device may require pairing "
                    "or does not support legacy AirPlay control endpoints.",
                    code="AIRPLAY_PAIRING_REQUIRED",
                )
            raise DlnaError(
                f"AirPlay request failed at {path} with HTTP {response.status_code}.",
            )
        return response

    def get_device_ip(self, udn: str) -> str:
        _protocol, info = self._resolve_device(udn)
        if info.ip:
            return info.ip
        host = urlparse(info.location).hostname
        if not host:
            raise DlnaError("Unable to parse device IP address.")
        return host

    def _call_dlna_action(self, service: Any, action_name: str, **kwargs: Any) -> Any:
        action = getattr(service, action_name, None)
        if action is None:
            raise DlnaError(f"Device does not support action: {action_name}")
        try:
            return action(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise DlnaError(f"{action_name} failed: {exc}") from exc

    async def _airplay2_connect_async(self, config: Any) -> Any:
        with self._lock:
            loop = self._async_loop
        if loop is None:
            raise DlnaError(
                "AirPlay2 runtime loop is not available.",
                code="AIRPLAY2_RUNTIME_ERROR",
            )
        return await pyatv.connect(config, loop, protocol=Protocol.AirPlay)

    async def _airplay2_close_async(self, atv: Any) -> None:
        pending = atv.close()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _translate_airplay2_exception(self, exc: Exception) -> DlnaError:
        if not PYATV_AVAILABLE or pyatv_exceptions is None:
            return DlnaError(str(exc), code="AIRPLAY2_ERROR")

        auth_errors = (
            pyatv_exceptions.AuthenticationError,
            pyatv_exceptions.NoCredentialsError,
            pyatv_exceptions.InvalidCredentialsError,
            pyatv_exceptions.PairingError,
        )
        unsupported_errors = (
            pyatv_exceptions.NotSupportedError,
            pyatv_exceptions.UnsupportedProtocolError,
            pyatv_exceptions.NoServiceError,
        )
        connect_errors = (
            pyatv_exceptions.ConnectionFailedError,
            pyatv_exceptions.ConnectionLostError,
            pyatv_exceptions.OperationTimeoutError,
        )

        if isinstance(exc, auth_errors):
            return DlnaError(
                "AirPlay2 device requires pairing before casting.",
                code="AIRPLAY_PAIRING_REQUIRED",
            )
        if isinstance(exc, unsupported_errors):
            return DlnaError(
                "AirPlay2 protocol is not supported for this operation.",
                code="AIRPLAY2_UNSUPPORTED",
            )
        if isinstance(exc, connect_errors):
            return DlnaError(
                f"AirPlay2 connection failed: {exc}",
                code="AIRPLAY2_CONNECT_FAILED",
            )
        return DlnaError(f"AirPlay2 request failed: {exc}", code="AIRPLAY2_ERROR")

    def _airplay2_should_fallback_legacy(self, udn: str, error: DlnaError) -> bool:
        with self._lock:
            has_legacy = bool(self._airplay2_legacy_available.get(udn, False))
        if not has_legacy:
            return False
        return error.code in {
            "AIRPLAY2_UNSUPPORTED",
            "AIRPLAY2_CONNECT_FAILED",
            "AIRPLAY2_ERROR",
        }

    def _update_airplay2_pairing_state(
        self,
        udn: str,
        *,
        paired: bool,
        pairing_required: bool,
    ) -> None:
        with self._lock:
            current = self._devices.get(udn)
            if current is None:
                return
            self._devices[udn] = replace(
                current,
                airplay_paired=paired,
                airplay_pairing_required=pairing_required,
            )

    def _get_airplay2_config(self, udn: str) -> Any:
        with self._lock:
            config = self._airplay2_configs.get(udn)
        if config is None:
            raise DlnaError(
                "AirPlay2 device is offline or unavailable, rediscover first.",
                code="AIRPLAY2_CONNECT_FAILED",
            )
        return config

    def cast_url(self, udn: str, url: str, title: str, mime: str) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            config = self._get_airplay2_config(udn)

            async def _cast() -> None:
                atv = await self._airplay2_connect_async(config)
                try:
                    await atv.stream.play_url(url)
                finally:
                    await self._airplay2_close_async(atv)

            try:
                self._run_async(_cast(), timeout=float(self._discovery_timeout_sec + 10))
                self._update_airplay2_pairing_state(udn, paired=True, pairing_required=False)
                return
            except DlnaError:
                raise
            except Exception as exc:  # noqa: BLE001
                translated = self._translate_airplay2_exception(exc)
                if translated.code == "AIRPLAY_PAIRING_REQUIRED":
                    self._update_airplay2_pairing_state(udn, paired=False, pairing_required=True)
                    raise translated
                if self._airplay2_should_fallback_legacy(udn, translated):
                    payload = f"Content-Location: {url}\r\nStart-Position: 0.0\r\n\r\n"
                    self._airplay_request(
                        udn,
                        "POST",
                        "/play",
                        data=payload.encode("utf-8"),
                        headers={"Content-Type": "text/parameters"},
                    )
                    return
                raise translated

        if protocol == "airplay_legacy":
            payload = f"Content-Location: {url}\r\nStart-Position: 0.0\r\n\r\n"
            self._airplay_request(
                udn,
                "POST",
                "/play",
                data=payload.encode("utf-8"),
                headers={"Content-Type": "text/parameters"},
            )
            return

        live_device = self._get_live_dlna_device(udn)
        av_transport = _find_service(live_device, "AVTransport")
        if av_transport is None:
            raise DlnaError("DLNA AVTransport service is not available.")

        metadata = _build_didl_metadata(url=url, title=title, mime=mime)
        try:
            self._call_dlna_action(
                av_transport,
                "SetAVTransportURI",
                InstanceID=0,
                CurrentURI=url,
                CurrentURIMetaData=metadata,
            )
        except DlnaError:
            self._call_dlna_action(
                av_transport,
                "SetAVTransportURI",
                InstanceID=0,
                CurrentURI=url,
                CurrentURIMetaData="",
            )
        self._call_dlna_action(av_transport, "Play", InstanceID=0, Speed="1")

    def _control_airplay2(self, udn: str, action: str, *, position_sec: int = 0) -> None:
        config = self._get_airplay2_config(udn)

        async def _control() -> None:
            atv = await self._airplay2_connect_async(config)
            try:
                remote = atv.remote_control
                if action == "play":
                    await remote.play()
                elif action == "pause":
                    await remote.pause()
                elif action == "stop":
                    await remote.stop()
                elif action == "seek":
                    await remote.set_position(max(position_sec, 0))
                else:
                    raise DlnaError(f"Unsupported action: {action}", code="CONTROL_UNSUPPORTED")
            finally:
                await self._airplay2_close_async(atv)

        try:
            self._run_async(_control(), timeout=float(self._discovery_timeout_sec + 10))
            self._update_airplay2_pairing_state(udn, paired=True, pairing_required=False)
        except DlnaError:
            raise
        except Exception as exc:  # noqa: BLE001
            translated = self._translate_airplay2_exception(exc)
            if translated.code == "AIRPLAY_PAIRING_REQUIRED":
                self._update_airplay2_pairing_state(udn, paired=False, pairing_required=True)
                raise translated
            if self._airplay2_should_fallback_legacy(udn, translated):
                if action == "play":
                    self._airplay_request(udn, "POST", "/rate", params={"value": "1.0"})
                    return
                if action == "pause":
                    self._airplay_request(udn, "POST", "/rate", params={"value": "0.0"})
                    return
                if action == "stop":
                    self._airplay_request(udn, "POST", "/stop")
                    return
                if action == "seek":
                    self._airplay_request(
                        udn,
                        "POST",
                        "/scrub",
                        params={"position": f"{max(position_sec, 0):.3f}"},
                    )
                    return
            if translated.code == "AIRPLAY2_UNSUPPORTED":
                raise DlnaError(
                    "This AirPlay2 device does not support the requested playback control.",
                    code="CONTROL_UNSUPPORTED",
                ) from exc
            raise translated

    def play(self, udn: str) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            self._control_airplay2(udn, "play")
            return
        if protocol == "airplay_legacy":
            self._airplay_request(udn, "POST", "/rate", params={"value": "1.0"})
            return

        live_device = self._get_live_dlna_device(udn)
        av_transport = _find_service(live_device, "AVTransport")
        if av_transport is None:
            raise DlnaError("DLNA AVTransport service is not available.")
        self._call_dlna_action(av_transport, "Play", InstanceID=0, Speed="1")

    def pause(self, udn: str) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            self._control_airplay2(udn, "pause")
            return
        if protocol == "airplay_legacy":
            self._airplay_request(udn, "POST", "/rate", params={"value": "0.0"})
            return

        live_device = self._get_live_dlna_device(udn)
        av_transport = _find_service(live_device, "AVTransport")
        if av_transport is None:
            raise DlnaError("DLNA AVTransport service is not available.")
        self._call_dlna_action(av_transport, "Pause", InstanceID=0)

    def stop(self, udn: str) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            self._control_airplay2(udn, "stop")
            return
        if protocol == "airplay_legacy":
            self._airplay_request(udn, "POST", "/stop")
            return

        live_device = self._get_live_dlna_device(udn)
        av_transport = _find_service(live_device, "AVTransport")
        if av_transport is None:
            raise DlnaError("DLNA AVTransport service is not available.")
        self._call_dlna_action(av_transport, "Stop", InstanceID=0)

    def seek(self, udn: str, position_sec: int) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            self._control_airplay2(udn, "seek", position_sec=position_sec)
            return
        if protocol == "airplay_legacy":
            self._airplay_request(
                udn,
                "POST",
                "/scrub",
                params={"position": f"{max(position_sec, 0):.3f}"},
            )
            return

        live_device = self._get_live_dlna_device(udn)
        av_transport = _find_service(live_device, "AVTransport")
        if av_transport is None:
            raise DlnaError("DLNA AVTransport service is not available.")
        self._call_dlna_action(
            av_transport,
            "Seek",
            InstanceID=0,
            Unit="REL_TIME",
            Target=_format_rel_time(position_sec),
        )

    def set_volume(self, udn: str, volume: int) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            raise DlnaError(
                "AirPlay2 volume control is not supported in this app.",
                code="CONTROL_UNSUPPORTED",
            )
        if protocol == "airplay_legacy":
            volume_db = _volume_percent_to_airplay_db(volume)
            self._airplay_request(
                udn,
                "POST",
                "/volume",
                params={"value": f"{volume_db:.4f}"},
            )
            with self._lock:
                self._airplay_last_volume_db[udn] = volume_db
            return

        live_device = self._get_live_dlna_device(udn)
        rendering_control = _find_service(live_device, "RenderingControl")
        if rendering_control is None:
            raise DlnaError("DLNA RenderingControl service is not available.")
        self._call_dlna_action(
            rendering_control,
            "SetVolume",
            InstanceID=0,
            Channel="Master",
            DesiredVolume=int(volume),
        )

    def set_mute(self, udn: str, mute: bool) -> None:
        protocol, _info = self._resolve_device(udn)
        if protocol == "airplay2":
            raise DlnaError(
                "AirPlay2 mute control is not supported in this app.",
                code="CONTROL_UNSUPPORTED",
            )
        if protocol == "airplay_legacy":
            with self._lock:
                previous = self._airplay_last_volume_db.get(udn, -12.0)
            target = -30.0 if mute else previous
            self._airplay_request(
                udn,
                "POST",
                "/volume",
                params={"value": f"{target:.4f}"},
            )
            if not mute:
                with self._lock:
                    self._airplay_last_volume_db[udn] = target
            return

        live_device = self._get_live_dlna_device(udn)
        rendering_control = _find_service(live_device, "RenderingControl")
        if rendering_control is None:
            raise DlnaError("DLNA RenderingControl service is not available.")
        self._call_dlna_action(
            rendering_control,
            "SetMute",
            InstanceID=0,
            Channel="Master",
            DesiredMute=int(mute),
        )

    def start_airplay_pairing(self, udn: str) -> dict[str, Any]:
        protocol, _info = self._resolve_device(udn)
        if protocol != "airplay2":
            raise DlnaError(
                "Pairing is only available for AirPlay2 devices.",
                code="VALIDATION_ERROR",
            )
        if not PYATV_AVAILABLE:
            raise DlnaError(
                "pyatv is not available, cannot start AirPlay2 pairing.",
                code="AIRPLAY_PAIRING_FAILED",
            )

        self._cleanup_expired_pairing_sessions()
        config = self._get_airplay2_config(udn)
        with self._lock:
            identifier = str(self._airplay2_identifiers.get(udn, "") or "")
            existing_ids = [
                pair_id
                for pair_id, session in self._airplay_pair_sessions.items()
                if session.udn == udn
            ]
        for pair_id in existing_ids:
            self.cancel_airplay_pairing(pair_id, silent=True)

        async def _start() -> Any:
            with self._lock:
                loop = self._async_loop
            if loop is None:
                raise DlnaError(
                    "AirPlay2 runtime loop is not available.",
                    code="AIRPLAY2_RUNTIME_ERROR",
                )
            handler = await pyatv.pair(config, Protocol.AirPlay, loop)
            await handler.begin()
            return handler

        try:
            handler = self._run_async(_start(), timeout=float(self._discovery_timeout_sec + 10))
        except DlnaError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._translate_airplay2_exception(exc) from exc

        pairing_id = uuid.uuid4().hex
        expires_at_ts = time.time() + AIRPLAY_PAIR_TTL_SEC
        session = _AirPlayPairSession(
            pairing_id=pairing_id,
            udn=udn,
            identifier=identifier,
            config=config,
            handler=handler,
            expires_at_ts=expires_at_ts,
        )
        with self._lock:
            self._airplay_pair_sessions[pairing_id] = session

        return {
            "pairing_id": pairing_id,
            "device_provides_pin": bool(getattr(handler, "device_provides_pin", False)),
            "expires_at": _from_timestamp_iso(expires_at_ts),
        }

    def finish_airplay_pairing(self, pairing_id: str, pin: str) -> dict[str, Any]:
        self._cleanup_expired_pairing_sessions()
        with self._lock:
            session = self._airplay_pair_sessions.get(pairing_id)
        if session is None:
            raise DlnaError(
                "Pairing session not found or expired.",
                code="AIRPLAY_PAIRING_FAILED",
            )

        raw_pin = str(pin or "").strip()
        if not raw_pin:
            raise DlnaError("PIN is required.", code="VALIDATION_ERROR")

        async def _finish() -> bool:
            if raw_pin.isdigit():
                session.handler.pin(int(raw_pin))
            else:
                session.handler.pin(raw_pin)
            await session.handler.finish()
            return bool(session.handler.has_paired)

        try:
            paired = bool(
                self._run_async(_finish(), timeout=float(self._discovery_timeout_sec + 15))
            )
        except DlnaError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._translate_airplay2_exception(exc) from exc
        finally:
            self.cancel_airplay_pairing(pairing_id, silent=True)

        if not paired:
            raise DlnaError(
                "AirPlay2 pairing did not complete.",
                code="AIRPLAY_PAIRING_FAILED",
            )

        config = session.config
        service = None
        try:
            service = config.get_service(Protocol.AirPlay)
        except Exception:  # noqa: BLE001
            service = None
        credentials = str(getattr(service, "credentials", "") or "").strip()
        if not credentials:
            raise DlnaError(
                "Pairing succeeded but credentials were not provided by device.",
                code="AIRPLAY_PAIRING_FAILED",
            )

        identifier = session.identifier or self._airplay_identifier_from_config(
            config,
            host=self.get_device_ip(session.udn),
            port=int(getattr(service, "port", 7000) or 7000),
        )
        self._db.set_airplay_credentials(identifier, credentials, _utc_now_iso())
        try:
            config.set_credentials(Protocol.AirPlay, credentials)
        except Exception:  # noqa: BLE001
            pass

        with self._lock:
            self._airplay2_identifiers[session.udn] = identifier
            self._airplay2_configs[session.udn] = config

        self._update_airplay2_pairing_state(
            session.udn,
            paired=True,
            pairing_required=False,
        )
        return {
            "device_udn": session.udn,
            "paired": True,
        }

    def cancel_airplay_pairing(self, pairing_id: str, silent: bool = False) -> dict[str, Any]:
        with self._lock:
            session = self._airplay_pair_sessions.pop(pairing_id, None)
        if session is None:
            if silent:
                return {"cancelled": False}
            raise DlnaError("Pairing session not found.", code="AIRPLAY_PAIRING_FAILED")

        async def _close() -> None:
            await session.handler.close()

        try:
            self._run_async(_close(), timeout=float(self._discovery_timeout_sec + 4))
        except Exception:  # noqa: BLE001
            if not silent:
                raise DlnaError(
                    "Failed to close pairing session cleanly.",
                    code="AIRPLAY_PAIRING_FAILED",
                )
        return {"cancelled": True}
