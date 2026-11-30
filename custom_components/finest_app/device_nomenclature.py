"""Registry-derived device nomenclature stripping (mirrors app resolver)."""

from __future__ import annotations

import re


def _normalize_spaces(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def _tokens(value: str) -> list[str]:
    return [token for token in _normalize_spaces(value).split(" ") if token]


def _strip_leading_area(value: str, area_candidates: list[str] | tuple[str, ...]) -> str:
    text = value.strip()
    lower = text.lower()
    for raw_area in area_candidates:
        area = raw_area.strip()
        if not area:
            continue
        folded_area = area.lower()
        if lower == folded_area:
            return ""
        if not lower.startswith(f"{folded_area} "):
            continue
        return text[len(area) :].strip()
    return text


def _looks_like_compact_qualifier(token: str) -> bool:
    value = token.strip()
    return bool(re.match(r"^(?:[a-z]\d*|\d+)$", value, flags=re.IGNORECASE))


def device_nomenclature_prefix_from_registry_row(
    *,
    device_registry_row: dict,
    area_candidates: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Pure registry-row variant used by tests and catalog meta builders."""
    areas = list(area_candidates or [])
    user_name = str(device_registry_row.get("name_by_user") or "").strip()
    original_name = str(device_registry_row.get("name") or "").strip()
    current_name = user_name if user_name else original_name
    if not current_name:
        return None

    current = _strip_leading_area(current_name, areas)
    if not current:
        return None

    if not user_name or not original_name:
        return current

    original = _strip_leading_area(original_name, areas)
    current_tokens = _tokens(current)
    original_tokens = _tokens(original)
    shared: list[str] = []
    count = min(len(current_tokens), len(original_tokens))
    for i in range(count):
        if current_tokens[i].lower() != original_tokens[i].lower():
            break
        shared.append(current_tokens[i])

    if shared:
        return " ".join(shared)

    if len(current_tokens) >= 2 and _looks_like_compact_qualifier(current_tokens[-1]):
        return " ".join(current_tokens[:-1])

    return current


def entity_registry_original_role_name(entity_registry_row: dict | None) -> str | None:
    if not entity_registry_row:
        return None
    original = str(entity_registry_row.get("original_name") or "").strip()
    if original:
        return original
    name = str(entity_registry_row.get("name") or "").strip()
    return name or None
