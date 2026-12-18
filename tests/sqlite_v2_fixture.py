"""Builds the pre-v3 (schema 5) databases that the upgrade tests start from."""

from __future__ import annotations

import hashlib
import json

from storage.sqlite_storage import SQLiteStorage


class SQLiteV2Storage(SQLiteStorage):
    """The v2 writer: JSON documents are stored next to their projections."""

    def load_json(self, path, default):
        raise NotImplementedError

    def health(self):
        raise NotImplementedError

    def save_json_batch(self, updates):
        with self.transaction() as connection:
            for path, value in updates.items():
                key = self._relative_key(path)
                payload = json.dumps(
                    value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                connection.execute(
                    "INSERT OR REPLACE INTO documents"
                    "(key, payload, payload_sha256, updated_at) VALUES (?, ?, ?, 1)",
                    (key, payload, hashlib.sha256(payload.encode("utf-8")).hexdigest()),
                )
                self._refresh_projection(connection, key, value)

    def set_write_authority(self, value):
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO projection_meta(key, value) "
                "VALUES ('write_authority', ?)",
                (value,),
            )
