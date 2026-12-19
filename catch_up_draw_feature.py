"""Let returning players make up for recently missed days on request."""
from __future__ import annotations

import asyncio
import datetime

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
    CATCH_UP_ACTIONS = frozenset({"补签", "補簽", "補签", "补簽", "补抽", "補抽"})
    CATCH_UP_TITLE = "补签小猪"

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

    def _missed_days(self, user_id: str) -> list[datetime.date]:
        """Return recent days without a draw since the player joined, oldest first."""
        limit = self._catch_up_day_limit()
        if not limit:
            return []
        pigs = self._get_user_collection(user_id).get("pigs", {})
        joined = min(
            (str(pig["first_unlocked"]) for pig in pigs.values() if pig.get("first_unlocked")),
            default="",
        )
        if not joined:
            return []
        candidates = tuple(self._user_read_candidates(user_id))
        today = self._today()
        days = (today - datetime.timedelta(days=offset) for offset in range(limit, 0, -1))
        return [
            day
            for day in days
            if day.isoformat() > joined and not self._has_draw_record(candidates, day)
        ]

    def _draw_missed_day(self, user_id: str, day: datetime.date) -> tuple[dict, bool] | None:
        storage_id = self._storage_user_key(user_id)
        collection = self._get_user_collection(user_id)
        pig = self.draw_service.choose(self.pig_list, collection)
        is_new = str(pig["id"]) not in collection.get("pigs", {})
        if not getattr(self.storage, "supports_domain_writes", False):
            self._record_unlock(storage_id, pig, day.isoformat(), group_id=CATCH_UP_GROUP)
            return pig, is_new
        result = self.storage.create_daily_draw(
            draw_date=day.isoformat(),
            user_id=storage_id,
            user_candidates=tuple(self._user_read_candidates(user_id)),
            pig=pig,
            group_id=CATCH_UP_GROUP,
        )
        return (pig, is_new) if result.get("status") == "created" else None

    def _draw_missed_days(
        self, user_id: str
    ) -> tuple[list[tuple[datetime.date, dict, bool]], bool]:
        """Draw every missed day; days already drawn are kept if a later one fails."""
        caught: list[tuple[datetime.date, dict, bool]] = []
        try:
            for day in self._missed_days(user_id):
                if drawn := self._draw_missed_day(user_id, day):
                    caught.append((day, *drawn))
        except Exception:
            logger.exception("补签中断")
            return caught, False
        return caught, True

    async def _catch_up(self, event) -> None:
        self._claim_command_event(event)
        user_id = self._event_sender_id(event)
        if not self._catch_up_day_limit():
            await event.send(event.plain_result("🐽 本猪圈没有开放补签。"))
            return
        if not self.pig_list:
            await event.send(event.plain_result("小猪档案读取异常，快去后台翻看报错日志！"))
            return
        async with self._daily_draw_lock:
            caught, complete = await asyncio.to_thread(self._draw_missed_days, user_id)
        for day, pig, is_new in caught:
            result = "✨ 新猪入圈！" if is_new else "🔁 再次相遇，EX 进度 +1"
            try:
                await self.send_rendered_pig(
                    event,
                    pig,
                    user_id,
                    intro=f"📮 补签 {day.month}月{day.day}日：{result}",
                    fallback_title=self.CATCH_UP_TITLE,
                )
            except Exception:  # The draw is saved; still show the remaining pigs.
                logger.exception("补签小猪发送失败")
        if not complete:
            await event.send(event.plain_result("🐽 补签没能全部完成，稍后再发一次就会接着补。"))
        elif not caught:
            await event.send(event.plain_result("🐽 最近没有漏签，不用补。"))

    async def roll_pig(self, event, args: str = ""):
        if self.CATCH_UP_ACTIONS.intersection(str(args or "").split()):
            await self._catch_up(event)
            return
        await super().roll_pig(event)

    async def send_rendered_pig(
        self, event, pig_data, user_id, intro="", fallback_title="今日小猪"
    ):
        """Remind players who still have missed days when they see today's pig."""
        if fallback_title == "今日小猪" and str(user_id) == str(self._event_sender_id(event)):
            try:
                missed = len(await asyncio.to_thread(self._missed_days, str(user_id)))
            except Exception:
                logger.exception("待补签天数读取失败")
                missed = 0
            if missed:
                intro = f"{intro}\n📮 还有 {missed} 天可补签，发送 /今日小猪 补签"
        return await super().send_rendered_pig(
            event, pig_data, user_id, intro=intro, fallback_title=fallback_title
        )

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
