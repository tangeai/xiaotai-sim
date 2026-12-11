"""Persist room identities so replayed VoIP notifications cannot reopen a room."""

from contextlib import closing
import sqlite3


class VoipRoomHistory:
    def __init__(self, path, server: str, device_id: str):
        self._path = path
        self._scope = (server.rstrip("/"), device_id)

    def remember(self, room: tuple[str, str]) -> bool:
        """Return True only on the first observation of this application/room."""
        with closing(sqlite3.connect(self._path, timeout=1.0)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS voip_rooms (
                    server TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    PRIMARY KEY (server, device_id, app_id, room_id)
                ) WITHOUT ROWID
            """)
            row = db.execute(
                "INSERT OR IGNORE INTO voip_rooms VALUES (?, ?, ?, ?)",
                (*self._scope, *room),
            )
            return row.rowcount == 1
