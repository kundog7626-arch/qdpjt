import json
from copy import deepcopy
from datetime import datetime

import pandas as pd
import streamlit as st

from utils.db import connect, execute, rows
from utils.excel_parser import parse_range, parse_spec_codes


def flatten_json(data, parent_key="", token_path=()):
    """Convert nested JSON into readable dotted Key / Value rows."""
    flattened = []
    if isinstance(data, dict):
        for key, value in data.items():
            display_path = f"{parent_key}.{key}" if parent_key else str(key)
            flattened.extend(flatten_json(value, display_path, (*token_path, key)))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            display_path = f"{parent_key}[{index}]"
            flattened.extend(flatten_json(value, display_path, (*token_path, index)))
    else:
        flattened.append({"Key": parent_key or "(root)", "Value": data, "_path": token_path})
    return flattened


def json_rows_for_display(data):
    """Hide range helper fields and show raw values under their parent key."""
    display_rows = []
    for row in flatten_json(data):
        token_path = row.get("_path", ())
        last_token = token_path[-1] if token_path else None
        if last_token in {"min", "max"}:
            continue
        display_key = row["Key"]
        if last_token == "raw":
            display_key = display_key.rsplit(".", 1)[0] if "." in display_key else ""
        display_rows.append({**row, "Key": display_key})
    return display_rows


def _coerce_edited_value(value, original):
    if value == original:
        return original
    if original is None:
        try:
            return json.loads(str(value))
        except (json.JSONDecodeError, TypeError):
            return value
    if isinstance(original, bool):
        return str(value).strip().lower() in {"true", "1", "yes", "y"}
    if isinstance(original, int) and not isinstance(original, bool):
        return int(float(value))
    if isinstance(original, float):
        return float(value)
    return str(value)


def _value_at_path(data, path):
    current = data
    for token in path:
        current = current[token]
    return current


def _set_value_at_path(data, path, value):
    if not path:
        return value
    current = data
    for token in path[:-1]:
        current = current[token]
    current[path[-1]] = value
    if path[-1] == "raw" and isinstance(current, dict):
        # The displayed Value is the 'raw' text, but 설계검증 compares on min/max/value.
        # Without re-parsing, tightening '0~0.18' to '0~0.12' would still pass as 일치.
        reparsed = parse_range(str(value))
        if reparsed:
            for bound in ("min", "max", "value"):
                current.pop(bound, None)
            current.update(reparsed)
    return data


with st.container(horizontal=True, vertical_alignment="center"):
    st.header("규격약호")
    with st.popover("엑셀 가져오기", icon=":material/upload:"):
        upload = st.file_uploader("규격약호.xlsx", type=["xlsx"], key="code_upload")
        if upload and st.button("DB에 병합", type="primary"):
            try:
                df = parse_spec_codes(upload)
                now = datetime.now().isoformat(timespec="seconds")
                with connect() as con:
                    con.executemany("""INSERT INTO spec_codes(product_type,inspection_name,code,standard_name,agency,updated_at)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(product_type,inspection_name,code) DO UPDATE SET
                        standard_name=excluded.standard_name,agency=excluded.agency,updated_at=excluded.updated_at""",
                        [(*r, now) for r in df.itertuples(index=False, name=None)])
                st.success(f"{len(df):,}건을 병합했습니다.")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

data = rows("SELECT sc.*,s.standard_no,s.revision FROM spec_codes sc LEFT JOIN standards s ON s.id=sc.standard_id ORDER BY sc.code")


def _filter_options(field: str) -> list[str]:
    values = sorted({str(item.get(field) or "").strip() for item in data if str(item.get(field) or "").strip()})
    return ["전체", *values]


with st.container(border=True):
    st.caption("검색 조건")
    filter_row = st.columns(4)
    product_filter = filter_row[0].selectbox("품종", _filter_options("product_type"), key="spec_filter_product")
    name_filter = filter_row[1].selectbox("품명", _filter_options("inspection_name"), key="spec_filter_name")
    agency_filter = filter_row[2].selectbox("기관", _filter_options("agency"), key="spec_filter_agency")
    status_filter = filter_row[3].selectbox("검토상태", _filter_options("review_status"), key="spec_filter_status")

    text_row = st.columns(4)
    code_query = text_row[0].text_input("규격약호", placeholder="예: D3501", key="spec_filter_code")
    standard_name_query = text_row[1].text_input("규격명", placeholder="예: 냉연강판", key="spec_filter_standard_name")
    standard_no_query = text_row[2].text_input("연결 국가규격", placeholder="예: EN 10346", key="spec_filter_standard_no")
    revision_query = text_row[3].text_input("개정", placeholder="예: 2024", key="spec_filter_revision")


def _contains(item: dict, field: str, query_value: str) -> bool:
    return not query_value.strip() or query_value.casefold().strip() in str(item.get(field) or "").casefold()


filtered = [
    item for item in data
    if (product_filter == "전체" or item.get("product_type") == product_filter)
    and (name_filter == "전체" or item.get("inspection_name") == name_filter)
    and (agency_filter == "전체" or item.get("agency") == agency_filter)
    and (status_filter == "전체" or item.get("review_status") == status_filter)
    and _contains(item, "code", code_query)
    and _contains(item, "standard_name", standard_name_query)
    and _contains(item, "standard_no", standard_no_query)
    and _contains(item, "revision", revision_query)
]
st.caption(f"{len(filtered):,} / {len(data):,}건")
view = pd.DataFrame(filtered)[["product_type", "inspection_name", "code", "standard_name", "agency", "standard_no", "revision", "review_status"]] if filtered else pd.DataFrame()
if not view.empty:
    view.columns = ["품종", "점검품명", "규격약호", "규격명", "기관", "연결 국가규격", "개정", "검토상태"]
    event = st.dataframe(view, hide_index=True, on_select="rerun", selection_mode="single-row", key="codes_table")
    if event.selection.rows:
        item = filtered[event.selection.rows[0]]
        @st.dialog(f"규격약호 {item['code']}", width="large")
        def edit_dialog():
            raw_properties = item["properties_json"] or "{}"
            try:
                property_data = json.loads(raw_properties)
                property_rows = json_rows_for_display(property_data)
            except json.JSONDecodeError:
                property_data = {}
                property_rows = [{"Key": "JSON 오류", "Value": "저장된 JSON 형식을 확인해주세요."}]
            with st.form(f"edit_code_{item['id']}"):
                c1, c2 = st.columns(2)
                product = c1.text_input("품종", item["product_type"])
                inspection = c2.text_input("점검품명", item["inspection_name"])
                code = c1.text_input("규격약호", item["code"])
                agency_v = c2.text_input("규격기관", item["agency"])
                name = st.text_input("규격명", item["standard_name"])
                st.markdown("**설계기준**")
                edited_properties = None
                if property_rows and property_data:
                    display_rows = pd.DataFrame(property_rows)[["Key", "Value"]]
                    edited_properties = st.data_editor(
                        display_rows,
                        hide_index=True,
                        height=360,
                        disabled=["Key"],
                        key=f"property_values_{item['id']}",
                        column_config={
                            "Key": st.column_config.TextColumn("Key", width="large"),
                            "Value": st.column_config.TextColumn("Value", width="medium"),
                        },
                    )
                elif property_data:
                    st.caption("표시할 JSON 값이 없습니다.")
                else:
                    st.caption("저장된 요구특성 값이 없습니다.")
                if st.form_submit_button("변경사항 저장", type="primary", icon=":material/save:"):
                    try:
                        updated_properties = deepcopy(property_data)
                        if edited_properties is not None:
                            for index, edited_row in edited_properties.iterrows():
                                token_path = property_rows[index]["_path"]
                                original = _value_at_path(property_data, token_path)
                                updated_value = _coerce_edited_value(edited_row["Value"], original)
                                updated_properties = _set_value_at_path(updated_properties, token_path, updated_value)
                        props = json.dumps(updated_properties, ensure_ascii=False)
                        execute("UPDATE spec_codes SET product_type=?,inspection_name=?,code=?,standard_name=?,agency=?,properties_json=?,updated_at=? WHERE id=?",
                                (product, inspection, code, name, agency_v, props, datetime.now().isoformat(timespec="seconds"), item["id"]))
                        st.success("저장했습니다.")
                        st.rerun()
                    except (TypeError, ValueError, KeyError, IndexError) as exc:
                        st.error(f"Value 저장 실패: {exc}")
        edit_dialog()
else:
    st.info("검색 결과가 없습니다.")
