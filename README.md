# VideoDrop

VideoDrop is a `Python 3.12 + Flask` LAN casting tool.  
It supports both `DLNA/UPnP` and `AirPlay` device discovery, local-file casting, URL casting (`mp4`/`m3u8`), and playback controls.

## Features

- Discover TV devices on local network:
  - DLNA/UPnP
  - AirPlay legacy (`_airplay._tcp.local.`)
  - AirPlay2 discovery (`pyatv`)
- Optional scan subnet filter by CIDR (for multi-NIC environments)
- Cast local files (upload then device pulls from `/media/<media_id>`)
- Cast remote URL (`http/https`, including `mp4` and `m3u8`)
- AirPlay2 pairing flow (PIN)
- Playback controls:
  - Play / Pause / Stop / Seek
  - Volume / Mute
- PIN-protected web UI
- Persist known devices and recent sources (SQLite)
- Auto cleanup for expired uploads

## AirPlay Notes

- AirPlay support uses **AirPlay2 first + legacy fallback**:
  - AirPlay2 (`pyatv`) for URL casting and playback controls.
  - Legacy HTTP endpoints (`/play`, `/stop`, `/rate`, `/scrub`, `/volume`) as fallback when available.
- Some AirPlay2 devices require pairing before casting.  
  If required, API returns `AIRPLAY_PAIRING_REQUIRED`, then complete:
  1. `POST /api/airplay/pair/start`
  2. `POST /api/airplay/pair/finish`
- Pairing credentials are stored in local SQLite (`airplay_credentials` table).
- AirPlay2 volume/mute control is intentionally unsupported in this app and returns `CONTROL_UNSUPPORTED`.

## Requirements

- Python `3.12+`
- PC and TV in same LAN
- For DLNA: device should expose `AVTransport` and `RenderingControl`

## Quick Start (Windows PowerShell)

1. Create virtual environment (folder name is fixed to `.env`):

```powershell
python -m venv .env
```

2. Activate:

```powershell
.\.env\Scripts\Activate.ps1
```

3. Install dependencies:

```powershell
pip install -r requirements.txt
```

4. Configure env vars (example):

```powershell
$env:VIDEODROP_PIN = "123456"
$env:VIDEODROP_SECRET_KEY = "change-this-secret"
$env:VIDEODROP_HOST = "0.0.0.0"
$env:VIDEODROP_PORT = "5000"
```

5. Run:

```powershell
python run.py
```

Open: `http://127.0.0.1:5000`

## Key Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `VIDEODROP_PIN` | `123456` | Login PIN |
| `VIDEODROP_SECRET_KEY` | `videodrop-dev-secret` | Flask session secret |
| `VIDEODROP_HOST` | `0.0.0.0` | Bind host |
| `VIDEODROP_PORT` | `5000` | Bind port |
| `VIDEODROP_DISCOVERY_INTERVAL_SEC` | `30` | Discovery loop interval |
| `VIDEODROP_DISCOVERY_TIMEOUT_SEC` | `4` | Discovery timeout |
| `VIDEODROP_DISCOVERY_DEBUG` | `false` | Enable verbose discovery diagnostics in server logs |
| `VIDEODROP_SCAN_SUBNETS` | empty | CIDR list for scan filter |
| `VIDEODROP_SOURCE_SUBNETS` | empty | Preferred source CIDRs for media URL host selection |
| `VIDEODROP_PREFER_IPV4_PRIVATE` | `true` | Prefer private IPv4 when selecting media URL host |
| `VIDEODROP_UPLOAD_TTL_HOURS` | `24` | Upload retention |
| `VIDEODROP_UPLOAD_CLEANUP_INTERVAL_SEC` | `3600` | Cleanup interval |
| `VIDEODROP_MAX_CONTENT_LENGTH` | `2147483648` | Upload size limit (bytes) |
| `VIDEODROP_PUBLIC_HOST` | empty | Force media host/IP for device pull |
| `VIDEODROP_PUBLIC_SCHEME` | `http` | Media URL scheme |

Example:

```powershell
$env:VIDEODROP_SCAN_SUBNETS = "192.168.1.0/24,10.0.0.0/24"
```

## Main API Endpoints

- `GET /api/devices`
- `POST /api/discover`
- `GET /api/settings/scan-subnets`
- `POST /api/settings/scan-subnets`
- `POST /api/cast/upload`
- `POST /api/cast/url`
- `POST /api/control/play`
- `POST /api/control/pause`
- `POST /api/control/stop`
- `POST /api/control/seek`
- `POST /api/control/volume`
- `POST /api/control/mute`
- `POST /api/airplay/pair/start`
- `POST /api/airplay/pair/finish`
- `POST /api/airplay/pair/cancel`
- `GET /api/recent-sources`
- `GET /media/<media_id>`

Unified response format:

```json
{"ok": true, "data": {...}}
{"ok": false, "error": {"code": "XXX", "message": "Readable message"}}
```

Common new error codes:

- `AIRPLAY_PAIRING_REQUIRED`
- `AIRPLAY_PAIRING_FAILED`
- `NETWORK_ADDRESS_UNRESOLVED`
- `CONTROL_UNSUPPORTED`

## Multi-NIC Notes

- `VIDEODROP_HOST=0.0.0.0` means bind on all interfaces (listen side).
- DLNA discovery uses `upnpclient.discover` first, then falls back to directed SSDP on local NIC IPv4 addresses when the primary scan yields no usable DLNA devices.
- Media pull URL host is selected separately for device reachability:
  1. Same subnet as target device first.
  2. Then `VIDEODROP_SOURCE_SUBNETS` (or scan subnets if source subnets are empty).
  3. Then route-probed local address.
  4. Then private IPv4 preference.
- If host selection is still wrong for your network, set `VIDEODROP_PUBLIC_HOST` explicitly.
- To troubleshoot missing DLNA devices, set:

```powershell
$env:VIDEODROP_DISCOVERY_DEBUG = "1"
```

## Test

```powershell
pytest
```

## Manual Smoke Script

```powershell
.\scripts\manual_smoke.ps1 -BaseUrl "http://127.0.0.1:5000" -Pin "123456"
```
