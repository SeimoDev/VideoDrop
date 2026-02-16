from __future__ import annotations

import sqlite3
from pathlib import Path

from .models import DeviceInfo, SourceRecord, UploadMedia


class Database:
    def __init__(self, path: Path) -> None:
        self.path = str(path)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def init_schema(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS known_devices (
            udn TEXT PRIMARY KEY,
            friendly_name TEXT NOT NULL,
            location TEXT NOT NULL,
            av_transport TEXT NOT NULL,
            rendering_control TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            online INTEGER NOT NULL DEFAULT 0,
            protocol TEXT NOT NULL DEFAULT 'dlna',
            ip TEXT NOT NULL DEFAULT '',
            airplay_pairing_required INTEGER NOT NULL DEFAULT 0,
            airplay_paired INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS recent_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK (kind IN ('upload', 'url')),
            value TEXT NOT NULL,
            title TEXT NOT NULL,
            last_used_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS uploads (
            media_id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            mime TEXT NOT NULL,
            path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS airplay_credentials (
            identifier TEXT PRIMARY KEY,
            credentials TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
        with self._connect() as conn:
            conn.executescript(schema)
            self._migrate_schema(conn)

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
        return {str(row["name"]) for row in rows}

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        columns = self._table_columns(conn, "known_devices")
        if "protocol" not in columns:
            conn.execute(
                "ALTER TABLE known_devices ADD COLUMN protocol TEXT NOT NULL DEFAULT 'dlna';"
            )
        if "ip" not in columns:
            conn.execute(
                "ALTER TABLE known_devices ADD COLUMN ip TEXT NOT NULL DEFAULT '';"
            )
        if "airplay_pairing_required" not in columns:
            conn.execute(
                "ALTER TABLE known_devices ADD COLUMN airplay_pairing_required INTEGER NOT NULL DEFAULT 0;"
            )
        if "airplay_paired" not in columns:
            conn.execute(
                "ALTER TABLE known_devices ADD COLUMN airplay_paired INTEGER NOT NULL DEFAULT 0;"
            )

    def get_setting(self, key: str) -> str | None:
        query = "SELECT value FROM app_settings WHERE key = ?;"
        with self._connect() as conn:
            row = conn.execute(query, (key,)).fetchone()
        if row is None:
            return None
        return str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        query = """
        INSERT INTO app_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value;
        """
        with self._connect() as conn:
            conn.execute(query, (key, value))

    def upsert_known_device(self, info: DeviceInfo) -> None:
        query = """
        INSERT INTO known_devices (
            udn, friendly_name, location, av_transport, rendering_control,
            last_seen_at, online, protocol, ip, airplay_pairing_required, airplay_paired
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(udn) DO UPDATE SET
            friendly_name = excluded.friendly_name,
            location = excluded.location,
            av_transport = excluded.av_transport,
            rendering_control = excluded.rendering_control,
            last_seen_at = excluded.last_seen_at,
            online = excluded.online,
            protocol = excluded.protocol,
            ip = excluded.ip,
            airplay_pairing_required = excluded.airplay_pairing_required,
            airplay_paired = excluded.airplay_paired;
        """
        with self._connect() as conn:
            conn.execute(
                query,
                (
                    info.udn,
                    info.friendly_name,
                    info.location,
                    info.av_transport,
                    info.rendering_control,
                    info.last_seen_at,
                    int(info.online),
                    info.protocol,
                    info.ip,
                    int(info.airplay_pairing_required),
                    int(info.airplay_paired),
                ),
            )

    def set_all_devices_offline_not_in(self, udns: set[str]) -> None:
        with self._connect() as conn:
            if not udns:
                conn.execute("UPDATE known_devices SET online = 0")
                return
            placeholders = ",".join("?" for _ in udns)
            query = f"UPDATE known_devices SET online = 0 WHERE udn NOT IN ({placeholders})"
            conn.execute(query, tuple(udns))

    def list_known_devices(self) -> list[DeviceInfo]:
        query = """
        SELECT udn, friendly_name, location, av_transport, rendering_control, last_seen_at, online,
               protocol, ip, airplay_pairing_required, airplay_paired
        FROM known_devices;
        """
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return [
            DeviceInfo(
                udn=row["udn"],
                friendly_name=row["friendly_name"],
                location=row["location"],
                av_transport=row["av_transport"],
                rendering_control=row["rendering_control"],
                last_seen_at=row["last_seen_at"],
                online=bool(row["online"]),
                protocol=row["protocol"] or "dlna",
                ip=row["ip"] or "",
                airplay_pairing_required=bool(row["airplay_pairing_required"]),
                airplay_paired=bool(row["airplay_paired"]),
            )
            for row in rows
        ]

    def get_airplay_credentials(self, identifier: str) -> str | None:
        query = """
        SELECT credentials
        FROM airplay_credentials
        WHERE identifier = ?;
        """
        with self._connect() as conn:
            row = conn.execute(query, (identifier,)).fetchone()
        if row is None:
            return None
        return str(row["credentials"])

    def set_airplay_credentials(
        self,
        identifier: str,
        credentials: str,
        updated_at: str,
    ) -> None:
        query = """
        INSERT INTO airplay_credentials (identifier, credentials, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(identifier) DO UPDATE SET
            credentials = excluded.credentials,
            updated_at = excluded.updated_at;
        """
        with self._connect() as conn:
            conn.execute(query, (identifier, credentials, updated_at))

    def add_recent_source(self, source: SourceRecord) -> None:
        query = """
        INSERT INTO recent_sources (kind, value, title, last_used_at)
        VALUES (?, ?, ?, ?);
        """
        with self._connect() as conn:
            conn.execute(
                query,
                (source.kind, source.value, source.title, source.last_used_at),
            )
            # Keep history bounded.
            conn.execute(
                """
                DELETE FROM recent_sources
                WHERE id NOT IN (
                    SELECT id FROM recent_sources
                    ORDER BY last_used_at DESC
                    LIMIT 100
                );
                """
            )

    def list_recent_sources(self, limit: int = 20) -> list[SourceRecord]:
        query = """
        SELECT id, kind, value, title, last_used_at
        FROM recent_sources
        ORDER BY last_used_at DESC
        LIMIT ?;
        """
        with self._connect() as conn:
            rows = conn.execute(query, (limit,)).fetchall()
        return [
            SourceRecord(
                row_id=row["id"],
                kind=row["kind"],
                value=row["value"],
                title=row["title"],
                last_used_at=row["last_used_at"],
            )
            for row in rows
        ]

    def save_upload(self, upload: UploadMedia) -> None:
        query = """
        INSERT OR REPLACE INTO uploads (
            media_id, filename, mime, path, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?);
        """
        with self._connect() as conn:
            conn.execute(
                query,
                (
                    upload.media_id,
                    upload.filename,
                    upload.mime,
                    upload.path,
                    upload.created_at,
                    upload.expires_at,
                ),
            )

    def get_upload(self, media_id: str) -> UploadMedia | None:
        query = """
        SELECT media_id, filename, mime, path, created_at, expires_at
        FROM uploads
        WHERE media_id = ?;
        """
        with self._connect() as conn:
            row = conn.execute(query, (media_id,)).fetchone()
        if row is None:
            return None
        return UploadMedia(
            media_id=row["media_id"],
            filename=row["filename"],
            mime=row["mime"],
            path=row["path"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )

    def list_expired_uploads(self, now_iso: str) -> list[UploadMedia]:
        query = """
        SELECT media_id, filename, mime, path, created_at, expires_at
        FROM uploads
        WHERE expires_at <= ?;
        """
        with self._connect() as conn:
            rows = conn.execute(query, (now_iso,)).fetchall()
        return [
            UploadMedia(
                media_id=row["media_id"],
                filename=row["filename"],
                mime=row["mime"],
                path=row["path"],
                created_at=row["created_at"],
                expires_at=row["expires_at"],
            )
            for row in rows
        ]

    def delete_upload(self, media_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM uploads WHERE media_id = ?", (media_id,))
