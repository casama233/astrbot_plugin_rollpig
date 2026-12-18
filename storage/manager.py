from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .base import StorageBackend
from .json_storage import JSONStorage
from .sqlite_storage import SQLiteStorage


class StorageMigrationError(RuntimeError):
    """A dashboard-safe storage migration failure."""


class StorageManager:
    """Shared backup, verification and rollback steps.

    ``PrimaryStorageManager`` adds backend selection, migration and export.
    """

    IDENTITY_BRIDGE_MARKER = ".rollpig-enhanced-origin.json"
    IDENTITY_BRIDGE_VERSION = "3.1.4"

    MANAGED_PATHS = {
        "rollpig_today.json",
        "pig_history.json",
        "roast_state.json",
        "ai_roast_copies.json",
        "pig_catalog.json",
        "local_overrides.json",
        "deleted_pigs.json",
    }

    def __init__(
        self,
        data_root: Path,
        *,
        mode: str = "auto",
        lock: threading.RLock | None = None,
        busy_timeout_ms: int = 5000,
    ):
        self.data_root = Path(data_root).resolve()
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.mode = str(mode or "auto").strip().lower()
        if self.mode not in {"auto", "json", "sqlite"}:
            self.mode = "auto"
        self._lock = lock or threading.RLock()
        self.busy_timeout_ms = min(30000, max(1000, int(busy_timeout_ms)))
        self.json_storage = JSONStorage(lock=self._lock)
        self.database_path = self.data_root / "rollpig.db"
        self.state_path = self.data_root / "storage_state.json"
        self.backup_root = self.data_root / "storage_backups"
        self.export_root = self.data_root / "storage_exports"
        self.backup_root.mkdir(parents=True, exist_ok=True)
        self.export_root.mkdir(parents=True, exist_ok=True)
        self._write_identity_bridge_marker()
        self._last_error = ""
        self._last_action: dict[str, Any] | None = None
        self.backend: StorageBackend = self.json_storage
        self._select_initial_backend()

    def _write_identity_bridge_marker(self) -> None:
        """Mark data created by the independently maintained enhanced fork.

        The marker is deliberately written only to the historical data namespace.
        It lets the future rollpig_plus package distinguish this fork's data from
        MegSopern's original plugin before attempting any automatic migration.
        """
        if self.data_root.name != "astrbot_plugin_rollpig":
            return
        marker = self.data_root / self.IDENTITY_BRIDGE_MARKER
        payload = {
            "schema_version": 1,
            "source_repository": "casama233/astrbot_plugin_rollpig",
            "source_plugin_name": "astrbot_plugin_rollpig",
            "bridge_version": self.IDENTITY_BRIDGE_VERSION,
            "migration_target": "casama233/astrbot_plugin_rollpig_plus",
            "written_at": int(time.time()),
        }
        temporary = self.data_root / (
            f".{self.IDENTITY_BRIDGE_MARKER}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, marker)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _canonical(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def _digest(cls, value: Any) -> str:
        return hashlib.sha256(cls._canonical(value).encode("utf-8")).hexdigest()

    def _create_backup(self, documents: dict[str, Any]) -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = self.backup_root / f"{stamp}-json"
        suffix = 0
        while backup.exists():
            suffix += 1
            backup = self.backup_root / f"{stamp}-json-{suffix}"
        backup.mkdir(parents=True)
        manifest: dict[str, Any] = {
            "created_at": int(time.time()),
            "files": {},
        }
        for relative, value in documents.items():
            source = self.data_root / relative
            target = backup / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            manifest["files"][relative] = {
                "sha256": self._digest(value),
                "size": target.stat().st_size,
            }
        (backup / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return backup

    @staticmethod
    def _remove_sqlite_sidecars(path: Path) -> None:
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)

    def verify(self) -> dict[str, Any]:
        with self._lock:
            if not self.database_path.exists():
                return {
                    "ok": False,
                    "backend": self.backend.backend_name,
                    "database_exists": False,
                    "message": '系統尚未初始化建立 SQLite 數據庫',
                }
            try:
                verification = self._new_sqlite().verify()
                self._last_error = ""
                return {
                    "backend": self.backend.backend_name,
                    "database_exists": True,
                    **verification,
                }
            except Exception as exc:
                self._last_error = str(exc)
                return {
                    "ok": False,
                    "backend": self.backend.backend_name,
                    "database_exists": True,
                    "message": str(exc),
                }

    def rollback_to_json(self) -> dict[str, Any]:
        with self._lock:
            if not self.database_path.exists():
                self.backend = self.json_storage
                return {"status": "already-json", "backend": "json"}
            source = self._new_sqlite()
            verification = source.verify()
            if not verification.get("ok"):
                raise StorageMigrationError('SQLite 數據庫未通過完整性檢查，為保護存檔，系統拒絕回滾覆蓋現有 JSON')
            documents = source.export_documents()
            if not documents:
                raise StorageMigrationError('SQLite 數據庫內目前沒有可供回滾的文檔記錄')
            updates = {
                self.data_root / relative: value
                for relative, value in documents.items()
            }
            self.json_storage.save_json_batch(updates)
            reloaded = self._read_existing_json()
            mismatched = sorted(
                key
                for key, value in documents.items()
                if self._digest(reloaded.get(key)) != self._digest(value)
            )
            if mismatched:
                raise StorageMigrationError(
                    'JSON 回滾後的數據核對不一致：' + ", ".join(mismatched[:8])
                )
            stamp = time.strftime("%Y%m%d-%H%M%S")
            disabled = self.data_root / f"rollpig.db.disabled-{stamp}"
            state = {
                "active_backend": "json",
                "rolled_back_at": int(time.time()),
                "disabled_database": disabled.name,
                "documents": len(documents),
            }
            os.replace(self.database_path, disabled)
            try:
                self._remove_sqlite_sidecars(self.database_path)
                self.json_storage.save_json(self.state_path, state)
            except Exception:
                # The marker still names SQLite, so put its database back.
                os.replace(disabled, self.database_path)
                raise
            self.backend = self.json_storage
            result = {
                "status": "rolled-back",
                "backend": "json",
                "disabled_database": disabled.name,
                "documents": len(documents),
            }
            self._last_error = ""
            self._last_action = result
            return result

    def rebuild_projections(self) -> dict[str, Any]:
        with self._lock:
            if not self.database_path.exists():
                raise StorageMigrationError('系統尚未初始化建立 SQLite 數據庫')
            target = self._new_sqlite()
            target.rebuild_projections(reason="manual")
            verification = target.verify()
            if not verification.get("ok"):
                raise StorageMigrationError('重新構建投影後，數據仍未通過一致性校驗')
            if isinstance(self.backend, SQLiteStorage):
                self.backend = target
            action = {
                "status": "projections-rebuilt",
                "backend": self.backend.backend_name,
                "verification": verification,
            }
            self._last_error = ""
            self._last_action = action
            return action

    def status(self) -> dict[str, Any]:
        backups = sorted(
            (path.name for path in self.backup_root.iterdir() if path.is_dir()),
            reverse=True,
        )
        exports = sorted(
            (path.name for path in self.export_root.glob("*.zip")), reverse=True
        )
        return {
            "configured_mode": self.mode,
            "active_backend": self.backend.backend_name,
            "database_exists": self.database_path.exists(),
            "database_filename": self.database_path.name,
            "managed_documents": sorted(self.MANAGED_PATHS),
            "latest_backup": backups[0] if backups else "",
            "latest_export": exports[0] if exports else "",
            "last_error": self._last_error,
            "last_action": self._last_action,
            "health": self.backend.health(),
        }
