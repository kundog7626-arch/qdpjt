from datetime import datetime

import pandas as pd
import streamlit as st

from utils.db import connect, replace_steel_terms, rows
from utils.excel_parser import parse_steel_terms

with st.container(horizontal=True, vertical_alignment="center"):
    st.header("기준관리")
    with st.popover("철강용어 업데이트", icon=":material/dictionary:"):
        term_upload = st.file_uploader(
            "철강산업 용어 동의어 매핑사전",
            type=["xlsx"],
            key="steel_term_upload",
        )
        if term_upload and st.button("용어 사전 적용", type="primary", icon=":material/save:"):
            try:
                term_frame = parse_steel_terms(term_upload)
                columns = [
                    "group_id", "category", "canonical_term", "definition", "alias",
                    "normalized_alias", "language_type", "synonym_count",
                ]
                count = replace_steel_terms(
                    list(term_frame[columns].itertuples(index=False, name=None)),
                    term_upload.name,
                )
                st.success(f"철강용어 {count:,}개 표기를 업데이트했습니다.")
                st.rerun()
            except Exception as exc:
                st.error(f"철강용어 업데이트 실패: {exc}")

term_stats = rows(
    """SELECT COUNT(*) AS aliases, COUNT(DISTINCT group_id) AS groups,
              MAX(updated_at) AS updated_at, MAX(source_file) AS source_file FROM steel_terms"""
)[0]
with st.container(horizontal=True):
    st.metric("용어 표기", f"{term_stats['aliases']:,}", border=True)
    st.metric("개념 그룹", f"{term_stats['groups']:,}", border=True)
    st.metric("최근 용어 업데이트", term_stats["updated_at"] or "-", border=True)

rules = rows("SELECT * FROM crawl_rules ORDER BY CASE country WHEN 'KS' THEN 1 WHEN 'JIS' THEN 2 ELSE 3 END")
edited = st.data_editor(
    pd.DataFrame(rules)[["country", "enabled", "keywords", "conditions", "schedule_time", "last_run", "last_result"]],
    hide_index=True, disabled=["country", "last_run", "last_result"], key="rules_editor",
    column_config={
        "country": st.column_config.TextColumn("규격 체계"),
        "enabled": st.column_config.CheckboxColumn("사용"),
        "keywords": st.column_config.TextColumn("키워드(쉼표 구분)", width="large"),
        "conditions": st.column_config.TextColumn("추가 조건"),
        "schedule_time": st.column_config.TextColumn("매일 실행 시각"),
        "last_run": st.column_config.DatetimeColumn("최근 실행"),
        "last_result": st.column_config.TextColumn("최근 결과"),
    })
if st.button("수집 기준 저장", type="primary", icon=":material/save:"):
    with connect() as con:
        for _, r in edited.iterrows():
            con.execute("UPDATE crawl_rules SET enabled=?,keywords=?,conditions=?,schedule_time=? WHERE country=?",
                        (int(r["enabled"]), r["keywords"], r["conditions"], r["schedule_time"], r["country"]))
    st.success("수집 기준을 저장했습니다.")

with st.container(border=True):
    st.subheader("운영 원칙")
    st.markdown("""
    - PDF 원문에서 읽지 못한 값은 생성하지 않고 ‘확인필요’로 남깁니다.
    - 서로 다른 규격/개정의 요구값을 자동 혼용하지 않습니다.
    - 규격약호 반영은 담당자의 ‘검토 완료’ 동작 이후에만 수행합니다.
    - 원문 PDF와 추출 JSON, 검증 이력을 함께 보존합니다.
    """)
