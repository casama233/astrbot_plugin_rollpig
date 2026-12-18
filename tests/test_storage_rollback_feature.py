"""Rolling back to JSON must carry over everything recorded since startup."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import types
from pathlib import Path

import pytest

try:  # Unit tests do not need a running AstrBot web server.
    import astrbot.api.web  # type: ignore  # noqa: F401
except ModuleNotFoundError:
    astrbot_module = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    api_module = sys.modules.setdefault("astrbot.api", types.ModuleType("astrbot.api"))
    web_module = types.ModuleType("astrbot.api.web")
    web_module.request = types.SimpleNamespace()
    sys.modules.setdefault("astrbot.api.web", web_module)
    astrbot_module.api = api_module
    if not hasattr(api_module, "logger"):
        api_module.logger = types.SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )

import storage_rollback_feature as feature_module
from storage import StorageManager
from storage_rollback_feature import StorageRollbackMixin


class _Plugin(StorageRollbackMixin):
    def __init__(self, root: Path):
        self._data_lock = threading.RLock()
        self._storage_admin_lock = asyncio.Lock()
        self.storage_manager = StorageManager(root, mode="auto", lock=self._data_lock)
        self.storage = self.storage_manager.backend
        self.history_path = root / "pig_history.json"
        self.roast_state_path = root / "roast_state.json"
        self.ai_roast_copies_path = root / "ai_roast_copies.json"
        self._runtime_snapshot = self.storage.load_runtime_snapshot()
        self.history = self._runtime_snapshot["history"]
        self.roast_state = self._runtime_snapshot["roast_state"]
        self.ai_roast_copies = self._runtime_snapshot["ai_roast_copies"]

    def load_json(self, path, default):
        return self.storage.load_json(path, default)

    def _is_authorized_write_request(self, request, payload):
        return True

    def _jsonify(self, value):
        return value


def _draw(storage, day, user="u"):
    return storage.create_daily_draw(
        draw_date=day, user_id=user, pig={"id": f"pig-{day}", "name": day}
    )


def test_rollback_replaces_startup_state_before_the_next_json_write(tmp_path):
    _draw(StorageManager(tmp_path, mode="auto").backend, "2026-12-01")
    plugin = _Plugin(tmp_path)
    for day in ("2026-12-02", "2026-12-03"):
        _draw(plugin.storage, day)
    assert set(plugin.history["daily"]) == {"2026-12-01"}

    plugin._rollback_storage_to_json()

    assert plugin.storage.backend_name == "json"
    expected = {"2026-12-01", "2026-12-02", "2026-12-03"}
    assert set(plugin.history["daily"]) == expected
    # JSON mode writes the whole in-memory document on the next draw.
    plugin.storage.save_json(plugin.history_path, plugin.history)
    on_disk = json.loads(plugin.history_path.read_text(encoding="utf-8"))
    assert set(on_disk["daily"]) == expected
    assert on_disk["users"]["u"]["total_draws"] == 3
    # Startup catalog layers must not mask later JSON edits either.
    assert plugin._runtime_snapshot == {}

    # auto mode imports the JSON again on restart without losing a day.
    restarted = StorageManager(tmp_path, mode="auto").backend
    assert restarted.get_user_collection(("u",))["total_draws"] == 3


def test_late_call_on_retired_sqlite_does_not_recreate_a_database(tmp_path):
    plugin = _Plugin(tmp_path)
    late = plugin.storage
    plugin._rollback_storage_to_json()
    with pytest.raises(RuntimeError, match="rolled back"):
        _draw(late, "2026-12-04")
    assert not (tmp_path / "rollpig.db").exists()


def test_failed_rollback_keeps_sqlite_active(tmp_path, monkeypatch):
    plugin = _Plugin(tmp_path)
    sqlite, history = plugin.storage, plugin.history

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(plugin.storage_manager.json_storage, "save_json_batch", fail)
    with pytest.raises(OSError, match="disk full"):
        plugin._rollback_storage_to_json()
    assert plugin.storage is sqlite
    assert plugin.history is history
    assert _draw(plugin.storage, "2026-12-05")["created"] is True


def test_page_requires_confirmation_then_rolls_back(tmp_path, monkeypatch):
    payload = {}

    async def read(default=None):
        return payload

    monkeypatch.setattr(feature_module, "request", types.SimpleNamespace(json=read))

    async def scenario():
        plugin = _Plugin(tmp_path)
        assert (await plugin.page_storage_rollback())["status"] == "error"
        assert plugin.storage.backend_name != "json"
        payload["confirm"] = True
        assert (await plugin.page_storage_rollback())["status"] == "ok"
        assert plugin.storage.backend_name == "json"

    asyncio.run(scenario())
