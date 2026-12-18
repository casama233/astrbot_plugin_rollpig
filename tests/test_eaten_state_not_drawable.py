"""``eaten`` is a status card shipped by the resource source, not a pig."""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

from services.catalog_service import CatalogService

ROOT = Path(__file__).resolve().parents[1]
PIG = {"id": "pig-a", "name": "A", "description": "d", "analysis": "a"}
EATEN = {"id": "eaten", "name": "吃掉了", "description": "d", "analysis": "a"}


def _legacy_methods(*names):
    tree = ast.parse((ROOT / "legacy_main.py").read_text(encoding="utf-8"))
    owner = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RollPigPlugin"
    )
    body = [node for node in owner.body if getattr(node, "name", "") in names]
    namespace = {"re": __import__("re"), "Path": Path, "logger": None}
    exec(compile(ast.Module(body=body, type_ignores=[]), "<legacy>", "exec"), namespace)
    return [namespace[name] for name in names]


def _plugin(overrides=()):
    reload_layers, find = _legacy_methods("_reload_catalog_layers", "_find_catalog_pig")
    saved = {}
    plugin = SimpleNamespace(
        catalog_service=CatalogService(),
        felis_direct_enabled=False,
        _bundled_pigs=[PIG, EATEN],
        _load_cloud_pigs=lambda: None,
        _validate_pig_records=list,
        _runtime_document=lambda key, path, default: (
            list(overrides) if key == "catalog_overrides" else default
        ),
        local_overrides_path=None,
        tombstones_path=None,
        catalog_path="catalog",
        save_json=lambda path, data: saved.update({path: list(data)}),
        _thumbnail_cache={},
    )
    reload_layers(plugin)
    return plugin, find, saved


def test_active_pool_excludes_eaten_but_status_card_still_resolves():
    plugin, find, saved = _plugin()
    assert [pig["id"] for pig in plugin.pig_list] == ["pig-a"]
    assert find(plugin, "eaten")["name"] == "吃掉了"
    assert find(plugin, "pig-a")["name"] == "A"
    assert find(plugin, "missing") is None
    # The on-disk cache remains the complete merged source.
    assert [pig["id"] for pig in saved["catalog"]] == ["pig-a", "eaten"]


def test_local_override_of_eaten_changes_the_card_not_the_pool():
    plugin, find, _ = _plugin([{**EATEN, "description": "custom"}])
    assert [pig["id"] for pig in plugin.pig_list] == ["pig-a"]
    assert find(plugin, "eaten")["description"] == "custom"


def test_previously_drawn_eaten_stays_visible_without_counting_as_active():
    catalog = CatalogService.collection_display_catalog(
        [PIG], {"eaten": {"first_unlocked": "2026-12-15", "count": 1}}, {"eaten": EATEN}
    )
    by_id = {pig["id"]: pig for pig in catalog}
    assert by_id["eaten"]["_collection_retired"] is True
    assert "_collection_retired" not in by_id["pig-a"]
