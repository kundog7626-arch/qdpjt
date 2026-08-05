from __future__ import annotations

import hashlib
import json
import os
import re

import requests
from dotenv import load_dotenv

from utils.term_mapping import canonicalize_requirements, property_symbol

MODEL = os.getenv("OPENAI_TERM_MODEL", "gpt-4.1-mini")
MIN_CONFIDENCE = 0.97

PROMPT = """You are a conservative steel-materials terminology reviewer.
Match only terms that denote the same measurable material property. Do not match merely related concepts.
Preserve subscripts, direction designations, test conditions, units, and specimen definitions. Reject if any conflict exists.
Examples: R90 and r90 are identical by case. A generic n-value and n90 may match only when the surrounding names contain no conflicting direction and both mean strain-hardening exponent. YP and TS never match.
Return JSON only:
{"matches":[{"design_key":"exact input","reference_key":"exact input","same_concept":true,"canonical_term":"short name","confidence":0.99,"basis":"same_standard_symbol","reason":"specific technical reason"}]}
Allowed basis values: same_standard_symbol, same_property_definition, case_or_direction_notation.
Omit uncertain pairs. Each key may appear in at most one match.
"""


def _api_key() -> str:
    load_dotenv()
    return os.getenv("OPENAI_API_KEY", "").strip()


def _base_symbol(key: str) -> str:
    symbol = property_symbol(key)
    match = re.match(r"([a-z]+)", symbol)
    return match.group(1) if match else symbol


def _unmatched_keys(design: dict, reference: dict, term_rows: list[dict]) -> tuple[list[str], list[str]]:
    design_items = canonicalize_requirements(design, term_rows)
    reference_items = canonicalize_requirements(reference, term_rows)
    design_only = set(design_items) - set(reference_items)
    reference_only = set(reference_items) - set(design_items)
    return (
        [design_items[key]["original_key"] for key in sorted(design_only)],
        [reference_items[key]["original_key"] for key in sorted(reference_only)],
    )


def resolve_llm_equivalences(design: dict, reference: dict, term_rows: list[dict], model: str = MODEL) -> dict:
    design_keys, reference_keys = _unmatched_keys(design, reference, term_rows)
    if not design_keys or not reference_keys:
        return {"equivalences": {}, "matches": [], "warning": ""}
    key = _api_key()
    if not key:
        return {"equivalences": {}, "matches": [], "warning": "OPENAI_API_KEY가 없어 LLM 용어 검증을 건너뛰었습니다."}
    try:
        response = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": (
                    f"{PROMPT}\nDesign keys: {json.dumps(design_keys, ensure_ascii=False)}"
                    f"\nReference keys: {json.dumps(reference_keys, ensure_ascii=False)}"
                )}],
            },
            timeout=90,
        )
        response.raise_for_status()
        payload = json.loads(response.json()["choices"][0]["message"]["content"])
    except (requests.RequestException, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return {"equivalences": {}, "matches": [], "warning": f"LLM 용어 검증 실패: {str(exc)[:200]}"}

    allowed_design, allowed_reference = set(design_keys), set(reference_keys)
    used_design, used_reference, accepted = set(), set(), []
    allowed_basis = {"same_standard_symbol", "same_property_definition", "case_or_direction_notation"}
    for candidate in payload.get("matches", []):
        if not isinstance(candidate, dict):
            continue
        design_key, reference_key = candidate.get("design_key"), candidate.get("reference_key")
        confidence = float(candidate.get("confidence", 0) or 0)
        reason = str(candidate.get("reason", "")).strip()
        if (
            design_key not in allowed_design or reference_key not in allowed_reference
            or design_key in used_design or reference_key in used_reference
            or candidate.get("same_concept") is not True
            or confidence < MIN_CONFIDENCE
            or candidate.get("basis") not in allowed_basis
            or len(reason) < 12
            or _base_symbol(design_key) != _base_symbol(reference_key)
        ):
            continue
        match_id = hashlib.sha256(f"{design_key}\0{reference_key}".encode("utf-8")).hexdigest()[:16]
        accepted_match = {
            "match_id": match_id,
            "design_key": design_key,
            "reference_key": reference_key,
            "canonical_term": str(candidate.get("canonical_term") or property_symbol(reference_key)),
            "confidence": confidence,
            "basis": candidate["basis"],
            "reason": reason,
            "model": model,
        }
        accepted.append(accepted_match)
        used_design.add(design_key)
        used_reference.add(reference_key)
    equivalences = {}
    for match in accepted:
        shared = {"match_id": match["match_id"], "canonical_term": match["canonical_term"]}
        equivalences[match["design_key"]] = shared
        equivalences[match["reference_key"]] = shared
    return {"equivalences": equivalences, "matches": accepted, "warning": ""}
