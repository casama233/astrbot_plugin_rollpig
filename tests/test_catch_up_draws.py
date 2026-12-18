"""Returning players fill recent gaps without faking attendance."""
from __future__ import annotations

import ast
import asyncio
import datetime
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

from active_collection_metrics import ActiveCollectionMetricsMixin
from catch_up_draw_feature import CatchUpDrawMixin
from services.collection_service import CollectionService
from services.draw_service import DrawService
from storage import StorageManager
from storage.base import CATCH_UP_GROUP

TODAY = datetime.date(2026, 12, 18)
PIGS = [{"id": f"pig-{i}", "name": f"P{i}"} for i in range(40)]


def _legacy(name: str):
    source = (Path(__file__).parents[1] / "legacy_main.py").read_text(encoding="utf-8")
    method = next(
        node for node in ast.walk(ast.parse(source)) if getattr(node, "name", "") == name
    )
    scope = {"datetime": datetime}
    exec("from __future__ import annotations\n" + ast.unparse(method), scope)
    return scope[name]


def _day(offset: int) -> str:
    return (TODAY - datetime.timedelta(days=offset)).isoformat()


class _Base:
    """The parts of the legacy plugin that a draw touches."""

    def __init__(self, root: Path, mode: str, days=2):
        self.config = {"catch_up_draw_days": days}
        self._data_lock = threading.RLock()
        self._daily_draw_lock = asyncio.Lock()
        self.storage = StorageManager(root, mode=mode, lock=self._data_lock).backend
        self.history = {"users": {}, "daily": {}}
        self.pig_list = [dict(pig) for pig in PIGS]
        self.draw_service = DrawService()
        self.collection_service = CollectionService()
        self.at_view_pig = True
        self.mentions: list[str] = []
        self.history_path = root / "pig_history.json"
        self.save_json = self.storage.save_json
        self.sql = getattr(self.storage, "supports_domain_writes", False)

    def _claim_command_event(self, event):
        event.claimed = True

    def _event_sender_id(self, event):
        return "u"

    def get_at_ids(self, event):
        return self.mentions

    def _today(self):
        return TODAY

    def _storage_user_key(self, user_id):
        return user_id

    def _user_read_candidates(self, user_id):
        return [user_id]

    def _dashboard_canonical_user_id(self, user_id):
        return user_id.removeprefix("legacy-")

    def _get_user_collection(self, user_id):
        if self.sql:
            return self.storage.get_user_collection((user_id,)) or {}
        return self.history["users"].get(user_id, {})

    _record_unlock = _legacy("_record_unlock")
    _dashboard_json_day_facts = _legacy("_dashboard_json_day_facts")

    def draw(self, offset: int, user="u", pig=PIGS[0], group="g"):
        if self.sql:
            self.storage.create_daily_draw(
                draw_date=_day(offset), user_id=user, pig=pig, group_id=group
            )
        else:
            self._record_unlock(user, pig, _day(offset), group_id=group)

    async def roll_pig(self, event):
        if not self.mentions and not self._has_draw_record(("u",), TODAY):
            self.draw(0, pig=PIGS[1])
        await event.send("card")

    def _dashboard_logical_users(self):
        return self.history["users"]

    def _build_overview_data(self):
        return {"metrics": {}}


class _Plugin(ActiveCollectionMetricsMixin, CatchUpDrawMixin, _Base):
    def days(self):
        return [o for o in range(12) if self._has_draw_record(("u",), TODAY - datetime.timedelta(days=o))]

    def roll(self):
        sent = []

        async def send(value):
            sent.append(value)

        event = types.SimpleNamespace(send=send, plain_result=str)
        asyncio.run(self.roll_pig(event))
        return sent


@pytest.fixture(params=["auto", "json"])
def make(request, tmp_path):
    return lambda **kwargs: _Plugin(tmp_path, request.param, **kwargs)


def test_long_absence_fills_two_days_once(make):
    plugin = make()
    plugin.draw(9)
    sent = plugin.roll()
    assert plugin.days() == [0, 1, 2, 9]
    assert plugin._get_user_collection("u")["total_draws"] == 4
    assert sent[0] == "card" and "补抽 2 次" in sent[1]
    assert plugin.roll() == ["card"]
    assert plugin._get_user_collection("u")["total_draws"] == 4


@pytest.mark.parametrize(
    ("previous", "expected"), [(1, [0, 1]), (2, [0, 1, 2]), (3, [0, 1, 2, 3])]
)
def test_only_the_gap_before_today_is_filled(make, previous, expected):
    plugin = make()
    plugin.draw(previous)
    plugin.roll()
    assert plugin.days() == expected


def test_an_older_gap_stays_closed_once_the_player_is_back(make):
    plugin = make()
    plugin.draw(8)
    plugin.draw(1)
    plugin.roll()
    assert plugin.days() == [0, 1, 8]


def test_new_players_get_nothing_extra(make):
    plugin = make()
    assert plugin.roll() == ["card"] and plugin.days() == [0]


def test_looking_at_someone_else_never_draws(make):
    plugin = make()
    plugin.draw(5)
    plugin.mentions = ["other"]
    assert plugin.roll() == ["card"]
    assert plugin.days() == [5]


@pytest.mark.parametrize(("setting", "extra"), [(0, 0), (-3, 0), (4, 4), (99, 7), ("bad", 2)])
def test_limit_is_clamped(make, setting, extra):
    plugin = make(days=setting)
    plugin.draw(11)
    plugin.roll()
    assert plugin.days() == [*range(extra + 1), 11]


def test_message_tells_new_pigs_from_repeats():
    text = CatchUpDrawMixin._catch_up_message([(PIGS[0], True), (PIGS[1], False)])
    assert "新猪入圈：P0" in text and "再次相遇：P1" in text


def test_caught_up_days_count_as_draws_but_not_attendance(tmp_path):
    plugin = _Plugin(tmp_path, "auto")
    plugin.draw(9)
    plugin.draw(1, user="other")
    plugin.roll()
    ids = tuple(pig["id"] for pig in PIGS)
    overview = plugin.storage.get_dashboard_overview(
        start_date=_day(13), end_date=_day(0), catalog_ids=ids
    )
    trend = {item["date"]: (item["users"], item["draws"]) for item in overview["trend"]}
    assert trend == {_day(9): (1, 1), _day(2): (0, 1), _day(1): (1, 2), _day(0): (1, 1)}
    insights = plugin.storage.get_dashboard_insights(
        current_start=_day(6), current_end=_day(0), previous_start=_day(13),
        previous_end=_day(7), activity_start=_day(27), catalog_ids=ids,
    )
    assert insights["periods"]["current"]["draws"] == 4
    assert insights["periods"]["current"]["avg_daily_users"] == round(2 / 7, 2)


def test_marker_survives_a_json_round_trip(tmp_path):
    plugin = _Plugin(tmp_path, "auto")
    plugin.draw(9)
    plugin.roll()
    documents = plugin.storage.export_documents()
    day = documents["pig_history.json"]["daily"][_day(1)]
    assert day["groups"] == {CATCH_UP_GROUP: ["u"]}
    assert plugin.storage.verify()["ok"] is True


def test_active_metrics_ignore_players_who_left(make):
    plugin = make(days=0)
    plugin.draw(60, user="gone")
    for offset, pig in enumerate(PIGS[:4], start=3):
        plugin.draw(offset, user="busy", pig=pig)
    plugin.draw(29, user="rare")
    plugin.draw(30, user="just-outside")
    metrics = plugin._build_overview_data()["metrics"]
    assert metrics["active_users"] == 2
    assert metrics["active_average_unlocked"] == 2.5
    assert metrics["active_median_unlocked"] == 2.5
    assert metrics["active_median_unlock_rate"] == 6.25


def test_filled_days_do_not_make_a_player_look_active(make):
    plugin = make()
    plugin.draw(2, user="ghost", group=CATCH_UP_GROUP)
    assert plugin._build_overview_data()["metrics"]["active_users"] == 0


def test_json_mode_saves_the_caught_up_days(tmp_path):
    plugin = _Plugin(tmp_path, "json")
    plugin.draw(9)
    plugin.roll()
    saved = json.loads((tmp_path / "pig_history.json").read_text(encoding="utf-8"))
    assert saved["daily"][_day(1)]["groups"] == {CATCH_UP_GROUP: ["u"]}
    assert saved["users"]["u"]["total_draws"] == 4


def test_json_day_without_a_record_still_counts_as_drawn(tmp_path):
    plugin = _Plugin(tmp_path, "json")
    plugin.draw(5)
    plugin.history["daily"][_day(1)] = {"draws": 1, "users": ["u"]}
    assert plugin.roll() == ["card"]


def test_a_real_visit_under_another_id_beats_the_marker(tmp_path):
    plugin = _Plugin(tmp_path, "json")
    plugin.draw(1, user="u", group=CATCH_UP_GROUP)
    plugin.draw(1, user="legacy-u")
    facts = plugin._dashboard_json_day_facts(_day(1), plugin.history["daily"][_day(1)])
    assert facts["users"] == {"u"}


def test_a_failed_catch_up_keeps_earlier_days_and_todays_draw(tmp_path, monkeypatch):
    plugin = _Plugin(tmp_path, "auto")
    plugin.draw(9)
    create = plugin.storage.create_daily_draw

    def flaky(**kwargs):
        if kwargs["draw_date"] == _day(1):
            raise OSError("disk busy")
        return create(**kwargs)

    monkeypatch.setattr(plugin.storage, "create_daily_draw", flaky)
    sent = plugin.roll()
    assert plugin.days() == [0, 2, 9]
    assert sent[0] == "card" and "补抽 1 次" in sent[1]
