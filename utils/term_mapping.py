from __future__ import annotations

import re

from utils.excel_parser import normalize_term


def _key_candidates(key: str) -> dict[str, int]:
    text = str(key or "")
    parts = re.split(r"[.·:/()\[\]{}]+", text)
    candidates = {normalize_term(text): 500}
    meaningful = [part for part in parts if normalize_term(part)]
    for index, part in enumerate(meaningful):
        priority = 4000 if index == len(meaningful) - 1 else 1000
        normalized = normalize_term(part)
        if normalized:
            candidates[normalized] = max(candidates.get(normalized, 0), priority + len(normalized))
        trimmed = re.sub(r"(?:값|시험|성분|함량|특성|물성)$", "", part.strip(), flags=re.I)
        if normalize_term(trimmed):
            key_part = normalize_term(trimmed)
            candidates[key_part] = max(candidates.get(key_part, 0), priority + 500 + len(key_part))
        for token in re.findall(r"[A-Za-z][A-Za-z0-9]*", part):
            token = token.casefold()
            candidates[token] = max(candidates.get(token, 0), priority + 800 + len(token))
    return {candidate: score for candidate, score in candidates.items() if candidate}


def build_term_index(term_rows: list[dict]) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    aliases: dict[str, list[dict]] = {}
    groups = {}
    for row in term_rows:
        alias = row.get("normalized_alias") or normalize_term(row.get("alias", ""))
        if not alias:
            continue
        aliases.setdefault(alias, []).append(row)
        groups.setdefault(row["group_id"], row)
    return aliases, groups


def match_term(key: str, term_rows: list[dict]) -> dict | None:
    aliases, _ = build_term_index(term_rows)
    candidates = _key_candidates(key)
    scored = []
    for candidate, priority in candidates.items():
        for row in aliases.get(candidate, []):
            scored.append((priority, row))
    normalized_key = normalize_term(key)
    for alias, rows in aliases.items():
        if len(alias) >= 3 and alias in normalized_key:
            for row in rows:
                scored.append((len(alias), row))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def property_symbol(key: str) -> str:
    """Return the leaf property symbol without section names or a trailing 값 label."""
    leaf = re.split(r"[.·:/]+", str(key or ""))[-1]
    leaf = re.sub(r"값$", "", leaf.strip(), flags=re.I)
    tokens = re.findall(r"[A-Za-z]+\d*(?:\.\d+)?", leaf)
    return normalize_term(tokens[0] if tokens else leaf)


def canonicalize_requirements(
    requirements: dict,
    term_rows: list[dict],
    equivalences: dict[str, dict] | None = None,
) -> dict:
    canonical = {}
    for original_key, value in requirements.items():
        equivalence = (equivalences or {}).get(original_key)
        match = match_term(original_key, term_rows)
        if equivalence:
            canonical_key = f"llm:{equivalence['match_id']}"
        elif match:
            canonical_key = f"term:{match['group_id']}"
        else:
            canonical_key = f"symbol:{property_symbol(original_key)}"
        candidate = {
            "original_key": original_key,
            "canonical_term": equivalence.get("canonical_term", "") if equivalence else (match.get("canonical_term", "") if match else ""),
            "group_id": equivalence.get("match_id", "") if equivalence else (match.get("group_id", "") if match else ""),
            "match_source": "LLM" if equivalence else ("철강용어 사전" if match else "동일 기호"),
            "value": value,
        }
        existing = canonical.get(canonical_key)
        if not existing or len(original_key) < len(existing["original_key"]):
            canonical[canonical_key] = candidate
    return canonical
