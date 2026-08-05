import json
from datetime import datetime

import pandas as pd
import streamlit as st

from utils.db import execute, rows
from utils.excel_parser import flatten_requirements, parse_design_workbook
from utils.validation import compare_requirements

st.header("설계검증")
uploaded = st.file_uploader(
    "설계결과 엑셀 업로드",
    type=["xlsx"],
    help="섹션명과 고객/규격/사내/합성 행을 자동 인식합니다.",
    label_visibility="collapsed",
)
if uploaded:
    try:
        parsed = parse_design_workbook(uploaded)
        meta = parsed["metadata"]
        with st.container(horizontal=True):
            st.metric("인식 규격", parsed["spec_code"] or "미인식", border=True)
            st.metric("품종", meta.get("품종", "-"), border=True)
            st.metric("품명", meta.get("품명", "-"), border=True)
            st.metric("섹션", len(parsed["sections"]), border=True)

        codes = rows("SELECT * FROM spec_codes WHERE code=? OR standard_name LIKE ? ORDER BY updated_at DESC",
                     (parsed["spec_code"], f"%{parsed['spec_code'].replace('EN-', '')}%"))
        options = {f"{r['code']} · {r['standard_name']}": r for r in codes}
        if not options:
            all_codes = rows("SELECT * FROM spec_codes ORDER BY code")
            options = {f"{r['code']} · {r['standard_name']}": r for r in all_codes}
            st.warning("자동 매핑 결과가 없습니다. 비교할 규격약호를 직접 선택해주세요.")
        selected = st.selectbox("비교 기준 규격약호", options)
        reference = json.loads(options[selected]["properties_json"] or "{}")
        design = flatten_requirements(parsed["sections"], "규격")
        term_rows = rows("SELECT * FROM steel_terms ORDER BY group_id, alias")
        if not reference:
            st.info("선택한 규격약호에 요구특성이 없습니다. 국가규격 화면에서 PDF 검토를 완료하거나 아래에 기준 JSON을 입력하세요.")
            seed = st.text_area("검증용 기준 JSON", "{}", height=120)
            try:
                reference = json.loads(seed)
            except json.JSONDecodeError:
                st.error("기준 JSON 형식이 올바르지 않습니다.")
        if reference:
            result = compare_requirements(design, reference, term_rows=term_rows)
            frame = pd.DataFrame(result)
            failures = int((frame["결과"] == "불일치").sum())
            missing = int((frame["결과"].isin(["누락", "확인필요"])).sum())
            verdict = "불일치" if failures else ("확인필요" if missing else "일치")
            with st.container(horizontal=True):
                st.metric("종합 판정", verdict, border=True)
                st.metric("일치", int((frame["결과"] == "일치").sum()), border=True)
                st.metric("불일치", failures, border=True)
                st.metric("확인필요", missing, border=True)
            display_frame = frame.drop(columns=["항목", "결과", "용어 매칭"], errors="ignore")
            st.dataframe(display_frame, hide_index=True)
            if st.button("검증 이력 저장", type="primary", icon=":material/save:"):
                execute("INSERT INTO validation_runs(file_name,spec_code,result,details_json,created_at) VALUES(?,?,?,?,?)",
                        (uploaded.name, options[selected]["code"], verdict, json.dumps(result, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")))
                st.success("검증 이력을 저장했습니다.")
        with st.expander("인식된 설계서 구조"):
            st.json(parsed)
    except Exception as exc:
        st.error(f"설계서 분석 실패: {exc}")
else:
    st.info("설계결과 문서를 올리면 규격약호 기준과 비교를 시작합니다.", icon=":material/upload_file:")
    history = rows("SELECT * FROM validation_runs ORDER BY created_at DESC LIMIT 20")
    if history:
        st.subheader("최근 검증 이력")
        st.dataframe(pd.DataFrame(history)[["file_name", "spec_code", "result", "created_at"]], hide_index=True)
