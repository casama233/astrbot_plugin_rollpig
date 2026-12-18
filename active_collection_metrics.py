"""Collection progress of players who actually showed up recently."""
from __future__ import annotations

import datetime
import statistics


class ActiveCollectionMetricsMixin:
    ACTIVE_COLLECTION_DAYS = 30

    def _active_unlock_counts(self, catalog_ids: set[str]) -> list[int]:
        today = self._today()
        days = [
            (today - datetime.timedelta(days=offset)).isoformat()
            for offset in range(self.ACTIVE_COLLECTION_DAYS)
        ]
        if getattr(self.storage, "supports_dashboard_analytics", False):
            return self.storage.get_active_unlock_counts(
                since=days[-1], catalog_ids=tuple(catalog_ids)
            )
        users = self._dashboard_logical_users()
        daily = self.history.get("daily", {})
        active = set()
        for day in days:
            active |= self._dashboard_json_day_facts(day, daily.get(day, {}), users)["users"]
        return [
            len(catalog_ids.intersection(users.get(user_id, {}).get("pigs", {})))
            for user_id in active
        ]

    def _build_overview_data(self) -> dict:
        data = super()._build_overview_data()
        with self._data_lock:
            catalog_ids = {str(pig.get("id") or "") for pig in self.pig_list} - {""}
            counts = self._active_unlock_counts(catalog_ids)
        average = statistics.fmean(counts) if counts else 0.0
        median = statistics.median(counts) if counts else 0.0
        size = len(catalog_ids) or 1
        data["metrics"].update(
            {
                "active_window_days": self.ACTIVE_COLLECTION_DAYS,
                "active_users": len(counts),
                "active_average_unlocked": round(average, 2),
                "active_average_unlock_rate": round(average / size * 100, 2),
                "active_median_unlocked": round(median, 1),
                "active_median_unlock_rate": round(median / size * 100, 2),
            }
        )
        return data
