from __future__ import annotations

import base64
import io
import json
import os
import re
from typing import Callable

import pypdfium2 as pdfium
import pdfplumber
import requests
from dotenv import load_dotenv

from utils.excel_parser import parse_range
from utils.pdf_parser import (
    ALL_PROPERTIES,
    DIRECTION_KEY,
    GRADE_HEADER_RE,
    _chemical_name,
    _grade_name,
    any_grade_name,
    apply_test_direction,
    expand_conditions,
    extract_pdf,
    normalize_condition,
)

CHEMISTRY_KEY = "성분"
MECHANICAL_KEY = "기계적 특성"
EVIDENCE_KEY = "근거"
VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "gpt-4.1-mini")

VISION_PROMPT = """You extract steel-standard requirement tables from one PDF page image.
The page may be in Korean, Japanese or English. The grade column is labelled differently by each
body: "Grade", "Steel grade", "Designation", "Symbol", "종류의 기호", "종류 및 기호", "기호",
"강종", "種類の記号". Treat that column as the grade and return its code verbatim
(for example SN275A, SPHC, SM490B, S355J2, DX51D) in the `grade` field.
Return JSON only. Never infer a value that is not visibly present in a grade row or a vertically merged cell that applies to it.
Ignore footnote letters attached to grades, headers, and numbers. Convert decimal commas to decimal points.
Always include `raw`: the cell text exactly as printed, including any min/max/≥/≤ wording.
For max-only values return min=0 and max=value. For min-only values return min=value and max=null.
Never repeat a minimum into the max field: if the cell states only a lower bound, max MUST be null.
For ranges return both endpoints. Do not return coating mass tables, tolerances, examples, change logs, or prose references.
Resolve every footnote that changes a requirement instead of quoting it: express it as `conditions`
entries on the affected property, each with an explicit `condition` such as "t < 0.7 mm" and the
resulting `min`/`max`/`raw` after the footnote is applied. Do not return footnote prose as a value.
Also return the row's coating symbols in a `coatings` array such as ["Z", "ZF", "ZA", "ZM", "AZ", "AS"].
If the page states the tensile test-piece orientation, return `test_direction` as "L" for longitudinal
or parallel to rolling and "C" for transverse to rolling, with the sentence in `test_direction_evidence`.
If a table gives the orientation per grade (a 시험편/direction column), also return `test_direction`
inside that grade object; a per-grade value overrides the page-level one.
Use normalized property names such as C, Si, Mn, P, S, Altotal, Nb, Ti, Cr + Mo, Nb + Ti,
YP (Proof/Yield strength), TS (Tensile strength), EL (Elongation), r90 (Plastic strain ratio),
n90 (Strain hardening), and BH2 (Bake hardening).
Schema:
{"test_direction":"C","test_direction_evidence":"...","grades":[{"grade":"DX51D","coatings":["Z","ZF"],"chemistry":{"C":{"min":0,"max":0.18,"raw":"0.18 max"}},"mechanical":{"TS (Tensile strength)":{"min":270,"max":500,"raw":"270-500"},"EL (Elongation)":{"min":22,"max":null,"raw":"22 min","conditions":[{"condition":"t < 0.70 mm","min":20,"max":null,"raw":"20 min"},{"condition":"0.70 mm <= t < 1.00 mm","min":22,"max":null,"raw":"22 min"}]}}}]}
If there is no chemical-composition or mechanical-properties grade table, return {"grades":[]}.
"""


def _api_key() -> str:
    load_dotenv()
    return os.getenv("OPENAI_API_KEY", "").strip()


# Requirement tables are titled in the standard's own language, so an English-only test
# silently skipped every KS/JIS document and no page was ever sent for image analysis.
REQUIREMENT_HEADER_RE = re.compile(
    r"chemical\s+composition|mechanical\s+propert|tensile\s+strength|yield\s+(?:point|strength)|elongation"
    r"|impact\s+test|absorbed\s+energy|charpy"
    r"|화학\s*성분|기계적\s*성질|기계적\s*특성|인장\s*강도|항복\s*(?:점|강도)|연신율|탄소\s*당량"
    r"|샤르피|흡수\s*에너지|충격\s*시험"
    r"|化学\s*成分|機械的\s*性質|引張\s*強さ|降伏\s*点|伸び|シャルピー",
    re.I,
)


def _is_property_header(cell) -> bool:
    """True only when the cell IS an element/property symbol, not merely starts like one.

    `_chemical_name` matches by prefix, so a designation such as 'SN400A' resolves to 'S';
    without this check a designation cross-reference table looks like a composition table.
    """
    cleaned = " ".join(str(cell or "").split())
    if not cleaned or len(cleaned) > 12:
        return False
    name = _chemical_name(cleaned)
    if name not in ALL_PROPERTIES:
        return False
    letters = re.sub(r"[^A-Za-z+]", "", cleaned).lower()
    return letters == re.sub(r"[^A-Za-z+]", "", name).lower()


def _candidate_pages(raw: bytes) -> set[int]:
    candidates = set()
    with pdfplumber.open(io.BytesIO(raw)) as document:
        for page_no, page in enumerate(document.pages, start=1):
            for table in page.extract_tables() or []:
                if not table:
                    continue
                joined = re.sub(
                    r"\s+", " ", " ".join(str(cell or "") for row in table[:4] for cell in row)
                )
                # When the first column is labelled as the grade column, read designations
                # from it permissively; otherwise fall back to the known grade families.
                first_header = " ".join(str((table[0] or [""])[0] or "").split())
                grade_column = bool(GRADE_HEADER_RE.search(first_header))
                # A composition table often carries its caption outside the table, so also
                # accept a grade column sitting next to several element/property headers.
                property_columns = sum(
                    _is_property_header(cell) for row in table[:3] for cell in row if cell
                )
                if not REQUIREMENT_HEADER_RE.search(joined) and not (grade_column and property_columns >= 3):
                    continue
                reader = any_grade_name if grade_column else _grade_name
                grade_rows = sum(bool(reader(row[0] if row else "")) for row in table)
                if grade_rows >= 2:
                    candidates.add(page_no)
                    break
    return candidates


def render_pdf_pages(raw: bytes, scale: float = 1.8) -> list[bytes]:
    """Render every PDF page as JPEG bytes for multimodal inspection."""
    document = pdfium.PdfDocument(raw)
    rendered = []
    try:
        for page in document:
            image = page.render(scale=scale).to_pil().convert("RGB")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=88, optimize=True)
            rendered.append(output.getvalue())
    finally:
        document.close()
    return rendered


def _decode_json(content: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I)
    return json.loads(cleaned)


def _inspect_page(image: bytes, page_no: int, api_key: str, model: str) -> dict:
    encoded = base64.b64encode(image).decode("ascii")
    response = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": f"{VISION_PROMPT}\nPDF page: {page_no}"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}", "detail": "high"}},
            ]}],
        },
        timeout=180,
    )
    response.raise_for_status()
    return _decode_json(response.json()["choices"][0]["message"]["content"])


_MIN_ONLY_RE = re.compile(r"\bmin\.?\b|≥|>=|이상", re.I)
_MAX_ONLY_RE = re.compile(r"\bmax\.?\b|≤|<=|이하", re.I)


def _same_number(first, second) -> bool:
    try:
        return float(first) == float(second)
    except (TypeError, ValueError):
        return False


def _num(value) -> str:
    """Format a bound without a trailing '.0' so ranges read like the printed table."""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


def _requirement(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    minimum, maximum = value.get("min"), value.get("max")
    printed = str(value.get("raw") or "").strip()
    if minimum in ("", None) and maximum in ("", None):
        # The bound may still be readable in the printed cell text, e.g. "140 min".
        if not printed:
            return None
        parsed = parse_range(printed)
        if parsed and "value" in parsed:
            if _MIN_ONLY_RE.search(printed):
                return parse_range(f"{_num(parsed['value'])}~")
            if _MAX_ONLY_RE.search(printed):
                return parse_range(f"0~{_num(parsed['value'])}")
        return parsed
    if minimum in ("", None):
        return parse_range(f"0~{_num(maximum)}")
    if maximum in ("", None):
        return parse_range(f"{_num(minimum)}~")
    if _same_number(minimum, maximum):
        # A lower-bound-only cell is often echoed into both fields, which would render as
        # "140~140". The printed text decides whether it is a floor, a ceiling, or exact.
        if _MIN_ONLY_RE.search(printed):
            return parse_range(f"{_num(minimum)}~")
        if _MAX_ONLY_RE.search(printed):
            return parse_range(f"0~{_num(maximum)}")
        # No textual hint: report the single value rather than inventing a range.
        return parse_range(_num(minimum))
    return parse_range(f"{_num(minimum)}~{_num(maximum)}")


def _property_items(properties) -> list[tuple[str, object]]:
    """Accept both object maps and common model-produced property lists."""
    if isinstance(properties, dict):
        return list(properties.items())
    if not isinstance(properties, list):
        return []
    items = []
    for entry in properties:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("property") or entry.get("element")
        if name:
            value = entry.get("value")
            if not isinstance(value, dict):
                value = {"min": entry.get("min"), "max": entry.get("max")}
            items.append((str(name), value))
        elif len(entry) == 1:
            items.append(next(iter(entry.items())))
    return items


def _clean_conditions(conditions) -> list[dict]:
    """Keep only footnote-derived rows that state a scope and a resulting requirement."""
    if not isinstance(conditions, list):
        return []
    cleaned = []
    for condition in conditions:
        if not isinstance(condition, dict):
            continue
        scope = normalize_condition(condition.get("condition"))
        requirement = _requirement(condition)
        if not scope or not requirement:
            continue
        entry = {"condition": scope, "raw": requirement.get("raw", "")}
        for bound in ("min", "max", "value"):
            if bound in requirement:
                entry[bound] = requirement[bound]
        if entry not in cleaned:
            cleaned.append(entry)
    return cleaned


def _merge_vision(analysis: dict, page_results: list[tuple[int, dict]]) -> None:
    grades = analysis.setdefault("grades", {})
    for page_no, result in page_results:
        if isinstance(result, list):
            result = {"grades": result}
        if not isinstance(result, dict):
            continue
        # The text scan runs first and wins; vision only fills in what it could not read.
        direction = str(result.get("test_direction") or "").strip().upper()
        if direction in ("L", "C") and not analysis.get("test_direction"):
            analysis["test_direction"] = {
                "code": direction,
                "direction": "longitudinal" if direction == "L" else "transverse",
                "evidence": str(result.get("test_direction_evidence") or "")[:300],
                "source": f"이미지 분석 {page_no}페이지",
            }
        found_grades = result.get("grades", [])
        if isinstance(found_grades, dict):
            found_grades = [dict(value, grade=key) if isinstance(value, dict) else {"grade": key}
                            for key, value in found_grades.items()]
        for found in found_grades:
            if not isinstance(found, dict):
                continue
            # Permissive: the model may legitimately return SN275A, SPHC or S355J2, which
            # are not in the known EN families the strict matcher recognises.
            grade = any_grade_name(found.get("grade", ""))
            if not grade:
                continue
            target = grades.setdefault(grade, {CHEMISTRY_KEY: {}, MECHANICAL_KEY: {}, EVIDENCE_KEY: []})
            # A per-grade orientation in the table overrides the document-wide clause.
            grade_direction = str(found.get("test_direction") or "").strip().upper()
            if grade_direction in ("L", "C"):
                target.setdefault(MECHANICAL_KEY, {})[DIRECTION_KEY] = {
                    "raw": grade_direction, "source": "grade",
                }
            for coating in found.get("coatings", []) if isinstance(found.get("coatings", []), list) else []:
                coating = str(coating or "").upper().replace("+", "").strip()
                if coating and coating not in target.setdefault("coatings", []):
                    target["coatings"].append(coating)
            for source_key, target_key in (("chemistry", CHEMISTRY_KEY), ("mechanical", MECHANICAL_KEY)):
                for name, value in _property_items(found.get(source_key)):
                    requirement = _requirement(value)
                    if requirement:
                        existing = target.setdefault(target_key, {}).get(name, {})
                        # Footnotes are carried only as resolved conditions; the prose itself
                        # is not kept, so the reviewer sees the applied result, not the note.
                        conditions = _clean_conditions(
                            value.get("conditions") if isinstance(value, dict) else None
                        ) or existing.get("conditions")
                        if conditions:
                            requirement["conditions"] = conditions
                        target.setdefault(target_key, {})[name] = requirement
            evidence = {"page": page_no, "text": "Multimodal image-table extraction"}
            if evidence not in target.setdefault(EVIDENCE_KEY, []):
                target[EVIDENCE_KEY].append(evidence)


def extract_pdf_multimodal(uploaded, progress: Callable[[int, int, str], None] | None = None, model: str = VISION_MODEL):
    """Combine deterministic PDF-table parsing with page-image vision extraction."""
    uploaded.seek(0)
    raw = uploaded.read()
    uploaded.seek(0)
    text, analysis = extract_pdf(uploaded)
    key = _api_key()
    if not key:
        raise RuntimeError("OPENAI_API_KEY가 없어 멀티모달 PDF 분석을 실행할 수 없습니다.")
    candidates = _candidate_pages(raw)
    images = render_pdf_pages(raw)
    page_results = []
    page_errors = []
    total = len(images)
    for page_no, image in enumerate(images, start=1):
        if progress:
            progress(page_no, total, "이미지 변환 완료")
        if page_no in candidates:
            if progress:
                progress(page_no, total, "표 이미지 분석 중")
            try:
                page_results.append((page_no, _inspect_page(image, page_no, key, model)))
            except (requests.RequestException, KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
                page_errors.append({"page": page_no, "error": str(exc)[:300]})
    _merge_vision(analysis, page_results)
    # Applied after the merge so vision's per-grade readings win over the document default,
    # and so thickness variants become their own entries before anything is saved.
    apply_test_direction(analysis)
    expand_conditions(analysis)
    analysis.update({
        "extraction_method": "table+multimodal",
        "vision_model": model,
        "rendered_page_count": total,
        "vision_page_count": len(page_results),
        "vision_page_errors": page_errors,
    })
    analysis.setdefault("warnings", []).append("이미지 기반 자동 추출값은 저장 전에 원문 근거 페이지와 대조하세요.")
    if page_errors:
        analysis["warnings"].append(
            f"멀티모달 분석 {len(page_errors)}페이지가 실패하여 해당 페이지는 기존 표 파서 결과를 사용했습니다."
        )
    return text, analysis
