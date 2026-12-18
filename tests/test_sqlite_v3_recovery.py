from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from storage import SQLitePrimaryStorage, StorageManager, StorageMigrationError


def _write_minimal_json_history(root: Path) -> None:
    history = {
        "version": 1,
        "users": {
            "v2|qq|user|1": {
                "total_draws": 1,
                "active_days": 1,
                "duplicate_streak": 0,
                "pigs": {
                    "pig-a": {
                        "first_unlocked": "2026-08-04",
                        "last_drawn": "2026-08-04",
                        "count": 1,
                    }
                },
            }
        },
        "daily": {
            "2026-08-04": {
                "draws": 1,
                "new_unlocks": 1,
                "users": ["v2|qq|user|1"],
                "records": {"v2|qq|user|1": "pig-a"},
            }
        },
        "pig_snapshots": {"pig-a": {"id": "pig-a", "name": "A"}},
    }
    (root / "pig_history.json").write_text(
        json.dumps(history, ensure_ascii=False), encoding="utf-8"
    )


@pytest.mark.parametrize("legacy_json", [False, True])
def test_rejected_database_never_activates_old_or_empty_json(tmp_path, legacy_json):
    broken = b"not-a-sqlite-database"
    (tmp_path / "rollpig.db").write_bytes(broken)
    (tmp_path / "rollpig.db-wal").write_bytes(b"rejected-wal")
    (tmp_path / "rollpig.db-shm").write_bytes(b"rejected-shm")
    if legacy_json:
        _write_minimal_json_history(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.json")}

    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode="auto")

    assert (tmp_path / "rollpig.db").read_bytes() == broken
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.json")} == before
    assert not list(tmp_path.glob("rollpig.db.rejected-*"))
    # Original sidecars may be touched by SQLite during open. Preflight copies
    # remain available even though no manager or plugin instance is returned.
    assert any(p.read_bytes() == b"rejected-wal" for p in tmp_path.glob(".rollpig.db.preflight-*-wal"))
    assert any(p.read_bytes() == b"rejected-shm" for p in tmp_path.glob(".rollpig.db.preflight-*-shm"))


@pytest.mark.parametrize("mode", ["auto", "sqlite", "json"])
def test_sql_authority_marker_blocks_missing_database_bootstrap(tmp_path, mode):
    _write_minimal_json_history(tmp_path)
    marker = tmp_path / "storage_state.json"
    marker.write_text('{"active_backend": "sqlite"}', encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.json")}

    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode=mode)

    assert not (tmp_path / "rollpig.db").exists()
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.json")} == before


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_orphan_sidecar_is_not_a_fresh_installation(tmp_path, suffix):
    sidecar = tmp_path / f"rollpig.db{suffix}"
    sidecar.write_bytes(b"unreconciled")
    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode="auto")
    assert not (tmp_path / "rollpig.db").exists()
    assert sidecar.read_bytes() == b"unreconciled"
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("content", ["not-json", "[]", "{}"])
def test_unverifiable_authority_marker_is_preserved(tmp_path, content):
    marker = tmp_path / "storage_state.json"
    marker.write_text(content, encoding="utf-8")
    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode="auto")
    assert marker.read_text(encoding="utf-8") == content
    assert not (tmp_path / "rollpig.db").exists()


def test_json_configuration_cannot_bypass_existing_sql_authority(tmp_path):
    manager = StorageManager(tmp_path, mode="auto")
    manager.backend.create_daily_draw(
        draw_date="2026-08-04", user_id="user-1", pig={"id": "pig-a", "name": "A"}
    )
    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode="json")
    assert not (tmp_path / "pig_history.json").exists()
    assert StorageManager(tmp_path, mode="auto").backend.get_user_collection(("user-1",))["total_draws"] == 1


def test_json_native_installation_still_works(tmp_path):
    _write_minimal_json_history(tmp_path)
    manager = StorageManager(tmp_path, mode="json")
    assert manager.backend.backend_name == "json"
    assert not (tmp_path / "rollpig.db").exists()


def test_uncommitted_first_migration_failure_retains_original_json(tmp_path, monkeypatch):
    _write_minimal_json_history(tmp_path)
    history = tmp_path / "pig_history.json"
    before = history.read_bytes()

    def fail_new_sqlite(self, path=None):
        raise OSError("simulated storage unavailable before promotion")

    monkeypatch.setattr(StorageManager, "_new_sqlite", fail_new_sqlite)
    manager = StorageManager(tmp_path, mode="auto")
    assert manager.backend.backend_name == "json"
    assert history.read_bytes() == before
    assert not (tmp_path / "rollpig.db").exists()


def test_broken_legacy_json_is_not_overwritten_with_empty_defaults(tmp_path):
    history = tmp_path / "pig_history.json"
    history.write_bytes(b"broken-json")
    with pytest.raises(StorageMigrationError, match=r"pig_history\.json"):
        StorageManager(tmp_path, mode="auto")
    assert history.read_bytes() == b"broken-json"
    assert not (tmp_path / "rollpig.db").exists()


def test_retry_migration_cannot_replace_a_failed_live_sqlite(tmp_path, monkeypatch):
    manager = StorageManager(tmp_path, mode="auto")
    _write_minimal_json_history(tmp_path)
    original_backend = manager.backend
    monkeypatch.setattr(original_backend, "verify", lambda: {"ok": False})
    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        manager.migrate_to_sqlite()
    assert manager.backend is original_backend
    assert not list(tmp_path.glob("rollpig.db.rejected-*"))


def test_repaired_database_can_load_again(tmp_path):
    manager = StorageManager(tmp_path, mode="auto")
    manager.backend.create_daily_draw(
        draw_date="2026-08-04", user_id="user-1", pig={"id": "pig-a", "name": "A"}
    )
    manager.backend.checkpoint()
    database = tmp_path / "rollpig.db"
    healthy = database.read_bytes()
    database.write_bytes(b"broken")
    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode="auto")
    database.write_bytes(healthy)
    recovered = StorageManager(tmp_path, mode="auto")
    assert isinstance(recovered.backend, SQLitePrimaryStorage)
    assert recovered.backend.get_user_collection(("user-1",))["total_draws"] == 1


def test_rollback_disabled_database_contains_latest_checkpointed_draw(tmp_path):
    manager = StorageManager(tmp_path, mode="auto")
    storage = manager.backend
    result = storage.create_daily_draw(
        draw_date="2026-08-04",
        user_id="v2|qq|user|9",
        pig={"id": "pig-z", "name": "Z"},
        group_id="v2|qq|group|7",
    )
    assert result["created"] is True

    rollback = manager.rollback_to_json()
    disabled = tmp_path / rollback["disabled_database"]
    assert disabled.exists()

    connection = sqlite3.connect(disabled)
    try:
        row = connection.execute(
            "SELECT pig_id FROM daily_draws "
            "WHERE draw_date = ? AND user_id = ?",
            ("2026-08-04", "v2|qq|user|9"),
        ).fetchone()
        assert row == ("pig-z",)
    finally:
        connection.close()

    # Completed, reconciled rollback is still a legitimate JSON authority.
    restarted = StorageManager(tmp_path, mode="json")
    assert restarted.backend.backend_name == "json"
    history = restarted.backend.load_json(tmp_path / "pig_history.json", {})
    assert history["daily"]["2026-08-04"]["records"]["v2|qq|user|9"] == "pig-z"


@pytest.mark.parametrize("stale_marker", [None, '{"active_backend": "json"}'])
def test_existing_database_without_marker_cannot_later_fall_back_to_old_json(
    tmp_path, stale_marker
):
    """Databases promoted by older versions never recorded SQL authority."""
    storage = StorageManager(tmp_path, mode="auto").backend
    storage.create_daily_draw(
        draw_date="2026-12-01", user_id="user-1", pig={"id": "pig-a", "name": "A"}
    )
    marker = tmp_path / "storage_state.json"
    marker.unlink()
    if stale_marker:
        marker.write_text(stale_marker, encoding="utf-8")
    _write_minimal_json_history(tmp_path)

    StorageManager(tmp_path, mode="auto").backend.checkpoint()
    assert json.loads(marker.read_text(encoding="utf-8"))["active_backend"] == "sqlite"

    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"rollpig.db{suffix}").unlink(missing_ok=True)
    with pytest.raises(StorageMigrationError, match=r"docs/SQLITE-RECOVERY\.md"):
        StorageManager(tmp_path, mode="auto")
    assert not (tmp_path / "rollpig.db").exists()


def test_marker_write_failure_stops_loading_and_keeps_the_database(tmp_path, monkeypatch):
    storage = StorageManager(tmp_path, mode="auto").backend
    storage.create_daily_draw(
        draw_date="2026-12-01", user_id="user-1", pig={"id": "pig-a", "name": "A"}
    )
    (tmp_path / "storage_state.json").unlink()

    def read_only(*args, **kwargs):
        raise OSError("read-only")

    with monkeypatch.context() as patch:
        patch.setattr("storage.manager.JSONStorage.save_json", read_only)
        with pytest.raises(StorageMigrationError, match="read-only"):
            StorageManager(tmp_path, mode="auto")

    restarted = StorageManager(tmp_path, mode="auto").backend
    assert restarted.get_user_collection(("user-1",))["total_draws"] == 1


def test_unreadable_marker_is_kept_when_the_database_is_healthy(tmp_path):
    StorageManager(tmp_path, mode="auto")
    marker = tmp_path / "storage_state.json"
    marker.write_text("not-json", encoding="utf-8")
    assert isinstance(StorageManager(tmp_path, mode="auto").backend, SQLitePrimaryStorage)
    assert marker.read_text(encoding="utf-8") == "not-json"


@pytest.mark.parametrize("step", ["sidecars", "marker"])
def test_late_rollback_failure_restores_sqlite(tmp_path, monkeypatch, step):
    manager = StorageManager(tmp_path, mode="auto")
    storage = manager.backend
    storage.create_daily_draw(
        draw_date="2026-12-01", user_id="user-1", pig={"id": "pig-a", "name": "A"}
    )

    def fail(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        if step == "sidecars":
            patch.setattr(manager, "_remove_sqlite_sidecars", fail)
        else:
            patch.setattr(manager.json_storage, "save_json", fail)
        with pytest.raises(OSError, match="disk full"):
            manager.rollback_to_json()

    assert manager.backend is storage
    assert not list(tmp_path.glob("rollpig.db.disabled-*"))
    storage.create_daily_draw(
        draw_date="2026-12-02", user_id="user-1", pig={"id": "pig-b", "name": "B"}
    )
    restarted = StorageManager(tmp_path, mode="auto").backend
    assert restarted.get_user_collection(("user-1",))["total_draws"] == 2


def test_unrestorable_rollback_retires_sqlite_instead_of_recreating_it(tmp_path, monkeypatch):
    import storage.manager as manager_module

    manager = StorageManager(tmp_path, mode="auto")
    storage = manager.backend
    real_replace = manager_module.os.replace

    def replace(source, target):
        if Path(target) == manager.database_path:
            raise OSError("cannot restore")
        return real_replace(source, target)

    def fail(*args, **kwargs):
        raise OSError("busy")

    monkeypatch.setattr(manager, "_remove_sqlite_sidecars", fail)
    monkeypatch.setattr(manager_module.os, "replace", replace)
    with pytest.raises(OSError, match="cannot restore"):
        manager.rollback_to_json()
    with pytest.raises(RuntimeError, match="rolled back"):
        storage.create_daily_draw(
            draw_date="2026-12-02", user_id="user-1", pig={"id": "pig-b", "name": "B"}
        )
    assert not manager.database_path.exists()
    assert len(list(tmp_path.glob("rollpig.db.disabled-*"))) == 1


def test_sqlite_writes_never_return_cached_documents(tmp_path):
    """A late result must not be able to overwrite state reloaded by a rollback."""
    storage = StorageManager(tmp_path, mode="auto").backend
    draw = {"draw_date": "2026-12-01", "user_id": "u", "group_id": "g"}
    ai = {
        "pig_id": "pig-a", "generated_date": "2026-12-01",
        "cutoff_date": "2026-11-01", "through_date": "2026-12-01",
    }
    results = [
        storage.create_daily_draw(**draw, pig=None),
        storage.create_daily_draw(**draw, pig={"id": "pig-a", "name": "A"}),
        storage.create_daily_draw(**draw, pig={"id": "pig-a", "name": "A"}),
        storage.replace_daily_pig_with_eaten(
            **draw, due_date="2026-12-02", cutoff_date="2026-11-01", actor_id="chef",
            outcome="eat_success", eaten_pig={"id": "eaten", "name": "吃掉了"},
        ),
        storage.consume_roast_charge(
            group_id="g", actor_id="u", now=1000.0, max_charges=2, recovery_seconds=60
        ),
        storage.grant_roast_charge(
            group_id="g", actor_id="u", now=1001.0, max_charges=2, recovery_seconds=60
        ),
        storage.claim_ai_roast_generation(
            **ai, owner_token="t", attempted_at=1.0
        ),
        storage.complete_ai_roast_generation(
            **ai, owner_token="t", content="copy", completed_at=2.0
        ),
        storage.increment_roast_count(**draw, cutoff_date="2026-11-01"),
        storage.consume_daily_backdoor(
            draw_date="2026-12-01", actor_id="u", cutoff_date="2026-11-01"
        ),
        storage.remember_identity_alias(namespace="tg", canonical_id="1", username="n"),
        storage.claim_legacy_identity(
            namespaced="v2|x|user|1", legacy="1", kind="users",
            accepted_claims=("v2|x|user|1", "1"),
        ),
    ]
    for result in results:
        assert not {"history", "roast_state", "ai_roast_copies"} & set(result), result
