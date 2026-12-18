from __future__ import annotations

import asyncio

from astrbot.api import logger
from astrbot.api.web import request

try:
    from .storage import StorageMigrationError
except ImportError:  # pragma: no cover - direct module loading compatibility
    from storage import StorageMigrationError


class StorageRollbackMixin:
    """Switch the live plugin from SQLite back to JSON without stale state.

    SQLite mode reads and writes normalized tables directly, so the in-memory
    documents loaded at startup go stale. JSON mode writes those documents back
    wholesale. They must therefore be replaced by the exported ones before the
    next command runs, or the first draw would erase everything since startup.
    """

    def _rollback_storage_to_json(self) -> dict:
        # The storage manager and both backends share this re-entrant lock.
        with self._data_lock:
            try:
                return self.storage_manager.rollback_to_json()
            finally:
                # Also covers a failure after the database was already retired.
                if self.storage is not self.storage_manager.backend:
                    self.storage = self.storage_manager.backend
                    self._reload_json_runtime_state()

    def _reload_json_runtime_state(self) -> None:
        self._runtime_snapshot = {}
        self.history = self.load_json(
            self.history_path,
            {"version": 1, "users": {}, "daily": {}, "pig_snapshots": {}},
        )
        self.roast_state = self.load_json(
            self.roast_state_path,
            {
                "version": 1,
                "cooldowns": {},
                "roast_charges": {},
                "daily_backdoors": {},
                "daily_roast_counts": {},
                "eaten_penalties": {},
                "eaten_events": {},
            },
        )
        self.ai_roast_copies = self.load_json(
            self.ai_roast_copies_path, {"version": 2, "copies": {}, "attempts": {}}
        )

    async def page_storage_rollback(self):
        """管理面板：先把 SQLite 最新文档写回 JSON，再停用数据库。"""
        try:
            payload = await request.json(default={})
            if not self._is_authorized_write_request(request, payload):
                return self._jsonify({"status": "error", "message": '访问来源异常或校验令牌已失效'})
            if not bool(payload.get("confirm")):
                return self._jsonify({"status": "error", "message": '请先明确确认后再执行数据回滚操作'})
            async with self._storage_admin_lock:
                data = await asyncio.to_thread(self._rollback_storage_to_json)
            logger.warning(
                f"存储已回滚到 JSON：disabled={data.get('disabled_database', '')}"
            )
            return self._jsonify({"status": "ok", "data": data})
        except StorageMigrationError as exc:
            return self._jsonify({"status": "error", "message": str(exc)})
        except Exception as exc:
            logger.exception("回滚 JSON 存储失败")
            return self._jsonify({"status": "error", "message": f'存储数据回滚失败：{exc}'})
