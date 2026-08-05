from __future__ import annotations

import json
import re

from utils.validation import compare_requirements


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


def find_matches(spec_rows: list[dict], standard_no: str, grade: str) -> list[dict]:
    number = _number_key(standard_no)
    grade_u = grade.upper().replace(" ", "")
    matches = []
    for row in spec_rows:
        haystack = f"{row.get('code', '')} {row.get('standard_name', '')}".upper().replace(" ", "")
        if grade_u in haystack and (not number or number in haystack):
            matches.append(row)
    return matches


def compare_grade_to_codes(standard_no: str, grade: str, grade_data: dict, spec_rows: list[dict]) -> list[dict]:
    extracted = flatten_grade(grade_data)
    results = []
    for row in find_matches(spec_rows, standard_no, grade):
        stored = json.loads(row.get("properties_json") or "{}")
        details = compare_requirements(extracted, stored) if stored else []
        same = bool(extracted) and bool(stored) and not any(d["결과"] != "일치" for d in details)
        results.append({
            "id": row["id"], "grade": grade, "code": row["code"], "standard_name": row["standard_name"],
            "product_type": row.get("product_type", ""),
            "agency": row["agency"], "status": "검토완료" if same else "검토필요",
            "reason": "모든 추출 항목이 기존 값과 일치" if same else ("기존 상세 기준값 없음" if not stored else "추출값과 기존 값 차이"),
            "details": details, "extracted": extracted,
        })
    return results
