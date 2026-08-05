from __future__ import annotations

import io
import re
from typing import BinaryIO

import pandas as pd


def _source_bytes(source) -> bytes:
    if isinstance(source, (str, bytes)):
        return source if isinstance(source, bytes) else open(source, "rb").read()
    source.seek(0)
    return source.read()


def parse_spec_codes(source) -> pd.DataFrame:
    raw = _source_bytes(source)
    df = pd.read_excel(io.BytesIO(raw), dtype=str).fillna("")
    expected = ["품종", "점검품명", "규격약호", "규격명", "규격기관"]
    missing = [c for c in expected if c not in df.columns]
    if missing:
        raise ValueError(f"필수 열이 없습니다: {', '.join(missing)}")
    return df[expected].rename(columns={
        "품종": "product_type", "점검품명": "inspection_name", "규격약호": "code",
        "규격명": "standard_name", "규격기관": "agency",
    })


def normalize_term(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", str(value or "")).casefold()


def parse_steel_terms(source) -> pd.DataFrame:
    raw = _source_bytes(source)
    df = pd.read_excel(io.BytesIO(raw), sheet_name="용어매핑", dtype=str).fillna("")
    expected = ["그룹ID", "분류", "대표용어(한글)", "정의", "동의어/표기", "언어유형", "그룹내동의어수"]
    missing = [column for column in expected if column not in df.columns]
    if missing:
        raise ValueError(f"용어매핑 시트에 필수 열이 없습니다: {', '.join(missing)}")
    result = df[expected].rename(columns={
        "그룹ID": "group_id", "분류": "category", "대표용어(한글)": "canonical_term",
        "정의": "definition", "동의어/표기": "alias", "언어유형": "language_type",
        "그룹내동의어수": "synonym_count",
    })
    result["normalized_alias"] = result["alias"].map(normalize_term)
    result["synonym_count"] = pd.to_numeric(result["synonym_count"], errors="coerce").fillna(0).astype(int)
    return result[result["group_id"].ne("") & result["normalized_alias"].ne("")].drop_duplicates(
        ["group_id", "alias", "language_type"]
    )


def parse_range(value) -> dict | None:
    text = str(value or "").strip().replace("<=", "~").replace("≤", "~").replace("이하", "")
    text = re.sub(r"\([^)]*\)", "", text).strip()
    if not text:
        return None
    nums = re.findall(r"-?\d+(?:\.\d+)?", text)
    if not nums:
        return {"raw": text}
    vals = [float(n) for n in nums]
    if "~" in text:
        if text.startswith("~") and len(vals) == 1:
            return {"min": 0.0, "max": vals[0], "raw": f"0~{vals[0]:g}"}
        if text.endswith("~") and len(vals) == 1:
            return {"min": vals[0], "max": None, "raw": text}
        if len(vals) >= 2:
            return {"min": vals[0], "max": vals[1], "raw": text}
    return {"value": vals[0], "raw": text}


def parse_design_workbook(source) -> dict:
    raw = _source_bytes(source)
    df = pd.read_excel(io.BytesIO(raw), header=None, dtype=object).fillna("")
    meta, sections = {}, {}
    current = None
    headers = []
    for _, row in df.iterrows():
        values = [str(v).strip().replace("\xa0", "") for v in row.tolist()]
        first = values[0] if values else ""
        if first.startswith("[") and first.endswith("]"):
            current, headers = first.strip("[]"), []
            sections[current] = {}
            continue
        if current:
            if not headers and any(values[1:]):
                headers = [re.sub(r"\[\d+\]", "", v).strip() for v in values[1:]]
                continue
            if first in {"고객", "규격", "사내", "합성", "출강", "협정"} and headers:
                sections[current][first] = {
                    h: parse_range(v) for h, v in zip(headers, values[1:]) if h and str(v).strip()
                }
                continue
        for i in range(1, len(values) - 1, 2):
            if values[i] and values[i + 1] and not values[i].startswith("["):
                meta[values[i]] = values[i + 1]
    spec_code = meta.get("규격", "")
    return {"metadata": meta, "spec_code": spec_code, "sections": sections, "raw_shape": list(df.shape)}


def flatten_requirements(sections: dict, row_name: str = "규격") -> dict:
    out = {}
    for section, rows in sections.items():
        for name, value in rows.get(row_name, {}).items():
            out[f"{section}.{name}"] = value
    return out
