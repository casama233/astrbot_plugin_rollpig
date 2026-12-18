from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HELPER_FILES = (
    "legacy_main.py",
    "daily_report_feature.py",
    "ex_variant_feature.py",
    "roast_reservation_feature.py",
    "oven_refill_feature.py",
    "reservation_firewood_feature.py",
    "help_feature.py",
    "random_roast_feature.py",
    "permanent_collection_feature.py",
)
REPORT_ADAPTERS = {
    "pigsty_daily_report_status",
    "pigsty_daily_report_enable",
    "pigsty_daily_report_disable",
}
COMPAT_ADAPTERS = {"oven_refill_support_compat"}


def _source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _command_functions(source: str) -> list[ast.AsyncFunctionDef]:
    tree = ast.parse(source)
    result: list[ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for decorator in node.decorator_list:
            func = decorator.func if isinstance(decorator, ast.Call) else decorator
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "command"
                and isinstance(func.value, ast.Name)
                and func.value.id == "filter"
            ):
                result.append(node)
                break
    return result


def _async_functions(source: str) -> dict[str, ast.AsyncFunctionDef]:
    tree = ast.parse(source)
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
    }


def test_only_rich_daily_report_is_registered():
    rich = _source("daily_report_feature.py")
    main = _source("main.py")
    assert "async def pigsty_daily_report" in rich
    commands = {node.name: node for node in _command_functions(main)}
    assert "pigsty_daily_report" in commands
    assert REPORT_ADAPTERS.issubset(commands)
    decorators = [ast.unparse(dec) for dec in commands["pigsty_daily_report"].decorator_list]
    assert any("猪圈日报" in decorator for decorator in decorators)


def test_all_business_command_implementations_claim_the_event():
    main = _source("main.py")
    command_names = {node.name for node in _command_functions(main)}
    business_names = command_names - REPORT_ADAPTERS - COMPAT_ADAPTERS
    assert business_names

    implementations: dict[str, tuple[str, ast.AsyncFunctionDef]] = {}
    for filename in HELPER_FILES:
        source = _source(filename)
        for name, node in _async_functions(source).items():
            if name in business_names:
                implementations[name] = (source, node)

    assert set(implementations) == business_names
    missing = []
    for name, (source, node) in implementations.items():
        segment = ast.get_source_segment(source, node) or ""
        if "self._claim_command_event(event)" not in segment:
            missing.append(name)
    assert missing == []


def test_compact_report_adapters_reuse_claimed_report_implementation():
    main = _source("main.py")
    commands = {node.name: node for node in _command_functions(main)}
    for name in REPORT_ADAPTERS:
        segment = ast.get_source_segment(main, commands[name]) or ""
        assert "super().pigsty_daily_report(event" in segment
        assert "_claim_command_event" not in segment
        assert "event.send" not in segment

    report = _async_functions(_source("daily_report_feature.py"))["pigsty_daily_report"]
    report_segment = ast.get_source_segment(_source("daily_report_feature.py"), report) or ""
    assert "self._claim_command_event(event)" in report_segment


def test_refill_compat_adapter_reuses_claimed_refill_implementation():
    main = _source("main.py")
    commands = {node.name: node for node in _command_functions(main)}
    segment = ast.get_source_segment(main, commands["oven_refill_support_compat"]) or ""
    assert "super().oven_refill_support(event)" in segment
    assert "_claim_command_event" not in segment
    refill = _async_functions(_source("oven_refill_feature.py"))["oven_refill_support"]
    refill_segment = ast.get_source_segment(_source("oven_refill_feature.py"), refill) or ""
    assert "self._claim_command_event(event)" in refill_segment


def test_traditional_font_prefers_packaged_cjk_face():
    main = _source("main.py")
    marker = "def _init_traditional_font(self):"
    assert marker in main
    section = main[main.index(marker):]
    assert 'self.font_dir / "荆南麦圆体.otf"' in section
    assert section.index("荆南麦圆体.otf") < section.index("HanyiYongZiXiaoXiongMaoFan.ttf")


def test_missing_pighub_image_has_safe_self_heal_path():
    legacy = _source("legacy_main.py")
    assert "async def _repair_missing_pig_image" in legacy
    assert 'pig_data.get("source_url")' in legacy
    assert "self._validate_pighub_image_url(source_url)" in legacy
    assert "await self._download_pighub_image(source_url)" in legacy
    assert "await asyncio.to_thread(self._write_custom_image, pig_id, normalized)" in legacy
    send = legacy[legacy.index("async def send_rendered_pig"):]
    assert "await self._repair_missing_pig_image(pig_data)" in send[:1000]


def test_corrupt_versioned_cloud_cache_is_repaired_early():
    legacy = _source("legacy_main.py")
    assert "def _cloud_cache_needs_repair" in legacy
    assert "self._load_cloud_pigs() is None" in legacy
    sync_loop = _source("resource_failover_feature.py")
    assert "self._initial_resource_sync_delay_seconds(damaged_cache=damaged_cache)" in sync_loop
    assert "await self.sync_cloud_resources(force=True)" in sync_loop
