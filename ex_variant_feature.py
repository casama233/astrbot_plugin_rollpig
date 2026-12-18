from __future__ import annotations

import json
from pathlib import Path

from astrbot.api import logger

try:
    from .bundled_ex_copy import load_bundled_ex_copy
    from .ex_variants import (
        build_effective_ex_variants,
        resolve_ex_variant,
        validate_ex_variants,
    )
    from .felis_ex_copy import load_felis_direct_ex_copy
    from .gameplay_events import EVENT_EX_LEVEL_UP
except ImportError:  # pragma: no cover - direct module loading compatibility
    from bundled_ex_copy import load_bundled_ex_copy
    from ex_variants import (
        build_effective_ex_variants,
        resolve_ex_variant,
        validate_ex_variants,
    )
    from felis_ex_copy import load_felis_direct_ex_copy
    from gameplay_events import EVENT_EX_LEVEL_UP


class ExVariantMixin:
    """Render collection-owned pigs with sparse EX Lv.1-5 resource variants.

    The mixin deliberately does not change draw IDs, rarity, pity, roast rules or
    permanent collection data. EX growth remains derived from the existing
    ``count`` field; variants are a presentation layer over that stable state.
    """

    def __init__(self, context, config):
        self._ex_variants: dict[str, dict[int, dict[str, str]]] = {}
        self._ex_variant_image_root: Path | None = None
        self._ex_variant_source = "none"
        super().__init__(context, config)
        self._reload_ex_variants()

    def _reload_catalog_layers(self):
        result = super()._reload_catalog_layers()
        if hasattr(self, "res_dir") and hasattr(self, "resource_active_dir"):
            self._reload_ex_variants()
        return result

    def _read_bundled_curated_packs(
        self,
        pig_ids: set[str],
        *,
        image_extensions: set[str],
    ) -> dict[str, dict[int, dict[str, str]]]:
        """Load curated authoring packs that apply to the bundled catalog.

        The packs also contain the frozen compatibility-floor pigs that only
        exist after Resource Source merging. Those IDs are intentionally ignored
        by a standalone bundled install and validated in full by release CI.
        """
        root = self.res_dir / "ex_curated"
        if not root.is_dir():
            return {}
        merged: dict[str, dict[int, dict[str, str]]] = {}
        for pack in sorted(root.glob("*.json")):
            payload = json.loads(pack.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError(f'EX 精品图鉴包的顶层结构必须是对象格式：{pack.name}')
            raw_pigs = payload.get("pigs", {})
            if not isinstance(raw_pigs, dict):
                raise ValueError(f'EX 精品图鉴包里的 pigs 字段必须是对象格式：{pack.name}')
            filtered = {
                "schema_version": payload.get("schema_version", 1),
                "pigs": {
                    str(pig_id): levels
                    for pig_id, levels in raw_pigs.items()
                    if str(pig_id) in pig_ids
                },
            }
            if not filtered["pigs"]:
                continue
            variants = validate_ex_variants(
                filtered,
                pig_ids,
                image_extensions=image_extensions,
            )
            duplicates = set(merged).intersection(variants)
            if duplicates:
                raise ValueError(
                    f"EX 精品图鉴包里塞进了重复的小猪：{', '.join(sorted(duplicates))}"
                )
            merged.update(variants)
        return merged

    def _read_bundled_ex_copy(
        self,
        pig_ids: set[str],
        *,
        image_extensions: set[str],
    ) -> dict[str, dict[int, dict[str, str]]]:
        """Load project-owned text for IDs rooted in the bundled base catalog."""
        try:
            raw = json.loads((self.res_dir / "pig.json").read_text(encoding="utf-8-sig"))
            bundled_ids = {
                str(item.get("id") or "")
                for item in raw
                if isinstance(item, dict) and str(item.get("id") or "")
            }
            return load_bundled_ex_copy(
                self.res_dir,
                pig_ids,
                bundled_ids,
                image_extensions=image_extensions,
            )
        except Exception as exc:
            logger.warning(
                f"Bundled EX 手写文案层无效，继续使用 deterministic baseline：{exc}"
            )
            return {}

    def _read_felis_direct_ex_copy(
        self,
        pig_ids: set[str],
        *,
        image_extensions: set[str],
    ) -> dict[str, dict[int, dict[str, str]]]:
        """Load the repository-owned text layer without crossing Felis EX boundaries."""
        allowed_ids = set(getattr(self, "FELIS_DIRECT_IDS", ()) or ())
        if not allowed_ids:
            return {}
        try:
            return load_felis_direct_ex_copy(
                self.res_dir,
                pig_ids,
                allowed_ids,
                image_extensions=image_extensions,
            )
        except Exception as exc:
            logger.warning(f"Felis EX 原创文案层无效，继续使用既有 EX 基线：{exc}")
            return {}

    def _ex_source_pigs(self) -> list[dict]:
        """Every record an EX source may target, including state cards.

        The resource source ships variants for ``eaten``. Validating against the
        drawable list alone would reject that source and drop it for every pig.
        """
        return [
            item
            for name in ("pig_list", "system_pigs")
            for item in getattr(self, name, None) or []
            if isinstance(item, dict)
        ]

    def _read_ex_variant_source(
        self, path: Path, image_root: Path, source: str
    ) -> tuple[dict[str, dict[int, dict[str, str]]], Path, str]:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        pigs = self._ex_source_pigs()
        pig_ids = {str(item.get("id") or "") for item in pigs}
        image_extensions = set(getattr(self, "IMAGE_EXTENSIONS", ("png",)))
        variants = validate_ex_variants(
            payload,
            pig_ids,
            image_extensions=image_extensions,
        )
        if source == "bundled":
            curated = self._read_bundled_curated_packs(
                pig_ids,
                image_extensions=image_extensions,
            )
            duplicates = set(variants).intersection(curated)
            if duplicates:
                raise ValueError(
                    'pig_ex_variants.json 和 EX 精品图鉴包里出现了重复的小猪：'
                    + ", ".join(sorted(duplicates))
                )
            variants.update(curated)

        # Project-owned bundled-lineage copy is deliberately separate from the
        # quarantined historical authored EX packs. It only targets IDs that are
        # also present in the audited bundled base catalog and never carries images.
        bundled_copy = self._read_bundled_ex_copy(
            pig_ids,
            image_extensions=image_extensions,
        )
        if bundled_copy:
            variants.update(bundled_copy)

        # Felis direct resources deliberately never supply EX/variant payloads.
        # The repository-owned text-only layer is applied last so these audited
        # 34 IDs can never inherit a remote or bundled-lineage EX image/copy.
        felis_copy = self._read_felis_direct_ex_copy(
            pig_ids,
            image_extensions=image_extensions,
        )
        if felis_copy:
            variants.update(felis_copy)

        for pig_id, levels in variants.items():
            for level, item in levels.items():
                image = str(item.get("image") or "")
                if image and not (image_root / image).is_file():
                    raise ValueError(
                        f'{source} 的 EX 差分立绘缺图了：{pig_id} EX Lv.{level} -> {image}'
                    )
        # Explicit authored resources stay authoring layers. The deterministic
        # baseline remains underneath as the safety net for as-yet-unwritten,
        # future-cloud or administrator-local content.
        effective = build_effective_ex_variants(pigs, variants)
        return effective, image_root, source

    def _reload_ex_variants(self) -> None:
        """Prefer the active cloud snapshot, falling back to bundled variants."""
        candidates = (
            (
                self.resource_active_dir / "pig_ex_variants.json",
                self.resource_active_dir / "ex_variants",
                "cloud",
            ),
            (
                self.res_dir / "pig_ex_variants.json",
                self.res_dir / "ex_variants",
                "bundled",
            ),
        )
        for path, image_root, source in candidates:
            if not path.is_file():
                continue
            try:
                variants, root, resolved_source = self._read_ex_variant_source(
                    path, image_root, source
                )
            except Exception as exc:
                logger.warning(f"{source} EX 差分资源无效，已跳过：{exc}")
                continue
            self._ex_variants = variants
            self._ex_variant_image_root = root
            self._ex_variant_source = resolved_source
            logger.info(
                f"已加载 {resolved_source} EX 差分：{len(variants)} 只小猪（含项目自有手写文案层）"
            )
            return

        pigs = self._ex_source_pigs()
        pig_ids = {str(item.get("id") or "") for item in pigs}
        image_extensions = set(getattr(self, "IMAGE_EXTENSIONS", ("png",)))
        bundled_copy = self._read_bundled_ex_copy(
            pig_ids,
            image_extensions=image_extensions,
        )
        felis_copy = self._read_felis_direct_ex_copy(
            pig_ids,
            image_extensions=image_extensions,
        )
        project_copy = dict(bundled_copy)
        project_copy.update(felis_copy)
        self._ex_variants = build_effective_ex_variants(pigs, project_copy)
        self._ex_variant_image_root = None
        self._ex_variant_source = "baseline"
        logger.info(
            f"已加载 EX 五级安全基线：{len(self._ex_variants)} 只小猪；"
            f"其中 {len(bundled_copy)} 只使用 bundled-lineage 手写文案，"
            f"{len(felis_copy)} 只使用 Felis 隔离原创文案"
        )

    def _has_local_pig_override(self, pig_id: str) -> bool:
        """Remote/bundled variants never override an administrator's local pig."""
        try:
            overrides = self._runtime_document(
                "catalog_overrides", self.local_overrides_path, []
            )
        except Exception:
            return False
        return any(
            isinstance(item, dict) and str(item.get("id") or "") == str(pig_id)
            for item in (overrides if isinstance(overrides, list) else [])
        )

    def _ex_level_for_user(self, user_id: str, pig_id: str) -> int:
        user = self._get_user_collection(str(user_id))
        pigs = user.get("pigs", {}) if isinstance(user, dict) else {}
        record = pigs.get(str(pig_id), {}) if isinstance(pigs, dict) else {}
        try:
            return max(0, int(record.get("count", 0) or 0) - 1)
        except (TypeError, ValueError, AttributeError):
            return 0

    def _decorate_ex_variant(self, pig: dict | None, user_id: str) -> dict | None:
        if not isinstance(pig, dict):
            return pig
        pig_id = str(pig.get("id") or "")
        if not pig_id or pig_id == "eaten":
            return dict(pig)
        extra_ex = int(pig.get("_extra_ex", 0))
        ex_level = max(0, self._ex_level_for_user(user_id, pig_id) + extra_ex)
        if self._has_local_pig_override(pig_id):
            result = dict(pig)
            result["_ex_level"] = ex_level
            return result
        if extra_ex < 0 and pig.get("_ex_variant_level", 0) > ex_level:
            # A previously displayed variant may carry prose from a higher level.
            snapshots = getattr(self, "history", {}).get("pig_snapshots", {})
            base = self._find_catalog_pig(pig_id) or snapshots.get(pig_id)
            if base:
                pig = dict(pig)
                for key in ("description", "analysis", "_ex_variant_level", "_ex_image"):
                    pig.pop(key, None)
                pig.update({key: base[key] for key in ("description", "analysis") if key in base})
        return resolve_ex_variant(pig, self._ex_variants, ex_level)

    def _ex_variant_image_path(self, pig_id: str, ex_level: int) -> Path | None:
        root = self._ex_variant_image_root
        if not root or ex_level <= 0 or self._has_local_pig_override(pig_id):
            return None
        base = self._find_catalog_pig(str(pig_id))
        if not base:
            return None
        resolved = resolve_ex_variant(base, self._ex_variants, ex_level)
        image = str((resolved or {}).get("_ex_image") or "")
        if not image:
            return None
        path = root / image
        return path if path.is_file() else None

    def _get_daily_pig(self, user_id, date_value):
        return self._decorate_ex_variant(
            super()._get_daily_pig(user_id, date_value), str(user_id)
        )

    def _get_weekly_pig(self, user_id, date_value):
        pig, eaten = super()._get_weekly_pig(user_id, date_value)
        return self._decorate_ex_variant(pig, str(user_id)), eaten

    @staticmethod
    def _ex_level_up_notice(ex_level: int) -> str:
        return (
            f'✨ 第 {ex_level + 1} 次重逢 · EX Lv.{ex_level - 1} → Lv.{ex_level}'
        )

    def _maybe_record_ex_level_event(
        self, event, pig: dict | None, user_id: str, fallback_title: str
    ) -> str:
        """Claim today's duplicate growth and return its one-time notice."""
        target_user_id = str(user_id or "")
        if (
            fallback_title != "今日小猪"
            or not target_user_id
            or not isinstance(pig, dict)
        ):
            return ""
        try:
            sender_id = str(self._event_sender_id(event))
            group_id = str(self._event_group_id(event) or "")
        except Exception:
            return ""
        if sender_id != target_user_id:
            return ""
        pig_id = str(pig.get("id") or "")
        if not pig_id:
            return ""
        ex_level = self._ex_level_for_user(target_user_id, pig_id)
        if ex_level <= 0:
            return ""
        today = self._today().isoformat()
        user = self._get_user_collection(target_user_id)
        pigs = user.get("pigs", {}) if isinstance(user, dict) else {}
        record = pigs.get(pig_id, {}) if isinstance(pigs, dict) else {}
        if str(record.get("last_drawn") or "") != today:
            return ""
        writer = getattr(self, "_record_gameplay_event", None)
        if not callable(writer):
            return ""
        event_scope = group_id or f"private:{target_user_id}"
        try:
            created = bool(
                writer(
                    event_scope,
                    EVENT_EX_LEVEL_UP,
                    actor_id=target_user_id,
                    pig_id=pig_id,
                    metadata={"from": ex_level - 1, "to": ex_level},
                    draw_date=today,
                    event_id=f"ex:{today}:{target_user_id}:{pig_id}:{ex_level}",
                    dedupe_across_scopes=True,
                )
            )
        except Exception as exc:
            logger.warning(f"EX 升级事件记录失败，已跳过一次性提示：{exc}")
            return ""
        if not created:
            return ""
        return self._ex_level_up_notice(ex_level)

    async def send_rendered_pig(
        self,
        event,
        pig_data: dict,
        user_id: str,
        intro: str = '今天的本命猪猪已就位：',
        fallback_title: str = "今日小猪",
    ):
        # Tomorrow is a preview rather than an owned draw; do not leak collection
        # growth into the future prediction card.
        display = (
            dict(pig_data)
            if fallback_title == "明日小猪预测"
            else self._decorate_ex_variant(pig_data, str(user_id)) or dict(pig_data)
        )
        level_up_notice = self._maybe_record_ex_level_event(
            event, display, str(user_id), fallback_title
        )
        if level_up_notice:
            intro = f"{intro}\n{level_up_notice}" if intro else level_up_notice
        return await super().send_rendered_pig(
            event,
            display,
            user_id,
            intro=intro,
            fallback_title=fallback_title,
        )

    def render_roast_image(
        self,
        pig: dict,
        user_id: str,
        ai_copy: str | None = None,
        local_copy: dict[str, str] | None = None,
    ) -> Path:
        display = self._decorate_ex_variant(pig, str(user_id)) or dict(pig)
        return super().render_roast_image(display, user_id, ai_copy, local_copy)
