import json
import hashlib
from datetime import datetime

import pandas as pd
import streamlit as st

from utils.db import execute, rows
from utils.excel_parser import flatten_requirements, parse_design_workbook
from utils.llm_term_mapping import resolve_llm_equivalences
from utils.validation import compare_requirements

# 불일치 is red; anything still needing a decision (확인필요/누락) is yellow.
VALIDATION_COLORS = {
    "불일치": "#E5484D",
    "확인필요": "#F0B429",
    "누락": "#F0B429",
}
_EMPHASIZED_COLUMNS = {"결과", "판정", "result", "설계값", "기준값", "판정근거"}


def highlight_validation_row(row):
    """Colour the verdict and the values it was derived from; leave 일치 rows plain."""
    verdict = next((row.get(name) for name in ("결과", "판정", "result") if row.get(name)), "")
    color = VALIDATION_COLORS.get(verdict)
    if not color:
        return [""] * len(row)
    return [
        f"color: {color}; font-weight: 700" if column in _EMPHASIZED_COLUMNS else ""
        for column in row.index
    ]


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
            term_version = max((row.get("updated_at", "") for row in term_rows), default="")
            signature_source = json.dumps(
                [sorted(design), sorted(reference), term_version], ensure_ascii=False
            )
            llm_state_key = f"llm_term_matches_{hashlib.sha256(signature_source.encode('utf-8')).hexdigest()[:20]}"
            if llm_state_key not in st.session_state:
                with st.spinner("용어사전에 없는 항목을 LLM이 보수적으로 검증하고 있습니다..."):
                    st.session_state[llm_state_key] = resolve_llm_equivalences(design, reference, term_rows)
            llm_resolution = st.session_state[llm_state_key]
            if llm_resolution.get("warning"):
                st.warning(llm_resolution["warning"])
            result = compare_requirements(
                design,
                reference,
                term_rows=term_rows,
                term_equivalences=llm_resolution.get("equivalences", {}),
            )
            frame = pd.DataFrame(result)
            failures = int((frame["결과"] == "불일치").sum())
            missing = int((frame["결과"].isin(["누락", "확인필요"])).sum())
            verdict = "불일치" if failures else ("확인필요" if missing else "일치")
            with st.container(horizontal=True):
                st.metric("종합 판정", verdict, border=True)
                st.metric("일치", int((frame["결과"] == "일치").sum()), border=True)
                st.metric("불일치", failures, border=True)
                st.metric("확인필요", missing, border=True)
            # 결과 stays in the table now: it is the column the colour is applied to.
            display_frame = frame.drop(columns=["항목", "용어 매칭", "매칭 방식"], errors="ignore")
            st.dataframe(
                display_frame.style.apply(highlight_validation_row, axis=1),
                hide_index=True,
                column_config={"결과": st.column_config.TextColumn("결과", pinned=True)},
            )
            if llm_resolution.get("matches"):
                with st.expander("LLM이 명확한 동일 용어로 확인한 항목"):
                    llm_frame = pd.DataFrame(llm_resolution["matches"])[[
                        "design_key", "reference_key", "canonical_term", "confidence", "reason"
                    ]].rename(columns={
                        "design_key": "설계 항목",
                        "reference_key": "규격약호 항목",
                        "canonical_term": "확인 용어",
                        "confidence": "확신도",
                        "reason": "동일 근거",
                    })
                    st.dataframe(
                        llm_frame,
                        hide_index=True,
                        column_config={"확신도": st.column_config.NumberColumn(format="%.2f")},
                    )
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
        history_frame = pd.DataFrame(history)[["file_name", "spec_code", "result", "created_at"]]
        history_frame.columns = ["파일명", "규격약호", "판정", "검증일시"]
        st.dataframe(
            history_frame.style.apply(highlight_validation_row, axis=1),
            hide_index=True,
        )
