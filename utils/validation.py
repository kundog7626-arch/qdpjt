from __future__ import annotations


def compare_value(design: dict | None, reference: dict | None) -> tuple[str, str]:
    if not design:
        return "누락", "설계서 값 없음"
    if not reference:
        return "확인필요", "규격약호 기준값 없음"
    if "raw" in design and not any(k in design for k in ("min", "max", "value")):
        return ("일치", "문자값 일치") if design.get("raw") == reference.get("raw") else ("불일치", "문자값 상이")
    dmin, dmax = design.get("min"), design.get("max")
    rmin, rmax = reference.get("min"), reference.get("max")
    if "value" in design:
        dmin = dmax = design["value"]
    if "value" in reference:
        rmin = rmax = reference["value"]
    lower_ok = rmin is None or (dmin is not None and dmin >= rmin)
    upper_ok = rmax is None or (dmax is not None and dmax <= rmax)
    return ("일치", "설계 범위가 기준 범위 내") if lower_ok and upper_ok else ("불일치", "설계 범위가 기준을 벗어남")


def compare_requirements(
    design: dict,
    reference: dict,
    term_rows: list[dict] | None = None,
    term_equivalences: dict[str, dict] | None = None,
) -> list[dict]:
    if term_rows:
        from utils.term_mapping import canonicalize_requirements

        design_items = canonicalize_requirements(design, term_rows, term_equivalences)
        reference_items = canonicalize_requirements(reference, term_rows, term_equivalences)
        keys = sorted(set(design_items) | set(reference_items))
        result = []
        for key in keys:
            design_item = design_items.get(key, {})
            reference_item = reference_items.get(key, {})
            design_value = design_item.get("value")
            reference_value = reference_item.get("value")
            status, reason = compare_value(design_value, reference_value)
            canonical = design_item.get("canonical_term") or reference_item.get("canonical_term")
            result.append({
                "항목": canonical or design_item.get("original_key") or reference_item.get("original_key") or key,
                "설계 항목": design_item.get("original_key", ""),
                "규격약호 항목": reference_item.get("original_key", ""),
                "용어 매칭": canonical or "직접 항목명",
                "매칭 방식": design_item.get("match_source") or reference_item.get("match_source") or "직접 항목명",
                "설계값": (design_value or {}).get("raw", ""),
                "기준값": (reference_value or {}).get("raw", ""),
                "결과": status,
                "판정근거": reason,
            })
        return result
    keys = sorted(set(design) | set(reference))
    result = []
    for key in keys:
        status, reason = compare_value(design.get(key), reference.get(key))
        result.append({"항목": key, "설계값": (design.get(key) or {}).get("raw", ""),
                       "기준값": (reference.get(key) or {}).get("raw", ""), "결과": status, "판정근거": reason})
    return result
