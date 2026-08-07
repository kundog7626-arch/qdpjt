from __future__ import annotations

import json
import re

from utils.validation import compare_requirements

COATING_TO_PRODUCT_TYPE = {
    "Z": "FG",
    "ZF": "FA",
    "ZM": "HA",
    "AZ": "HE",
}


def flatten_grade(grade_data: dict) -> dict:
    """Flatten a Grade without importing newly-added helpers from cached modules."""
    out = {}
    for category in ("성분", "기계적 특성"):
        for name, value in grade_data.get(category, {}).items():
            out[f"{category}.{name}"] = value
    return out


def _number_key(standard_no: str) -> str:
    nums = re.findall(r"\d{3,6}", standard_no)
    return nums[0] if nums else ""


def _coatings(grade_data: dict) -> list[str]:
    values = grade_data.get("coatings", []) if isinstance(grade_data, dict) else []
    if isinstance(values, str):
        values = re.findall(r"(?:ZF|ZM|ZA|AZ|AS|Z)", values.upper())
    return list(dict.fromkeys(str(value).upper().replace("+", "").strip() for value in values if str(value).strip()))


def mapped_product_types(grade_data: dict) -> list[str]:
    """Map PDF coating symbols to the 품종 values used by 규격약호."""
    return list(dict.fromkeys(
        COATING_TO_PRODUCT_TYPE[coating]
        for coating in _coatings(grade_data)
        if coating in COATING_TO_PRODUCT_TYPE
    ))


def _grade_data_for_product_type(grade_data: dict, product_type: str) -> dict:
    """Use coating-specific row values when the PDF has repeated grades by coating."""
    wanted = next((coating for coating, mapped in COATING_TO_PRODUCT_TYPE.items() if mapped == str(product_type).upper()), "")
    variants = grade_data.get("coating_variants", {}) if isinstance(grade_data, dict) else {}
    candidates = []
    for variant in variants.values() if isinstance(variants, dict) else []:
        if wanted and wanted in [str(value).upper().replace("+", "") for value in variant.get("coatings", [])]:
            candidates.append(variant)
    selected = min(candidates, key=lambda item: len(item.get("coatings", [])), default=None)
    if not selected:
        return grade_data
    merged = dict(grade_data)
    for category in ("성분", "기계적 특성"):
        values = dict(grade_data.get(category, {}))
        values.update(selected.get(category, {}))
        merged[category] = values
    return merged


def find_matches(
    spec_rows: list[dict],
    standard_no: str,
    grade: str,
    product_types: list[str] | None = None,
) -> list[dict]:
    number = _number_key(standard_no)
    grade_u = grade.upper().replace(" ", "")
    matches = []
    for row in spec_rows:
        haystack = f"{row.get('code', '')} {row.get('standard_name', '')}".upper().replace(" ", "")
        if grade_u in haystack and (not number or number in haystack):
            matches.append(row)
    if product_types:
        allowed = {str(value).upper().replace(" ", "") for value in product_types}
        matches = [row for row in matches if str(row.get("product_type", "")).upper().replace(" ", "") in allowed]
    return matches


def compare_grade_to_codes(standard_no: str, grade: str, grade_data: dict, spec_rows: list[dict]) -> list[dict]:
    coatings = _coatings(grade_data)
    product_types = mapped_product_types(grade_data)
    results = []
    for row in find_matches(spec_rows, standard_no, grade, product_types):
        row_grade_data = _grade_data_for_product_type(grade_data, row.get("product_type", ""))
        extracted = flatten_grade(row_grade_data)
        stored = json.loads(row.get("properties_json") or "{}")
        details = compare_requirements(extracted, stored) if stored else []
        same = bool(extracted) and bool(stored) and not any(d["결과"] != "일치" for d in details)
        results.append({
            "id": row["id"], "grade": grade, "code": row["code"], "standard_name": row["standard_name"],
            "product_type": row.get("product_type", ""),
            "coatings": coatings,
            "mapped_product_types": product_types,
            "agency": row["agency"], "status": "검토완료" if same else "검토필요",
            "reason": "모든 추출 항목이 기존 값과 일치" if same else ("기존 상세 기준값 없음" if not stored else "추출값과 기존 값 차이"),
            "details": details, "extracted": extracted,
        })
    return results
