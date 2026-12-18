from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from . import manager as legacy_manager
from .json_storage import JSONStorage
from .manager import StorageManager as LegacyStorageManager
from .manager import StorageMigrationError
from .sqlite_primary import SQLitePrimaryStorage


class PrimaryStorageManager(LegacyStorageManager):
    """v3 storage selector with verified bootstrap and fail-closed recovery."""

    # Preserve the public v2 path set for integrations that instantiate the
    # legacy SQLiteStorage directly. v3 itself stores only runtime authority
    # documents; the cloud catalog remains an ordinary replaceable JSON cache.
    MANAGED_PATHS = {
        "rollpig_today.json",
        "pig_history.json",
        "roast_state.json",
        "ai_roast_copies.json",
        "pig_catalog.json",
        "local_overrides.json",
        "deleted_pigs.json",
    }
    RUNTIME_MANAGED_PATHS = MANAGED_PATHS - {"pig_catalog.json"}
    LEGACY_IMPORT_PATHS = MANAGED_PATHS

    def _new_sqlite(self, path: Path | None = None) -> SQLitePrimaryStorage:
        return SQLitePrimaryStorage(
            path or self.database_path,
            self.data_root,
            self.RUNTIME_MANAGED_PATHS,
            fallback=self.json_storage,
            lock=self._lock,
            busy_timeout_ms=self.busy_timeout_ms,
        )

    def _read_existing_json(self) -> dict[str, Any]:
        documents: dict[str, Any] = {}
        for relative in sorted(self.LEGACY_IMPORT_PATHS):
            path = self.data_root / relative
            if not path.exists():
                continue
            try:
                documents[relative] = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise StorageMigrationError(f'啟動遷移前無法讀取檔案 {relative}：{exc}') from exc
        return documents

    @staticmethod
    def _document_facts(documents: dict[str, Any]) -> dict[str, Any]:
        history = documents.get("pig_history.json")
        history = history if isinstance(history, dict) else {}
        users = history.get("users") if isinstance(history.get("users"), dict) else {}
        daily = history.get("daily") if isinstance(history.get("daily"), dict) else {}
        claims_root = (
            history.get("identity_claims")
            if isinstance(history.get("identity_claims"), dict)
            else {}
        )
        aliases_root = (
            history.get("identity_aliases")
            if isinstance(history.get("identity_aliases"), dict)
            else {}
        )
        roast = documents.get("roast_state.json")
        roast = roast if isinstance(roast, dict) else {}
        ai = documents.get("ai_roast_copies.json")
        ai = ai if isinstance(ai, dict) else {}
        copies = ai.get("copies") if isinstance(ai.get("copies"), dict) else {}
        attempts = ai.get("attempts") if isinstance(ai.get("attempts"), dict) else {}
        overrides = documents.get("local_overrides.json")
        tombstones = documents.get("deleted_pigs.json")
        return {
            "users": sum(1 for value in users.values() if isinstance(value, dict)),
            "user_pigs": sum(
                sum(
                    1
                    for record in value.get("pigs", {}).values()
                    if isinstance(record, dict)
                )
                for value in users.values()
                if isinstance(value, dict) and isinstance(value.get("pigs"), dict)
            ),
            "total_draws": sum(
                int(value.get("total_draws", 0) or 0)
                for value in users.values()
                if isinstance(value, dict)
            ),
            "daily_draws": sum(
                len(value.get("records", {}))
                for value in daily.values()
                if isinstance(value, dict) and isinstance(value.get("records"), dict)
            ),
            "identity_claims": sum(
                len(value) for value in claims_root.values() if isinstance(value, dict)
            ),
            "identity_aliases": sum(
                len(value.get("by_alias", {}))
                for value in aliases_root.values()
                if isinstance(value, dict) and isinstance(value.get("by_alias"), dict)
            ),
            "cooldowns": len(roast.get("cooldowns", {}))
            if isinstance(roast.get("cooldowns"), dict)
            else 0,
            "backdoors": len(roast.get("daily_backdoors", {}))
            if isinstance(roast.get("daily_backdoors"), dict)
            else 0,
            "roast_counts": len(roast.get("daily_roast_counts", {}))
            if isinstance(roast.get("daily_roast_counts"), dict)
            else 0,
            "penalties": len(roast.get("eaten_penalties", {}))
            if isinstance(roast.get("eaten_penalties"), dict)
            else 0,
            "eaten_events": len(roast.get("eaten_events", {}))
            if isinstance(roast.get("eaten_events"), dict)
            else 0,
            "ai_copies": sum(
                sum(1 for content in value.values() if str(content or "").strip())
                for value in copies.values()
                if isinstance(value, dict)
            ),
            "ai_attempts": sum(
                sum(1 for status in value.values() if str(status))
                for value in attempts.values()
                if isinstance(value, dict)
            ),
            "override_ids": sorted(
                str(value.get("id"))
                for value in overrides
                if isinstance(value, dict) and str(value.get("id") or "")
            )
            if isinstance(overrides, list)
            else [],
            "tombstones": sorted(str(value) for value in tombstones if str(value))
            if isinstance(tombstones, list)
            else [],
        }

    def _snapshot_existing_sidecars(self) -> dict[str, Path]:
        """Copy SQLite sidecars before opening a possibly corrupt database."""
        snapshots: dict[str, Path] = {}
        for suffix in ("-wal", "-shm"):
            source = Path(f"{self.database_path}{suffix}")
            if not source.exists():
                continue
            snapshot = self.data_root / (
                f".rollpig.db.preflight-{uuid.uuid4().hex}{suffix}"
            )
            shutil.copy2(source, snapshot)
            snapshots[suffix] = snapshot
        return snapshots

    @staticmethod
    def _discard_sidecar_snapshots(snapshots: dict[str, Path]) -> None:
        for snapshot in snapshots.values():
            snapshot.unlink(missing_ok=True)

    def _preserve_existing_database(self) -> str:
        """Copy a rejected database and its original sidecars before replacement."""
        if not self.database_path.exists():
            return ""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        preserved = self.data_root / f"rollpig.db.rejected-{stamp}"
        suffix = 0
        while preserved.exists():
            suffix += 1
            preserved = self.data_root / f"rollpig.db.rejected-{stamp}-{suffix}"
        shutil.copy2(self.database_path, preserved)
        snapshots = getattr(self, "_rejected_sidecar_snapshots", None)
        for sidecar_suffix in ("-wal", "-shm"):
            source = (
                snapshots.get(sidecar_suffix)
                if snapshots is not None
                else Path(f"{self.database_path}{sidecar_suffix}")
            )
            if source is not None and source.exists():
                shutil.copy2(source, Path(f"{preserved}{sidecar_suffix}"))
        if snapshots is not None:
            self._discard_sidecar_snapshots(snapshots)
            self._rejected_sidecar_snapshots = None
        return preserved.name

    def _replace_database(self, temporary: Path) -> None:
        self._remove_sqlite_sidecars(temporary)
        self._last_replaced_database = self._preserve_existing_database()
        legacy_manager.os.replace(temporary, self.database_path)
        self._remove_sqlite_sidecars(self.database_path)

    def _activate_sqlite(self) -> SQLitePrimaryStorage:
        backend = self._new_sqlite()
        verification = backend.verify()
        if not verification.get("ok"):
            raise StorageMigrationError('正式運行的 SQLite 數據庫未通過完整性檢查')
        self.backend = backend
        self._last_error = ""
        return backend

    def _create_empty_sqlite(self) -> dict[str, Any]:
        temporary = self.data_root / f".rollpig.db.bootstrap-{uuid.uuid4().hex}.tmp"
        temporary.unlink(missing_ok=True)
        self._remove_sqlite_sidecars(temporary)
        try:
            target = self._new_sqlite(temporary)
            verification = target.verify()
            if not verification.get("ok"):
                raise StorageMigrationError('新建的 SQLite 數據庫未通過完整性檢查')
            target.checkpoint()
            self._replace_database(temporary)
            backend = self._activate_sqlite()
            state = {
                "active_backend": "sqlite",
                "created_at": int(time.time()),
                "schema_version": backend.verify().get("schema_version", 0),
                "source": "empty-v3-bootstrap",
            }
            self.json_storage.save_json(self.state_path, state)
            result = {
                "status": "created-sqlite",
                "backend": "sqlite",
                "documents": 0,
                "verification": backend.verify(),
            }
            self._last_action = result
            return result
        except Exception:
            temporary.unlink(missing_ok=True)
            self._remove_sqlite_sidecars(temporary)
            raise

    def _migrate_documents_to_sqlite(
        self, documents: dict[str, Any], *, automatic: bool
    ) -> dict[str, Any]:
        backup = self._create_backup(documents)
        temporary = self.data_root / f".rollpig.db.migrating-{uuid.uuid4().hex}.tmp"
        temporary.unlink(missing_ok=True)
        self._remove_sqlite_sidecars(temporary)
        try:
            target = self._new_sqlite(temporary)
            target.import_legacy_documents(documents)
            verification = target.verify()
            if not verification.get("ok"):
                raise StorageMigrationError('SQLite 規範化數據匯入後未通過完整性檢查')
            exported = target.export_documents()
            expected_documents = {
                str(key): SQLitePrimaryStorage._clone(value)
                for key, value in documents.items()
            }
            expected_documents["pig_history.json"] = (
                SQLitePrimaryStorage._merge_today_into_history(
                    expected_documents.get("pig_history.json"),
                    expected_documents.get("rollpig_today.json"),
                )
            )
            expected_facts = self._document_facts(expected_documents)
            actual_facts = self._document_facts(exported)
            mismatched = {
                key: {"expected": expected_facts[key], "actual": actual_facts.get(key)}
                for key in expected_facts
                if expected_facts[key] != actual_facts.get(key)
            }
            if mismatched:
                names = ", ".join(sorted(mismatched)[:8])
                raise StorageMigrationError('數據遷移後的底層事實核對不一致：' + names)
            target.checkpoint()
            self._replace_database(temporary)
            backend = self._activate_sqlite()
            final_verification = backend.verify()
            replaced_database = getattr(self, "_last_replaced_database", "")
            state = {
                "active_backend": "sqlite",
                "migrated_at": int(time.time()),
                "backup_name": backup.name,
                "documents": len(documents),
                "schema_version": final_verification.get("schema_version", 0),
                "source": "automatic-json-migration"
                if automatic
                else "manual-json-migration",
                "replaced_database": replaced_database,
            }
            self.json_storage.save_json(self.state_path, state)
            result = {
                "status": "auto-migrated" if automatic else "migrated",
                "backend": "sqlite",
                "backup_name": backup.name,
                "documents": len(documents),
                "verification": final_verification,
                "replaced_database": replaced_database,
            }
            self._last_action = result
            return result
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            self._remove_sqlite_sidecars(temporary)
            self._last_error = str(exc)
            # Once a database exists, compatibility JSON is not a proven
            # recovery point. Do not switch the live instance after promotion.
            self._assert_json_authority()
            self.backend = self.json_storage
            if isinstance(exc, StorageMigrationError):
                raise
            raise StorageMigrationError(f'執行 SQLite 數據遷移時發生異常：{exc}') from exc

    def _recovery_required(self, reason: str) -> None:
        self._last_error = (
            f'檢測到 SQLite 數據庫需要修復，系統已緊急中止插件載入與遷移，並禁止回退至舊版或空白 JSON：{reason}。請立即停用插件並完整備份整個數據目錄（包含 rollpig.db、WAL 及 SHM 檔案），核驗並修復數據庫或還原已驗證的備份後再重載；切勿直接刪除數據庫或更改儲存模式以繞過檢查。詳細修復指引請查閱 docs/SQLITE-RECOVERY.md。'
        )
        raise StorageMigrationError(self._last_error)

    def _assert_json_authority(self) -> None:
        """Never infer a fresh installation merely from a missing DB file.

        Read the authority marker without JSONStorage: that helper creates or
        repairs missing/broken JSON, which is unsafe during recovery preflight.
        Explicit JSON mode is only valid for JSON-native or completed rollback
        installations, not a shortcut around a rejected SQL authority.
        """
        if self.database_path.exists() or any(
            Path(f"{self.database_path}{suffix}").exists()
            for suffix in ("-wal", "-shm")
        ):
            self._recovery_required('目錄中已存在現有的 SQLite 數據庫或未處理的附屬（sidecar）檔案')
        if not self.state_path.exists():
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            self._recovery_required(f'無法讀取或核驗 storage_state.json 狀態檔：{exc}')
        if not isinstance(state, dict):
            self._recovery_required('storage_state.json 的內容格式不是有效的物件結構')
        if state.get("active_backend") != "json":
            self._recovery_required('儲存狀態記錄顯示目前並非已確認的 JSON 主控模式，數據庫檔案可能已遺失')

    def _record_sqlite_authority(self, verification: dict[str, Any]) -> None:
        """Backfill the marker for databases promoted before it was required.

        Without it a later missing database looks like a first installation, and
        months-old compatibility JSON would silently become the authority.
        """
        if self.state_path.exists():
            try:
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                # An unreadable marker already fails closed; keep it as evidence.
                return
            if not isinstance(state, dict) or state.get("active_backend") == "sqlite":
                return
        try:
            self.json_storage.save_json(
                self.state_path,
                {
                    "active_backend": "sqlite",
                    "recorded_at": int(time.time()),
                    "schema_version": verification.get("schema_version", 0),
                    "source": "verified-existing-sqlite",
                },
            )
        except OSError as exc:
            self._last_error = (
                f'SQLite 數據庫正常，但無法寫入儲存權威記錄 storage_state.json，系統已中止載入：{exc}。'
                '請檢查數據目錄的磁碟空間與寫入權限後再重載，無須修復數據庫。詳見 docs/SQLITE-RECOVERY.md。'
            )
            raise StorageMigrationError(self._last_error) from exc

    def _preflight_existing_sqlite(self) -> None:
        """Read the existing SQL identity before the backend initializes tables."""
        with self.database_path.open("rb") as source:
            if source.read(16) != b"SQLite format 3\x00":
                raise StorageMigrationError('現有數據庫檔案為空、遭截斷損毀，或並非有效的 SQLite 格式')
        uri = self.database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(
            uri, uri=True, timeout=self.busy_timeout_ms / 1000,
        )) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            required = {"schema_migrations", "documents", "identities", "daily_draws", "user_pigs"}
            if not required.issubset(tables):
                raise StorageMigrationError('現有數據庫缺少 RollPig 核心數據表，為防覆蓋已禁止將其當作新庫初始化')
            version = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            if type(version) is not int or not 1 <= version <= 6:
                raise StorageMigrationError('無法核驗現有數據庫的 RollPig schema 結構版本')

    def _select_initial_backend(self) -> None:
        if self.mode == "json":
            self._assert_json_authority()
            # Read without JSONStorage's repair/default writes before activation.
            self._read_existing_json()
            self.backend = self.json_storage
            return
        if self.database_path.exists():
            sidecar_snapshots = self._snapshot_existing_sidecars()
            try:
                self._preflight_existing_sqlite()
                candidate = self._new_sqlite()
                verification = candidate.verify()
                if (
                    verification.get("integrity") == "ok"
                    and int(verification.get("foreign_key_errors", 0) or 0) == 0
                    and verification.get("projection_ok") is False
                ):
                    candidate.rebuild_projections(reason="startup-auto")
                    verification = candidate.verify()
                    self._last_action = {"status": "auto-repaired-normalized-state"}
                if not verification.get("ok"):
                    raise StorageMigrationError(
                        f"SQLite 完整性或規範化狀態校驗未通過：{verification.get('integrity')}"
                    )
                self.backend = candidate
                self._last_error = ""
                self._discard_sidecar_snapshots(sidecar_snapshots)
            except Exception as exc:
                self._rejected_sidecar_snapshots = sidecar_snapshots
                self._recovery_required(str(exc))
            self._record_sqlite_authority(verification)
            return
        self._assert_json_authority()
        # Invalid legacy JSON must not fall through to a helper that overwrites
        # it with empty defaults. Only a failed, uncommitted SQL migration of
        # readable JSON may retain the original JSON authority.
        documents = self._read_existing_json()
        try:
            if documents:
                self._migrate_documents_to_sqlite(documents, automatic=True)
            else:
                self._create_empty_sqlite()
        except Exception as exc:
            self._assert_json_authority()
            self.backend = self.json_storage
            self._last_error = f'首次建立 SQLite 數據庫失敗，系統將繼續沿用原有的 JSON 存檔：{exc}'

    def migrate_to_sqlite(self) -> dict[str, Any]:
        with self._lock:
            if self.mode == "json":
                raise StorageMigrationError(
                    '目前配置已鎖死使用 JSON 儲存，請先將 storage_backend 調整為 auto 再操作'
                )
            if isinstance(self.backend, SQLitePrimaryStorage):
                verification = self.backend.verify()
                if verification.get("ok"):
                    result = {
                        "status": "already-sqlite",
                        "backend": "sqlite",
                        "verification": verification,
                    }
                    self._last_action = result
                    return result
                self._recovery_required('當前 SQLite 數據庫尚未通過安全驗證，禁止使用舊版 JSON 強行重建覆蓋')
            self._assert_json_authority()
            documents = self._read_existing_json()
            if documents:
                return self._migrate_documents_to_sqlite(documents, automatic=False)
            return self._create_empty_sqlite()

    def export_json_backup(self) -> dict[str, Any]:
        with self._lock:
            if isinstance(self.backend, SQLitePrimaryStorage):
                documents = self.backend.export_documents()
                catalog_path = self.data_root / "pig_catalog.json"
                if catalog_path.exists():
                    documents["pig_catalog.json"] = self.json_storage.load_json(
                        catalog_path, []
                    )
            else:
                documents = self._read_existing_json()
            if not documents:
                raise StorageMigrationError('目前沒有任何可匯出的存檔數據')
            stamp = time.strftime("%Y%m%d-%H%M%S")
            archive = self.export_root / f"rollpig-json-{stamp}.zip"
            suffix = 0
            while archive.exists():
                suffix += 1
                archive = self.export_root / f"rollpig-json-{stamp}-{suffix}.zip"
            manifest = {
                "created_at": int(time.time()),
                "source_backend": self.backend.backend_name,
                "compatibility_mode": "on-demand"
                if isinstance(self.backend, SQLitePrimaryStorage)
                else "native-json",
                "documents": {
                    key: self._digest(value) for key, value in documents.items()
                },
            }
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
                for relative, value in sorted(documents.items()):
                    output.writestr(
                        relative,
                        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    )
                output.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                )
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            result = {
                "status": "exported",
                "filename": archive.name,
                "size": archive.stat().st_size,
                "sha256": digest,
                "documents": len(documents),
                "generated_on_demand": isinstance(self.backend, SQLitePrimaryStorage),
            }
            self._last_action = result
            return result

    def rollback_to_json(self) -> dict[str, Any]:
        with self._lock:
            previous = self.backend
            if isinstance(previous, SQLitePrimaryStorage):
                previous.checkpoint()
            try:
                return super().rollback_to_json()
            finally:
                # A missing path means the database moved, even if a later step
                # failed and the backend could not be switched.
                if isinstance(previous, SQLitePrimaryStorage) and (
                    self.backend is not previous or not self.database_path.exists()
                ):
                    previous.retire()

    def status(self) -> dict[str, Any]:
        status = super().status()
        status["sqlite_default"] = self.mode != "json"
        status["compatibility_exports_on_demand"] = isinstance(
            self.backend, SQLitePrimaryStorage
        )
        status["managed_documents"] = sorted(self.RUNTIME_MANAGED_PATHS)
        status["json_cache_documents"] = ["pig_catalog.json"]
        status["last_replaced_database"] = getattr(
            self, "_last_replaced_database", ""
        )
        return status


StorageManager = PrimaryStorageManager
JSONStorageBackend = JSONStorage
