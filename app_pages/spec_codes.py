import json
from copy import deepcopy
from datetime import datetime

import pandas as pd
import streamlit as st

from utils.db import connect, execute, rows
from utils.excel_parser import parse_spec_codes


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

query = st.text_input("검색", placeholder="규격약호, 규격명, 기관 검색", icon=":material/search:")
agency = st.pills("규격기관", ["전체"] + [r["agency"] for r in rows("SELECT DISTINCT agency FROM spec_codes WHERE agency<>'' ORDER BY agency")], default="전체")
data = rows("SELECT sc.*,s.standard_no,s.revision FROM spec_codes sc LEFT JOIN standards s ON s.id=sc.standard_id ORDER BY sc.code")
filtered = [r for r in data if (agency == "전체" or r["agency"] == agency) and
            (not query or query.lower() in (r["code"] + r["standard_name"] + r["agency"]).lower())]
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
                property_rows = flatten_json(property_data)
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
                st.markdown("**JSON Key / Value**")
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
