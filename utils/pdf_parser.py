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

PARSER_VERSION = "2026-08-07-direction-conditions-v3"
CHEMICAL = ["C", "Si", "Mn", "P", "S", "Al", "Cu", "Nb", "B", "Ni", "Cr", "Mo", "Ti", "V", "N"]
MECHANICAL = ["YP", "Rp0.2", "Re", "TS", "Rm", "EL", "A80", "A50", "n90", "r90"]
ALL_PROPERTIES = CHEMICAL + MECHANICAL
COATING_CODES = ("ZF", "ZM", "ZA", "AZ", "AS", "Z")
GRADE_RE = re.compile(
    r"\b(?:DX\d{2}D|HX\d{3}(?:YD|BD|LAD)|HC\d{3}[A-Z]+|HCT\d{3}(?:XG|X|T|C)|"
    r"HDT\d{3}(?:F|X|C)|DC\d{2}|S\d{3}[A-Z]{1,4}|X\d{2,3}|"
    r"S[NMS]\d{3}[A-Z]{0,2}|SP[HC][A-Z]{1,2}|SGC\d{3}|SGH\d{3})\b",
    re.I,
)
GRADE_CELL_RE = re.compile(
    r"(?:DX\d{2}D|HX\d{3}(?:YD|BD|LAD)|HC\d{3}[A-Z]+|HCT\d{3}(?:XG|X|T|C)|"
    r"HDT\d{3}(?:F|X|C)|DC\d{2}|S\d{3}[A-Z]{1,4}|X\d{2,3}|"
    r"S[NMS]\d{3}[A-Z]{0,2}|SP[HC][A-Z]{1,2}|SGC\d{3}|SGH\d{3})",
    re.I,
)

# Every standards body labels the grade column differently: EN uses 'Grade' or
# 'Designation', KS uses '종류의 기호' or '기호', JIS uses '種類の記号'.
GRADE_HEADER_RE = re.compile(
    r"종류\s*의?\s*기호|종류\s*및\s*기호|종\s*류|강\s*종|종\s*별|기\s*호|명\s*칭"
    r"|種類\s*の?\s*記号|記\s*号"
    r"|\bsteel\s+grades?\b|\bgrades?\b|\bdesignations?\b|\bsymbols?\b|\bsteel\s+names?\b",
    re.I,
)
# Designations differ per body (DX51D, SN275A, SPHC, S355J2, HX340LAD), so once a column
# is known to be the grade column, accept any compact ASCII designation from it.
_GRADE_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9]{1,19}(?:[-+./][A-Z0-9]{1,6})*$")
_GRADE_STOPWORDS = {
    "MM", "KG", "MPA", "MIN", "MAX", "NO", "TYPE", "GRADE", "CLASS", "SYMBOL",
    "N", "KN", "MM2", "PCT", "REMARK", "NOTE", "ETC",
}
_CJK_RE = re.compile(r"[가-힣ぁ-んァ-ヶ一-龥]")


def _grade_from_cell(value: str) -> str:
    """Read a designation from a column already identified as the grade column.

    Deliberately permissive so unfamiliar families (SN275A, SPHC, SM490B) are picked up,
    while continuation cells such as '두께 6 mm 이상' and units are rejected.
    """
    text = str(value or "").strip()
    if not text or _CJK_RE.search(text):
        return ""
    # A trailing lowercase letter is a footnote marker, not part of the designation.
    compact = re.sub(r"(?<=[A-Z0-9])[a-z]$", "", re.sub(r"\s+", "", text))
    token = compact.upper()
    if not _GRADE_TOKEN_RE.match(token) or token in _GRADE_STOPWORDS:
        return ""
    if not any(character.isdigit() for character in token) and len(token) < 3:
        return ""
    return token


def any_grade_name(value: str) -> str:
    """Strict family match first, then the permissive grade-column reading."""
    return _grade_name(value) or _grade_from_cell(value)
STANDARD_PATTERNS = [
    re.compile(r"\b(?:DIN\s+)?EN\s*\d{3,6}(?:-\d+)?(?:\s*:\s*\d{4})?\b", re.I),
    re.compile(r"\bJIS\s*[A-Z]\s*\d{3,6}(?:\s*:\s*\d{4})?\b", re.I),
    re.compile(r"\bKS\s*[A-Z]\s*\d{3,6}(?:\s*:\s*\d{4})?\b", re.I),
]

# Tensile test-piece orientation is stated once in the general clauses, not in the grade
# tables, but the design sheet records it per grade as L (longitudinal) or C (transverse).
TEST_DIRECTION_PATTERNS = [
    ("C", "transverse", re.compile(
        r"transverse(?:ly)?\s+to\s+the\s+(?:direction\s+of\s+)?rolling"
        r"|transverse\s+direction"
        r"|압연\s*방향에?\s*(?:대해)?\s*(?:직각|수직)"
        r"|직각\s*방향",
        re.I,
    )),
    ("L", "longitudinal", re.compile(
        r"longitudinal(?:ly)?\s+to\s+the\s+(?:direction\s+of\s+)?rolling"
        r"|parallel\s+to\s+the\s+(?:direction\s+of\s+)?rolling"
        r"|longitudinal\s+direction"
        r"|압연\s*방향에?\s*(?:대해)?\s*(?:평행|나란)"
        # '압연 방향으로 채취' and the table value 'V노치 압연 방향' both mean along the
        # rolling direction. Checked after the transverse patterns so '압연 방향에 직각' wins.
        r"|압연\s*방향"
        r"|길이\s*방향",
        re.I,
    )),
]
_TEST_CONTEXT_RE = re.compile(
    r"tensile\s+test|test\s+piece|test\s+specimen|시험편|인장\s*시험", re.I
)


TEST_DIRECTION_WINDOW = 260


def extract_test_direction(text: str) -> dict | None:
    """Find the tensile test-piece orientation stated in the standard's general clauses.

    Returns {"code": "L"|"C", "direction": ..., "evidence": ...} or None when the document
    does not state one. The orientation must appear near a tensile-test/test-piece mention,
    so an unrelated 'transverse' elsewhere cannot be mistaken for the specimen orientation.
    Line breaks are flattened first because PDF text wraps mid-sentence, which would
    otherwise separate the test-piece wording from the direction wording.
    """
    flat = " ".join((text or "").split())
    if not flat:
        return None
    for context in _TEST_CONTEXT_RE.finditer(flat):
        start = max(0, context.start() - TEST_DIRECTION_WINDOW)
        window = flat[start:context.end() + TEST_DIRECTION_WINDOW]
        for code, direction, pattern in TEST_DIRECTION_PATTERNS:
            match = pattern.search(window)
            if match:
                # Quote around the direction phrase itself, not the window edge, so the
                # reviewer can actually judge whether the reading is right.
                hit = start + match.start()
                return {
                    "code": code,
                    "direction": direction,
                    "evidence": flat[max(0, hit - 120):hit + 160].strip(),
                    "source": "원문 텍스트",
                }
    return None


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


def _coating_symbols(value: str) -> list[str]:
    """Return coating symbols from a table cell, without the leading plus sign."""
    text = _clean(value).upper()
    found = re.findall(r"\+\s*(ZF|ZM|ZA|AZ|AS|Z)\b", text)
    return list(dict.fromkeys(found))


def _coating_key(coatings: list[str]) -> str:
    return "+".join(dict.fromkeys(coatings))


def _table_coatings(table: list[list]) -> list[str]:
    """Infer a table-wide coating list when the PDF uses a vertically merged cell."""
    sets = []
    for row in table:
        symbols = _coating_symbols(" ".join(str(cell or "") for cell in row))
        if symbols:
            sets.append(tuple(symbols))
    unique = list(dict.fromkeys(sets))
    return list(unique[0]) if len(unique) == 1 else []


def _merge_coatings(entry: dict, coatings: list[str]) -> None:
    if not coatings:
        return
    target = entry.setdefault("coatings", [])
    for coating in coatings:
        if coating not in target:
            target.append(coating)


def _merge_property(
    target: dict,
    grade: str,
    category: str,
    name: str,
    value: dict,
    page_no: int,
    row: list,
    coatings: list[str] | None = None,
):
    entry = target.setdefault(grade, {"성분": {}, "기계적 특성": {}, "근거": []})
    _merge_coatings(entry, coatings or [])
    destinations = [entry]
    if coatings:
        variants = entry.setdefault("coating_variants", {})
        variant = variants.setdefault(
            _coating_key(coatings),
            {"coatings": list(coatings), "성분": {}, "기계적 특성": {}, "근거": []},
        )
        destinations.append(variant)
    for destination in destinations:
        destination[category].setdefault(name, dict(value))
    evidence = {"page": page_no, "text": " | ".join(_clean(cell) for cell in row if cell)[:500]}
    for destination in destinations:
        if evidence not in destination["근거"]:
            destination["근거"].append(evidence)


def _add_note(requirement: dict, marker: str, meaning: str) -> None:
    note = {"marker": marker, "meaning": meaning}
    if note not in requirement.setdefault("notes", []):
        requirement["notes"].append(note)


def _extract_footnotes(page_text: str) -> dict[str, str]:
    """Extract a-z footnote blocks from the page text, preserving their meaning."""
    notes: dict[str, list[str]] = {}
    current = ""
    for raw_line in str(page_text or "").splitlines():
        # Keep <= / >= intact because they are meaningful thickness conditions.
        line = " ".join(str(raw_line).split())
        marker = re.match(r"^([a-z])(?:\s+|\)\s*)(.+)$", line, re.I)
        marker_text = marker.group(2).strip() if marker else ""
        is_footnote_start = bool(
            marker
            and marker.group(1).lower() in "abcdefg"
            and re.match(r"(?:If|D\s*ecreased|For|The|By|XG|\d)", marker_text, re.I)
        )
        if is_footnote_start:
            current = marker.group(1).lower()
            notes.setdefault(current, []).append(marker.group(2))
        elif current and (re.fullmatch(r"\d{1,3}", line) or re.match(r"(?:Table\s+\d|7\.)", line, re.I)):
            # Printed page numbers mark the end of the footnote block.
            current = ""
        elif current and line:
            notes[current].append(line)
    return {marker: " ".join(lines).strip() for marker, lines in notes.items()}


def _normalize_note(meaning: str) -> str:
    normalized = " ".join(str(meaning).replace(",", ".").split())
    return re.sub(r"\bD\s+ecreased\b", "Decreased", normalized, flags=re.I)


def _note_targets(marker: str, meaning: str, category: str, available: dict) -> list[str]:
    lower = _normalize_note(meaning).lower()
    targets = []
    if category == "성분":
        for property_name in available:
            if re.search(rf"\b{re.escape(property_name.lower())}\b", lower):
                targets.append(property_name)
        return targets
    if "elongation" in lower or "a80" in lower or "elongation" in lower:
        targets.extend(name for name in available if name.startswith("EL ("))
    if "yield" in lower or "proof strength" in lower or "surface quality" in lower:
        targets.extend(name for name in available if name.startswith("YP ("))
    if "tensile strength" in lower:
        targets.extend(name for name in available if name.startswith("TS ("))
    if "r90" in lower or "strain ratio" in lower:
        targets.extend(name for name in available if name.startswith("r90 ("))
    if "n90" in lower or "strain hardening" in lower:
        targets.extend(name for name in available if name.startswith("n90 ("))
    if "bake-hardening" in lower or "bake hardening" in lower or "bh2" in lower:
        targets.extend(name for name in available if name.startswith("BH2 ("))
    # Some PDF extractors lose the explanatory words but preserve a marker.
    if not targets and "1 mpa" not in lower and "xg means" not in lower:
        marker_targets = {"a": "YP (Proof/Yield strength)", "b": "EL (Elongation)", "d": "r90 (Plastic strain ratio)", "e": "r90 (Plastic strain ratio)"}
        fallback = marker_targets.get(marker)
        if fallback in available:
            targets.append(fallback)
    return list(dict.fromkeys(targets))


def _reduction_rules(meaning: str) -> list[tuple[str, float]]:
    """Read conditions such as `0.50 mm < t < 0.70 mm (minus 2 units)`."""
    text = _normalize_note(meaning)
    rules = []
    patterns = [
        r"(?:\d+(?:\.\d+)?\s*(?:mm?\s*)?<\s*t\s*<\s*\d+(?:\.\d+)?\s*mm?)",
        r"(?:t\s*(?:<=|>=|[<>≤≥~=])\s*\d+(?:\.\d+)?\s*mm?)",
        r"(?:\d+(?:\.\d+)?\s*mm?\s*(?:<=|>=|[<>≤≥~=])\s*t)",
    ]
    combined = re.compile("|".join(patterns), re.I)
    for reduction_match in re.finditer(r"\(minus\s+(\d+(?:\.\d+)?)", text, re.I):
        prefix = text[:reduction_match.start()].rsplit(")", 1)[-1]
        candidates = list(combined.finditer(prefix))
        if not candidates:
            continue
        condition = _clean(candidates[-1].group(0))
        reduction = float(reduction_match.group(1))
        pair = (condition, reduction)
        if pair not in rules:
            rules.append(pair)
    return rules


def _add_condition(requirement: dict, condition: str, reduction: float, marker: str) -> None:
    if requirement.get("min") is None:
        return
    conditions = requirement.setdefault("conditions", [])
    minimum = float(requirement["min"]) - reduction
    maximum = requirement.get("max")
    record = {
        "condition": condition,
        "min": minimum,
        "max": maximum,
        "raw": f"{minimum:g}~" if maximum is None else f"{minimum:g}~{maximum:g}",
        "adjustment": f"-{reduction:g}",
        "footnote": marker,
    }
    if not any(item.get("condition") == condition and item.get("footnote") == marker for item in conditions):
        conditions.append(record)


def _apply_note_effects(requirement: dict, marker: str, meaning: str, name: str) -> None:
    normalized = _normalize_note(meaning)
    lower = normalized.lower()
    if name.startswith("YP (") and "yield point is not pronounced" in lower:
        requirement["interpretation"] = {
            "yield_point_not_pronounced": "Rp0.2 (0.2% proof strength)",
            "yield_point_pronounced": "ReL (lower yield point)",
        }
    if name.startswith("YP (") and "surface quality a" in lower and "upper value" in lower:
        if requirement.get("min") is not None:
            conditions = requirement.setdefault("conditions", [])
            if not any(item.get("condition") == "surface quality A" for item in conditions):
                maximum = 360.0
                conditions.append({
                    "condition": "surface quality A",
                    "min": requirement.get("min"),
                    "max": maximum,
                    "raw": f"{requirement['min']:g}~{maximum:g}",
                    "adjustment": "upper limit 360 MPa",
                    "footnote": marker,
                })
    effect_text = normalized
    if name.startswith("r90 (") and "minimum n90" in lower:
        effect_text = re.split(r"minimum n90", normalized, maxsplit=1, flags=re.I)[0]
    elif name.startswith("n90 (") and "minimum n90" in lower:
        effect_text = re.split(r"minimum n90", normalized, maxsplit=1, flags=re.I)[-1]
    if name.startswith("EL (") and "minimum elongation" in lower:
        for condition, reduction in _reduction_rules(effect_text):
            _add_condition(requirement, condition, reduction, marker)
    if name.startswith("r90 (") and "minimum r90" in lower:
        for condition, reduction in _reduction_rules(effect_text):
            _add_condition(requirement, condition, reduction, marker)
    if name.startswith("n90 (") and "minimum n90" in lower:
        for condition, reduction in _reduction_rules(effect_text):
            _add_condition(requirement, condition, reduction, marker)
    # Coating-specific reductions are explicit in Tables 9 and 10.
    if "as-" in lower and "az-" in lower and "zf-" in lower and "zm-" in lower:
        if name.startswith("r90 ("):
            reduction_match = re.search(r"minimum r90[^.]*?reduced by\s+(\d+(?:\.\d+)?)", normalized, re.I)
        else:
            reduction_match = re.search(r"minimum a80[^.]*?reduced by\s+(\d+(?:\.\d+)?)", normalized, re.I)
        if reduction_match:
            reduction = float(reduction_match.group(1))
            coatings = "AS/AZ/ZF/ZM"
            _add_condition(requirement, f"코팅 {coatings}", reduction, marker)
    if "for zf coatings" in lower and name.startswith("EL ("):
        reduced = re.findall(r"reduced by\s+(\d+(?:\.\d+)?)", normalized, re.I)
        if reduced:
            _add_condition(requirement, "ZF 코팅", float(reduced[0]), marker)
        if len(reduced) > 1 and "t < 0.60" in lower:
            _add_condition(requirement, "ZF 코팅 및 t < 0.60 mm", float(reduced[1]), marker)


def _apply_table_footnotes(grades: dict, table_grades: set[str], page_text: str, category: str) -> None:
    """Attach every requirement-changing table footnote to the affected values."""
    notes = _extract_footnotes(page_text)
    for grade in table_grades:
        entry = grades.get(grade, {})
        destinations = [entry, *entry.get("coating_variants", {}).values()]
        for destination in destinations:
            available = destination.get(category, {})
            for marker, meaning in notes.items():
                mentioned_grades = {match.upper() for match in GRADE_RE.findall(meaning)}
                lower_meaning = meaning.lower()
                if mentioned_grades:
                    if "except" in lower_meaning and grade.upper() in mentioned_grades:
                        continue
                    if "except" not in lower_meaning and grade.upper() not in mentioned_grades:
                        continue
                if "xg means" in meaning.lower() and not grade.upper().endswith("XG"):
                    continue
                targets = _note_targets(marker, meaning, category, available)
                note_record = {"marker": marker, "meaning": meaning}
                if not targets and category == "기계적 특성":
                    footnotes = entry.setdefault("footnotes", [])
                    if note_record not in footnotes:
                        footnotes.append(note_record)
                for name in targets:
                    requirement = available.get(name)
                    if not requirement:
                        continue
                    _add_note(requirement, marker, meaning)
                    _apply_note_effects(requirement, marker, meaning, name)
                    footnotes = destination.setdefault("footnotes", [])
                    if note_record not in footnotes:
                        footnotes.append(note_record)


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
                    global_coatings = _table_coatings(table)
                    carried_values = {}
                    carried_coatings = []
                    table_grades = set()
                    for row in table:
                        grade = _grade_name(row[0] if row else "")
                        if not grade:
                            continue
                        table_grades.add(grade)
                        row_coatings = _coating_symbols(row[2] if len(row) > 2 else "")
                        if row_coatings:
                            carried_coatings = row_coatings
                        coatings = row_coatings or carried_coatings or global_coatings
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
                                _merge_property(grades, grade, "성분", prop, requirement, page_no, row, coatings)
                    _apply_table_footnotes(grades, table_grades, page.extract_text() or "", "성분")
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
                    global_coatings = _table_coatings(table)
                    carried_coatings = []
                    for row in table:
                        grade = _grade_name(row[0] if row else "")
                        if not grade:
                            continue
                        table_grades.add(grade)
                        row_coatings = _coating_symbols(row[2] if len(row) > 2 else "")
                        if row_coatings:
                            carried_coatings = row_coatings
                        coatings = row_coatings or carried_coatings or global_coatings
                        for index, prop, limit in property_map:
                            if index >= len(row) or not row[index]:
                                continue
                            requirement = _numeric_requirement(row[index], limit)
                            if requirement:
                                _merge_property(grades, grade, "기계적 특성", prop, requirement, page_no, row, coatings)
                    _apply_table_footnotes(grades, table_grades, page.extract_text() or "", "기계적 특성")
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
    analysis = {
        "standard_no": standard_no,
        "revision": revision,
        "page_count": len(page_texts),
        "grades": grades,
        "test_direction": extract_test_direction(text),
        "warnings": (["pdfplumber가 없어 표 셀 분석 대신 텍스트 분석만 사용했습니다."] if pdfplumber is None else [])
        + ([] if grades else ["Grade를 자동 인식하지 못했습니다."]),
    }
    apply_test_direction(analysis)
    expand_conditions(analysis)
    return text, analysis


DIRECTION_KEY = "시편방향"

# Thickness scopes are written '6 이상 16 이하' / '16 초과 40 이하' / '40 초과' in KS and JIS.
# Rewriting them as inequalities makes every condition readable the same way.
_LOWER_BOUND_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(이상|초과|以上|超)")
_UPPER_BOUND_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(이하|미만|以下|未満)")
_LOWER_INCLUSIVE = {"이상", "以上"}
_UPPER_INCLUSIVE = {"이하", "以下"}


def normalize_condition(text: str, symbol: str = "t") -> str:
    """Rewrite '6 이상 16 이하' as '6 ≤ t ≤ 16'; text without bounds is returned unchanged."""
    source = " ".join(str(text or "").split()).replace(",", ".")
    if not source:
        return ""
    lower = _LOWER_BOUND_RE.search(source)
    upper = _UPPER_BOUND_RE.search(source)
    if not lower and not upper:
        return source
    if lower and upper:
        low_op = "≤" if lower.group(2) in _LOWER_INCLUSIVE else "<"
        high_op = "≤" if upper.group(2) in _UPPER_INCLUSIVE else "<"
        return f"{lower.group(1)} {low_op} {symbol} {high_op} {upper.group(1)}"
    if lower:
        return f"{symbol} {'≥' if lower.group(2) in _LOWER_INCLUSIVE else '>'} {lower.group(1)}"
    return f"{symbol} {'≤' if upper.group(2) in _UPPER_INCLUSIVE else '<'} {upper.group(1)}"


def apply_test_direction(analysis: dict) -> None:
    """Record the specimen direction on every grade.

    The orientation is stated once in the general clauses, but a table may override it per
    grade, so it lives with the grade's mechanical properties where the reviewer reads it.
    A grade-specific reading is never overwritten by the document-wide default.
    """
    document_code = (analysis.get("test_direction") or {}).get("code", "")
    if not document_code:
        return
    for grade_data in (analysis.get("grades") or {}).values():
        mechanical = grade_data.setdefault("기계적 특성", {})
        existing = mechanical.get(DIRECTION_KEY)
        if isinstance(existing, dict) and existing.get("source") == "grade":
            continue
        mechanical[DIRECTION_KEY] = {"raw": document_code, "source": "document"}


def expand_conditions(analysis: dict) -> None:
    """Give each footnote-derived variant its own property entry.

    'EL (Elongation)' with a thickness footnote becomes
    'EL (Elongation) [6 이상 16 이하]' etc., so the condition travels with the value all the
    way into the spec code's stored 설계기준 instead of living in a separate note.
    """
    for grade_data in (analysis.get("grades") or {}).values():
        for category in ("성분", "기계적 특성"):
            properties = grade_data.get(category)
            if not isinstance(properties, dict):
                continue
            for name, value in list(properties.items()):
                if not isinstance(value, dict):
                    continue
                for condition in value.get("conditions") or []:
                    scope = normalize_condition(condition.get("condition"))
                    if not scope:
                        continue
                    entry = {key: item for key, item in condition.items() if key != "condition"}
                    if not entry.get("raw"):
                        continue
                    entry["조건"] = scope
                    properties.setdefault(f"{name} [{scope}]", entry)


def flatten_grade(grade_data: dict) -> dict:
    out = {}
    for category in ("성분", "기계적 특성"):
        for name, value in grade_data.get(category, {}).items():
            out[f"{category}.{name}"] = value
    return out
