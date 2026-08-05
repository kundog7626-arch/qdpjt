from __future__ import annotations

import io
import re
from collections import defaultdict

from pypdf import PdfReader

try:
    import pdfplumber
except ImportError:  # The UI reports a warning and keeps the text fallback available.
    pdfplumber = None

from utils.excel_parser import parse_range

PARSER_VERSION = "2026-08-05-footnotes-v1"
CHEMICAL = ["C", "Si", "Mn", "P", "S", "Al", "Cu", "Nb", "B", "Ni", "Cr", "Mo", "Ti", "V", "N"]
MECHANICAL = ["YP", "Rp0.2", "Re", "TS", "Rm", "EL", "A80", "A50", "n90", "r90"]
ALL_PROPERTIES = CHEMICAL + MECHANICAL
GRADE_RE = re.compile(
    r"\b(?:DX\d{2}D|HX\d{3}(?:YD|BD|LAD)|HC\d{3}[A-Z]+|HCT\d{3}(?:XG|X|T|C)|"
    r"HDT\d{3}(?:F|X|C)|DC\d{2}|S\d{3}[A-Z]{1,4}|X\d{2,3})\b",
    re.I,
)
GRADE_CELL_RE = re.compile(
    r"(?:DX\d{2}D|HX\d{3}(?:YD|BD|LAD)|HC\d{3}[A-Z]+|HCT\d{3}(?:XG|X|T|C)|"
    r"HDT\d{3}(?:F|X|C)|DC\d{2}|S\d{3}[A-Z]{1,4}|X\d{2,3})",
    re.I,
)
STANDARD_PATTERNS = [
    re.compile(r"\b(?:DIN\s+)?EN\s*\d{3,6}(?:-\d+)?(?:\s*:\s*\d{4})?\b", re.I),
    re.compile(r"\bJIS\s*[A-Z]\s*\d{3,6}(?:\s*:\s*\d{4})?\b", re.I),
    re.compile(r"\bKS\s*[A-Z]\s*\d{3,6}(?:\s*:\s*\d{4})?\b", re.I),
]


def _clean(text: str) -> str:
    return " ".join(str(text).replace("≤", "~").replace("–", "-").replace("—", "-").split())


def _grade_name(value: str) -> str:
    compact = re.sub(r"\s+", "", str(value or "")).upper()
    # A table data row must start with a grade. Searching the whole cell can
    # mistake footnote prose such as "S360 MPa" for a steel grade (S360MPA).
    match = GRADE_CELL_RE.match(compact)
    return match.group(0).upper() if match else ""


def _numeric_requirement(value: str, limit: str = "") -> dict | None:
    source = str(value or "").strip()
    if re.match(r"^\s*(?:≥|>)", source):
        limit = "min"
    elif re.match(r"^\s*(?:≤|<)", source):
        limit = "max"
    normalized = _clean(source).replace(",", ".")
    normalized = re.sub(r"^[~≥≤<>]\s*", "", normalized)
    normalized = re.sub(r"(?i)\s+to\s+", "~", normalized)
    # PDF tables append lowercase footnote markers directly to numbers
    # (for example `140 to 300c`, `1,4d, e`). They are not part of the value.
    normalized = re.sub(r"(?<=\d)\s*[a-z](?:\s*[,;.]\s*[a-z])*\s*$", "", normalized)
    if not re.search(r"\d", normalized):
        return None
    if limit == "max" and "~" not in normalized:
        normalized = f"0~{normalized}"
    elif limit == "min" and "~" not in normalized:
        normalized = f"{normalized}~"
    return parse_range(normalized)


def _merge_property(target: dict, grade: str, category: str, name: str, value: dict, page_no: int, row: list):
    entry = target.setdefault(grade, {"성분": {}, "기계적 특성": {}, "근거": []})
    entry[category].setdefault(name, value)
    evidence = {"page": page_no, "text": " | ".join(_clean(cell) for cell in row if cell)[:500]}
    if evidence not in entry["근거"]:
        entry["근거"].append(evidence)


def _add_note(requirement: dict, marker: str, meaning: str) -> None:
    note = {"marker": marker, "meaning": meaning}
    if note not in requirement.setdefault("notes", []):
        requirement["notes"].append(note)


def _apply_mechanical_footnotes(grades: dict, table_grades: set[str], page_text: str) -> None:
    """Interpret requirement-changing footnotes attached to mechanical table headers."""
    normalized = _clean(page_text).replace(",", ".")
    normalized = re.sub(r"\bD\s+ecreased\b", "Decreased", normalized, flags=re.I)
    has_yield_note = "If the yield point is not pronounced" in normalized and "proof strength" in normalized
    has_elongation_note = "Decreased minimum elongation values apply for product thickness" in normalized
    yield_meaning = (
        "항복점이 뚜렷하지 않으면 0.2% 내력 Rp0.2에 적용하고, "
        "항복점이 뚜렷하면 하부 항복점 ReL에 적용"
    )
    elongation_meaning = "제품 두께에 따라 최소 연신율을 2, 4 또는 7 단위 차감"
    thickness_rules = [
        ("0.50 mm < t < 0.70 mm", 2.0),
        ("0.35 mm < t < 0.50 mm", 4.0),
        ("t < 0.35 mm", 7.0),
    ]
    for grade in table_grades:
        mechanical = grades.get(grade, {}).get("기계적 특성", {})
        yield_requirement = mechanical.get("YP (Proof/Yield strength)")
        if has_yield_note and yield_requirement:
            _add_note(yield_requirement, "a", yield_meaning)
            yield_requirement["interpretation"] = {
                "yield_point_not_pronounced": "Rp0.2 (0.2% proof strength)",
                "yield_point_pronounced": "ReL (lower yield point)",
            }
        elongation = mechanical.get("EL (Elongation)")
        if not has_elongation_note or not elongation or elongation.get("min") is None:
            continue
        _add_note(elongation, "b", elongation_meaning)
        base_min = float(elongation["min"])
        elongation["conditions"] = [
            {
                "condition": condition,
                "min": base_min - reduction,
                "max": elongation.get("max"),
                "raw": f"{base_min - reduction:g}~",
                "adjustment": f"-{reduction:g}",
                "footnote": "b",
            }
            for condition, reduction in thickness_rules
        ]


def _chemical_name(value: str) -> str:
    """Normalize element headers and remove trailing footnote letters."""
    cleaned = _clean(value)
    compact = re.sub(r"[^A-Za-z+]", "", cleaned).lower()
    canonical = ["Nb + Ti", "Cr + Mo", "Altotal", "Si", "Mn", "Ti", "Nb", "Cr", "Mo", "Cu", "Ni", "C", "P", "S", "V", "B"]
    for name in canonical:
        key = re.sub(r"[^A-Za-z+]", "", name).lower()
        if compact.startswith(key):
            return name
    return cleaned


def _extract_pdf_tables(raw: bytes) -> dict:
    grades = {}
    if pdfplumber is None:
        return grades
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            for table in page.extract_tables() or []:
                if not table:
                    continue
                joined = " ".join(_clean(cell) for row in table[:4] for cell in row if cell).lower()
                if "chemical composition" in joined:
                    header_row = next((
                        row for row in table[:4]
                        if sum(_chemical_name(cell) in CHEMICAL or _chemical_name(cell) in {"Altotal", "Cr + Mo", "Nb + Ti"}
                               for cell in row if cell) >= 3
                    ), None)
                    limit_row = next((row for row in table[:5] if sum(_clean(c).lower() == "max." for c in row if c) >= 2), None)
                    if not header_row:
                        continue
                    raw_headers = [_clean(cell) for cell in header_row]
                    headers = [_chemical_name(cell) for cell in header_row]
                    global_max = "% by mass max." in joined
                    carried_values = {}
                    for row in table:
                        grade = _grade_name(row[0] if row else "")
                        if not grade:
                            continue
                        for index in range(3, min(len(headers), len(row))):
                            prop = headers[index]
                            if row[index]:
                                carried_values[index] = row[index]
                            cell_value = row[index] or carried_values.get(index)
                            if not prop or not cell_value:
                                continue
                            column_max = (
                                "max." in raw_headers[index].lower()
                                or (limit_row and index < len(limit_row) and _clean(limit_row[index]).lower() == "max.")
                            )
                            limit = "max" if global_max or column_max else ""
                            requirement = _numeric_requirement(cell_value, limit)
                            if requirement:
                                _merge_property(grades, grade, "성분", prop, requirement, page_no, row)
                elif "tensile strength" in joined and "elongation" in joined:
                    column_count = max(len(row) for row in table[:3])
                    header = [
                        " ".join(_clean(row[index]).lower() for row in table[:3] if index < len(row) and row[index])
                        for index in range(column_count)
                    ]
                    property_map = []
                    for index, label in enumerate(header):
                        if "proof" in label or "yield" in label:
                            property_map.append((index, "YP (Proof/Yield strength)", "min" if "min." in label else ""))
                        elif "tensile" in label:
                            property_map.append((index, "TS (Tensile strength)", "min" if "min." in label else ""))
                        elif "elongation" in label:
                            property_map.append((index, "EL (Elongation)", "min"))
                        elif "plastic" in label and "strain" in label:
                            property_map.append((index, "r90 (Plastic strain ratio)", "min"))
                        elif "strain" in label and "hardening" in label:
                            property_map.append((index, "n90 (Strain hardening)", "min"))
                        elif "bake" in label and "hardening" in label:
                            property_map.append((index, "BH2 (Bake hardening)", "min"))
                    table_grades = set()
                    for row in table:
                        grade = _grade_name(row[0] if row else "")
                        if not grade:
                            continue
                        table_grades.add(grade)
                        for index, prop, limit in property_map:
                            if index >= len(row) or not row[index]:
                                continue
                            requirement = _numeric_requirement(row[index], limit)
                            if requirement:
                                _merge_property(grades, grade, "기계적 특성", prop, requirement, page_no, row)
                    _apply_mechanical_footnotes(grades, table_grades, page.extract_text() or "")
    return grades


def _property_category(name: str) -> str:
    return "성분" if name in CHEMICAL else "기계적 특성"


def _detect_standard(text: str, filename: str = "") -> tuple[str, str]:
    haystack = f"{text[:12000]}\n{filename}"
    candidates = []
    for pattern in STANDARD_PATTERNS:
        candidates.extend(m.group(0) for m in pattern.finditer(haystack))
    dated_candidates = [value for value in candidates if re.search(r"(?:19|20)\d{2}", value)]
    standard_no = _clean((dated_candidates or candidates)[0]) if candidates else "미인식"
    year = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", standard_no)
    revision = year.group(0) if year else ""
    if not revision:
        contextual_year = re.search(r"(?i)(?:edition|published|발행|개정|copyright)\D{0,20}((?:19|20)\d{2})", haystack)
        revision = contextual_year.group(1) if contextual_year else "미인식"
    standard_no = re.sub(r"\s*:\s*(?:19|20)\d{2}\b", "", standard_no).strip()
    return standard_no, revision


def _extract_grade_tables(lines: list[tuple[int, str]]) -> dict:
    grades: dict[str, dict] = defaultdict(lambda: {"성분": {}, "기계적 특성": {}, "근거": []})
    recent_headers: list[str] = []
    for page_no, raw in lines:
        line = _clean(raw)
        if not line:
            continue
        header_tokens = [p for p in ALL_PROPERTIES if re.search(rf"(?<![A-Za-z0-9]){re.escape(p)}(?![A-Za-z0-9])", line, re.I)]
        grade_matches = list(GRADE_RE.finditer(line))
        if len(header_tokens) >= 2 and not grade_matches:
            recent_headers = header_tokens
            continue
        for gm in grade_matches:
            grade = gm.group(0).upper()
            tail = line[gm.end():]
            values = re.findall(r"(?:~\s*)?\d+(?:\.\d+)?(?:\s*[-~]\s*\d+(?:\.\d+)?)?(?:\s*(?:max|min|%))?", tail, re.I)
            if recent_headers and values:
                for prop, value in zip(recent_headers, values):
                    parsed = parse_range(value.replace("-", "~"))
                    if parsed:
                        grades[grade][_property_category(prop)][prop] = parsed
                grades[grade]["근거"].append({"page": page_no, "text": line[:500]})
            window = line[max(0, gm.start() - 30):]
            for prop in ALL_PROPERTIES:
                m = re.search(rf"(?i)(?<![A-Za-z0-9]){re.escape(prop)}(?![A-Za-z0-9])\s*[:=]?\s*(~?\d+(?:\.\d+)?(?:\s*[-~]\s*\d+(?:\.\d+)?)?(?:\s*(?:max|min|%))?)", window)
                if m:
                    parsed = parse_range(m.group(1).replace("-", "~"))
                    if parsed:
                        grades[grade][_property_category(prop)][prop] = parsed
                        grades[grade]["근거"].append({"page": page_no, "text": line[:500]})
    return dict(grades)


def extract_pdf(uploaded) -> tuple[str, dict]:
    """Return extracted text and a standard/revision/grade structured result.

    Values are candidates, not authoritative facts. Page snippets are retained for review.
    """
    uploaded.seek(0)
    raw = uploaded.read()
    reader = PdfReader(io.BytesIO(raw))
    page_texts = [page.extract_text() or "" for page in reader.pages]
    text = "\n\n".join(page_texts)
    numbered_lines: list[tuple[int, str]] = []
    for page_no, page_text in enumerate(page_texts, start=1):
        numbered_lines.extend((page_no, line) for line in page_text.splitlines())
    standard_no, revision = _detect_standard(text, getattr(uploaded, "name", ""))
    grades = _extract_pdf_tables(raw)
    fallback_grades = _extract_grade_tables(numbered_lines)
    for grade, fallback in fallback_grades.items():
        target = grades.setdefault(grade, {"성분": {}, "기계적 특성": {}, "근거": []})
        for category in ("성분", "기계적 특성"):
            if target.get(category):
                continue
            for name, value in fallback.get(category, {}).items():
                target[category].setdefault(name, value)
        for evidence in fallback.get("근거", []):
            if evidence not in target["근거"]:
                target["근거"].append(evidence)
    if not grades:
        for grade in sorted(set(m.group(0).upper() for m in GRADE_RE.finditer(text))):
            grades[grade] = {"성분": {}, "기계적 특성": {}, "근거": []}
    return text, {
        "standard_no": standard_no,
        "revision": revision,
        "page_count": len(page_texts),
        "grades": grades,
        "warnings": (["pdfplumber가 없어 표 셀 분석 대신 텍스트 분석만 사용했습니다."] if pdfplumber is None else [])
        + ([] if grades else ["Grade를 자동 인식하지 못했습니다."]),
    }


def flatten_grade(grade_data: dict) -> dict:
    out = {}
    for category in ("성분", "기계적 특성"):
        for name, value in grade_data.get(category, {}).items():
            out[f"{category}.{name}"] = value
    return out
