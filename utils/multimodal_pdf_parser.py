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
from utils.pdf_parser import _grade_name, extract_pdf

CHEMISTRY_KEY = "?깅텇"
MECHANICAL_KEY = "湲곌퀎???뱀꽦"
EVIDENCE_KEY = "洹쇨굅"
VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "gpt-4.1-mini")

VISION_PROMPT = """You extract steel-standard requirement tables from one PDF page image.
Return JSON only. Never infer a value that is not visibly present in a grade row or a vertically merged cell that applies to it.
Ignore footnote letters attached to grades, headers, and numbers. Convert decimal commas to decimal points.
For max-only values return min=0 and max=value. For min-only values return min=value and max=null.
For ranges return both endpoints. Do not return coating mass tables, tolerances, examples, change logs, or prose references.
Use normalized property names such as C, Si, Mn, P, S, Altotal, Nb, Ti, Cr + Mo, Nb + Ti,
YP (Proof/Yield strength), TS (Tensile strength), EL (Elongation), r90 (Plastic strain ratio),
n90 (Strain hardening), and BH2 (Bake hardening).
Schema:
{"grades":[{"grade":"DX51D","chemistry":{"C":{"min":0,"max":0.18}},"mechanical":{"TS (Tensile strength)":{"min":270,"max":500}}}]}
If there is no chemical-composition or mechanical-properties grade table, return {"grades":[]}.
"""


def _api_key() -> str:
    load_dotenv()
    return os.getenv("OPENAI_API_KEY", "").strip()


def _candidate_pages(raw: bytes) -> set[int]:
    candidates = set()
    with pdfplumber.open(io.BytesIO(raw)) as document:
        for page_no, page in enumerate(document.pages, start=1):
            for table in page.extract_tables() or []:
                joined = re.sub(
                    r"\s+", " ", " ".join(str(cell or "") for row in table[:4] for cell in row)
                ).lower()
                is_requirement_table = "chemical composition" in joined or (
                    "tensile strength" in joined and "elongation" in joined
                )
                grade_rows = sum(bool(_grade_name(row[0] if row else "")) for row in table)
                if is_requirement_table and grade_rows >= 2:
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


def _requirement(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    minimum, maximum = value.get("min"), value.get("max")
    if minimum in ("", None) and maximum in ("", None):
        return None
    raw = f"0~{maximum}" if minimum in ("", None) else f"{minimum}~" if maximum in ("", None) else f"{minimum}~{maximum}"
    return parse_range(str(raw))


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


def _merge_vision(analysis: dict, page_results: list[tuple[int, dict]]) -> None:
    grades = analysis.setdefault("grades", {})
    for page_no, result in page_results:
        if isinstance(result, list):
            result = {"grades": result}
        if not isinstance(result, dict):
            continue
        found_grades = result.get("grades", [])
        if isinstance(found_grades, dict):
            found_grades = [dict(value, grade=key) if isinstance(value, dict) else {"grade": key}
                            for key, value in found_grades.items()]
        for found in found_grades:
            if not isinstance(found, dict):
                continue
            grade = _grade_name(found.get("grade", ""))
            if not grade:
                continue
            target = grades.setdefault(grade, {CHEMISTRY_KEY: {}, MECHANICAL_KEY: {}, EVIDENCE_KEY: []})
            for source_key, target_key in (("chemistry", CHEMISTRY_KEY), ("mechanical", MECHANICAL_KEY)):
                for name, value in _property_items(found.get(source_key)):
                    requirement = _requirement(value)
                    if requirement:
                        existing = target.setdefault(target_key, {}).get(name, {})
                        for metadata_key in ("notes", "conditions", "interpretation"):
                            if metadata_key in existing:
                                requirement[metadata_key] = existing[metadata_key]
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
