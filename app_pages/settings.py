from datetime import datetime

import pandas as pd
import streamlit as st

from utils.crawler import rule_mismatch_reason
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

def crawl_rule_form(rule: dict | None = None) -> None:
    """One form for both adding and editing; `rule` prefills it for an existing system."""
    editing = rule is not None
    values = rule or {}
    if editing:
        st.caption("규격 체계 이름은 변경할 수 없습니다. 나머지 수집 기준을 수정한 뒤 저장하세요.")
    else:
        st.caption("ASTM처럼 새 기준을 등록하면 국가규격 화면에 해당 기준의 규격 체계가 추가됩니다.")
    with st.form(f"crawl_rule_form_{values.get('country', 'new')}"):
        col1, col2 = st.columns(2)
        country = col1.text_input(
            "규격 체계", value=values.get("country", ""), placeholder="ASTM", disabled=editing,
        )
        source_url = col2.text_input(
            "웹사이트 주소", value=values.get("source_url", "") or "", placeholder="https://www.astm.org/",
        )
        ics = st.text_input(
            "ICS 코드(쉼표 구분)", value=values.get("ics_codes", "") or "", placeholder="77.140.50, 77.140.10",
        )
        col3, col4 = st.columns(2)
        symbols = col3.text_input(
            "표준분류 기호조건", value=values.get("class_symbols", "") or "", placeholder="ASTM A",
        )
        status = col4.text_input(
            "규격 상태", value=values.get("standard_status", "") or "", placeholder="표준",
        )
        keywords = st.text_input(
            "키워드(쉼표 구분)", value=values.get("keywords", "") or "", placeholder="steel, sheet, galvanized",
        )
        col5, col6, col7 = st.columns(3)
        schedule = col5.text_input("매일 실행 시각", value=values.get("schedule_time") or "07:00")
        tests = col6.checkbox("부속 시험 규격 포함", value=bool(values.get("include_test_standards", 1)))
        enabled = col7.checkbox("사용", value=bool(values.get("enabled", 1)))
        if st.form_submit_button("저장", type="primary", icon=":material/save:"):
            country_value = country.strip().upper()
            if not country_value or not source_url.strip():
                st.error("규격 체계와 웹사이트 주소를 입력해주세요.")
            else:
                with connect() as con:
                    con.execute(
                        """INSERT INTO crawl_rules(country,keywords,ics_codes,class_symbols,standard_status,
                             include_test_standards,source_url,enabled,schedule_time)
                           VALUES(?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(country) DO UPDATE SET keywords=excluded.keywords,
                           ics_codes=excluded.ics_codes,class_symbols=excluded.class_symbols,
                           standard_status=excluded.standard_status,
                           include_test_standards=excluded.include_test_standards,
                           source_url=excluded.source_url,
                           enabled=excluded.enabled,schedule_time=excluded.schedule_time""",
                        (country_value, keywords.strip(), ics.strip(), symbols.strip(),
                         status.strip(), int(tests), source_url.strip(),
                         int(enabled), schedule.strip() or "07:00"),
                    )
                st.session_state["crawl_rule_saved"] = country_value
                st.rerun()


# The dialog title is fixed at decoration time, so add and edit get their own wrapper.
@st.dialog("규격 체계 추가", width="large")
def add_crawl_rule_dialog() -> None:
    crawl_rule_form()


@st.dialog("규격 체계 수정", width="large")
def edit_crawl_rule_dialog(rule: dict) -> None:
    crawl_rule_form(rule)


saved_country = st.session_state.pop("crawl_rule_saved", None)
if saved_country:
    st.success(f"{saved_country} 기준을 저장했습니다. 국가규격 화면에 탭이 생성됩니다.")

rules = rows("SELECT * FROM crawl_rules ORDER BY CASE country WHEN 'KS' THEN 1 WHEN 'JIS' THEN 2 ELSE 3 END")
# The 수정 button renders above the table, so it reads the selection this page stored on the
# previous run. Keeping our own copy (by country, not row index) means the button still works
# when the table's own selection state is cleared by an unrelated rerun such as a button click.
selected_country = st.session_state.get("rules_selected_country")
selected_rule = next((rule for rule in rules if rule["country"] == selected_country), None)

with st.container(horizontal=True, vertical_alignment="center"):
    st.subheader("국가규격 수집 기준")
    if st.button("규격 체계 추가", icon=":material/add:", key="open_add_crawl_rule"):
        add_crawl_rule_dialog()
    if st.button(
        "수정",
        icon=":material/edit:",
        type="primary",
        disabled=selected_rule is None,
        key="open_edit_crawl_rule",
    ):
        edit_crawl_rule_dialog(selected_rule)
    st.caption(f"선택: {selected_rule['country']}" if selected_rule else "표에서 수정할 행을 선택하세요.")
st.caption(
    "행을 선택하고 수정을 누르면 등록창과 같은 형식으로 수집 기준을 바꿀 수 있습니다. "
    "ICS 코드(77.140 철강제품 · 77.040 금속시험)는 검색 범위를 넓히고, "
    "표준분류 기호조건과 규격 상태는 수집 결과를 걸러냅니다."
)
rules_frame = pd.DataFrame(rules)[[
    "country", "enabled", "ics_codes", "class_symbols", "keywords",
    "standard_status", "include_test_standards", "last_run", "last_result",
]]
rules_frame["enabled"] = rules_frame["enabled"].astype(bool)
rules_frame["include_test_standards"] = rules_frame["include_test_standards"].astype(bool)
rules_event = st.dataframe(
    rules_frame,
    hide_index=True,
    on_select="rerun",
    selection_mode="single-row",
    key="rules_table",
    column_config={
        "country": st.column_config.TextColumn("규격 체계", pinned=True),
        "enabled": st.column_config.CheckboxColumn("사용"),
        "ics_codes": st.column_config.TextColumn(
            "ICS 코드", width="large", help="쉼표 구분. 예: 77.140.50(평판압연 강재), 77.140.10(열처리강)"),
        "class_symbols": st.column_config.TextColumn(
            "표준분류 기호조건", help="규격번호 접두 조건. 예: KS D, JIS G, EN 10"),
        "keywords": st.column_config.TextColumn("키워드", width="large", help="쉼표 구분 검색어"),
        "standard_status": st.column_config.TextColumn(
            "규격 상태", help="KSSN 표준상태 값. 표준(현행) / 구판 / 폐지 (비우면 전체)"),
        "include_test_standards": st.column_config.CheckboxColumn(
            "부속 시험 규격 포함", help="해제하면 시험방법·분석방법 등 부속 규격을 제외합니다"),
        "last_run": st.column_config.DatetimeColumn("최근 실행"),
        "last_result": st.column_config.TextColumn("최근 결과"),
    })
picked_rows = rules_event.selection.rows
picked_country = rules[picked_rows[0]]["country"] if picked_rows else None
if picked_country and picked_country != selected_country:
    # Publish the selection for the button above, which already rendered this run.
    # Only a non-empty pick updates it: an unrelated rerun (such as pressing a button)
    # can report an empty selection, and clearing it then would disable 수정 mid-click.
    st.session_state["rules_selected_country"] = picked_country
    st.rerun()

with st.expander("기준에 맞지 않는 기존 국가규격 정리", expanded=False):
    st.caption(
        "필터가 적용되기 전에 수집된 규격이 남아 있을 수 있습니다. "
        "현재 기준과 맞지 않는 항목만 골라내며, PDF가 연결되었거나 검토 완료된 규격은 제외합니다."
    )
    stale = []
    for rule in rules:
        for std in rows("SELECT * FROM standards WHERE country=?", (rule["country"],)):
            if std["pdf_name"] or std["status"] == "검토 완료":
                continue
            reason = rule_mismatch_reason(std["standard_no"], std["summary"] or "", rule)
            if reason:
                stale.append({"id": std["id"], "구분": std["country"], "규격번호": std["standard_no"],
                              "제목": std["title"][:50], "사유": reason})
    if not stale:
        st.success("현재 기준과 맞지 않는 국가규격이 없습니다.")
    else:
        st.dataframe(pd.DataFrame(stale).drop(columns=["id"]), hide_index=True)
        st.warning(f"{len(stale)}건이 삭제 대상입니다. 삭제하면 되돌릴 수 없습니다.")
        if st.checkbox(f"위 {len(stale)}건을 삭제하는 데 동의합니다", key="confirm_purge"):
            if st.button("선택 항목 삭제", type="primary", icon=":material/delete:"):
                with connect() as con:
                    con.executemany("DELETE FROM standards WHERE id=?", [(s["id"],) for s in stale])
                st.success(f"{len(stale)}건을 삭제했습니다.")
                st.rerun()

with st.container(border=True):
    st.subheader("운영 원칙")
    st.markdown("""
    - PDF 원문에서 읽지 못한 값은 생성하지 않고 ‘확인필요’로 남깁니다.
    - 서로 다른 규격/개정의 요구값을 자동 혼용하지 않습니다.
    - 규격약호 반영은 담당자의 ‘검토 완료’ 동작 이후에만 수행합니다.
    - 원문 PDF와 추출 JSON, 검증 이력을 함께 보존합니다.
    """)
