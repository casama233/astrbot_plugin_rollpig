"""Fill recently missed days when a returning player draws today's pig."""
from __future__ import annotations

import asyncio
import datetime
from typing import Iterator

from astrbot.api import logger

try:
    from .storage.base import CATCH_UP_GROUP
except ImportError:  # pragma: no cover - direct module loading compatibility
    from storage.base import CATCH_UP_GROUP


class CatchUpDrawMixin:
    """Grow the permanent collection without adding a second pig of the day.

    Caught-up draws are ordinary records dated on the missed day, so ownership,
    EX progress, exports and rollbacks need no special handling. The marker group
    only tells the dashboard that nobody actually showed up that day.
    """

    CATCH_UP_DEFAULT_DAYS = 2
    CATCH_UP_MAX_DAYS = 7

    def _catch_up_day_limit(self) -> int:
        try:
            days = int(self.config.get("catch_up_draw_days", self.CATCH_UP_DEFAULT_DAYS))
        except (TypeError, ValueError):
            days = self.CATCH_UP_DEFAULT_DAYS
        return min(self.CATCH_UP_MAX_DAYS, max(0, days))

    def _has_draw_record(self, candidates: tuple[str, ...], day: datetime.date) -> bool:
        key = day.isoformat()
        if getattr(self.storage, "supports_domain_reads", False):
            return bool(self.storage.get_daily_draw(key, candidates))
        day = self.history.get("daily", {}).get(key, {})
        drawn = {*day.get("records", {}), *day.get("users", [])}
        return not drawn.isdisjoint(candidates)

    def _missed_days(
        self, candidates: tuple[str, ...], today: datetime.date, limit: int
    ) -> list[datetime.date]:
        """Return the unbroken gap right before today, oldest first."""
        if self._has_draw_record(candidates, today):
            return []
        missed: list[datetime.date] = []
        for offset in range(1, limit + 1):
            day = today - datetime.timedelta(days=offset)
            if self._has_draw_record(candidates, day):
                break
            missed.append(day)
        return missed[::-1]

    def _catch_up_missed_days(
        self, user_id: str, storage_id: str, candidates: tuple[str, ...]
    ) -> list[tuple[dict, bool]]:
        """Draw for the missed days; a failure here must never block today's draw."""
        caught: list[tuple[dict, bool]] = []
        try:
            for result in self._draw_missed_days(user_id, storage_id, candidates):
                caught.append(result)
        except Exception:
            logger.exception("缺席补抽中断，继续今日抽取")
        return caught

    def _draw_missed_days(
        self, user_id: str, storage_id: str, candidates: tuple[str, ...]
    ) -> Iterator[tuple[dict, bool]]:
        limit = self._catch_up_day_limit()
        if not limit or not self.pig_list:
            return
        collection = self._get_user_collection(user_id)
        if not int(collection.get("total_draws", 0) or 0):
            return  # A first draw has no absence to make up for.
        for day in self._missed_days(candidates, self._today(), limit):
            collection = self._get_user_collection(user_id)
            pig = self.draw_service.choose(self.pig_list, collection)
            is_new = str(pig["id"]) not in collection.get("pigs", {})
            if getattr(self.storage, "supports_domain_writes", False):
                result = self.storage.create_daily_draw(
                    draw_date=day.isoformat(),
                    user_id=storage_id,
                    user_candidates=candidates,
                    pig=pig,
                    group_id=CATCH_UP_GROUP,
                )
                if result.get("status") != "created":
                    continue
            else:
                self._record_unlock(
                    storage_id, pig, day.isoformat(), group_id=CATCH_UP_GROUP
                )
            yield pig, is_new

    @staticmethod
    def _catch_up_message(caught: list[tuple[dict, bool]]) -> str:
        lines = [f"🐽 你缺席的日子，小猪也在排队：补抽 {len(caught)} 次"]
        for pig, is_new in caught:
            name = str(pig.get("name") or pig.get("id"))
            lines.append(f"✨ 新猪入圈：{name}" if is_new else f"🔁 再次相遇：{name}（EX 进度 +1）")
        return "\n".join(lines)

    async def roll_pig(self, event):
        self._claim_command_event(event)
        actor_id = self._event_sender_id(event)
        caught: list[tuple[dict, bool]] = []
        looking_at_others = self.at_view_pig and any(
            user_id != actor_id for user_id in self.get_at_ids(event)
        )
        if not looking_at_others:
            storage_id = self._storage_user_key(actor_id)
            candidates = tuple(self._user_read_candidates(actor_id))
            async with self._daily_draw_lock:
                caught = await asyncio.to_thread(
                    self._catch_up_missed_days, actor_id, storage_id, candidates
                )
        await super().roll_pig(event)
        if caught:
            await event.send(event.plain_result(self._catch_up_message(caught)))

    def _dashboard_json_day_facts(self, day_key, item, logical_users=None):
        facts = super()._dashboard_json_day_facts(day_key, item, logical_users)
        groups = item.get("groups", {}) if isinstance(item, dict) else {}
        absent = groups.get(CATCH_UP_GROUP, []) if isinstance(groups, dict) else []
        if absent:
            drawn = {*item.get("records", {}), *item.get("users", [])}
            # One player may own several ids; any real draw counts as a visit.
            facts["users"] = facts["users"] & {
                self._dashboard_canonical_user_id(str(user_id))
                for user_id in drawn.difference(absent)
            }
        return facts
