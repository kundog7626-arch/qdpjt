import importlib
import json
from datetime import datetime

import pandas as pd
import streamlit as st

from utils import crawler as _crawler
from utils import multimodal_pdf_parser as _multimodal_pdf_parser
from utils import pdf_parser as _pdf_parser
from utils.db import DATA_DIR, execute, rows, upsert_standard
from utils.spec_mapping import compare_grade_to_codes

_crawler = importlib.reload(_crawler)
_pdf_parser = importlib.reload(_pdf_parser)
_multimodal_pdf_parser = importlib.reload(_multimodal_pdf_parser)
crawl_kssn = _crawler.crawl_kssn
extract_pdf = _pdf_parser.extract_pdf
extract_pdf_multimodal = _multimodal_pdf_parser.extract_pdf_multimodal


def highlight_comparison_row(row):
    """Emphasize only values and verdicts that need reviewer attention."""
    result = row.get("결과", row.get("비교 결과", ""))
    if result == "일치":
        return [""] * len(row)
    color = "#d32f2f" if result == "불일치" else "#e65100"
    emphasized = {"PDF 추출값", "규격약호 저장값", "결과", "비교 결과"}
    return [f"color: {color}; font-weight: 700" if column in emphasized else "" for column in row.index]


@st.dialog("PDF Grade별 분석 및 규격약호 비교", width="large")
def review_standard(item: dict):
    st.markdown(f"**{item['standard_no']}** · {item['title']}")
    st.caption(f"개정 {item['revision'] or '-'} · {item['publisher']} · {item['published_date'] or '-'}")
    applied_code = st.session_state.pop(f"applied_spec_{item['id']}", None)
    if applied_code:
        st.success(f"{applied_code} 규격약호에 국가규격 추출값을 저장했습니다.")

    analysis_key = f"pdf_analysis_{item['id']}"
    text_key = f"pdf_text_{item['id']}"
    uploader_key = f"standard_pdf_{item['id']}"

    def cancel_pdf_registration():
        pdf_name = item.get("pdf_name") or ""
        source = DATA_DIR / "pdfs" / f"{item['id']}_{pdf_name}"
        if pdf_name and source.exists():
            trash = DATA_DIR / "trash"
            trash.mkdir(parents=True, exist_ok=True)
            destination = trash / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{source.name}"
            source.replace(destination)
        execute(
            "UPDATE standards SET requirements_json='{}',pdf_name='',status='검토전',updated_at=? WHERE id=?",
            (datetime.now().isoformat(timespec="seconds"), item["id"]),
        )
        execute(
            """UPDATE spec_codes SET standard_id=NULL,review_status='검토필요',comparison_json='{}',updated_at=?
               WHERE standard_id=?""",
            (datetime.now().isoformat(timespec="seconds"), item["id"]),
        )
        for key in (analysis_key, text_key, uploader_key, "pdf_cache_key"):
            st.session_state.pop(key, None)

    has_previous_result = bool(item.get("pdf_name") or st.session_state.get(analysis_key, {}).get("grades"))
    if has_previous_result:
        with st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="right"):
            st.caption(f"등록 PDF: {item.get('pdf_name') or '저장 전 업로드'}")
            st.button(
                "PDF 등록 취소",
                icon=":material/close:",
                type="tertiary",
                key=f"cancel_pdf_{item['id']}",
                on_click=cancel_pdf_registration,
            )

    uploaded = st.file_uploader(
        "국가규격 PDF",
        type=["pdf"],
        key=uploader_key,
        label_visibility="collapsed",
    )
    vision_consent = False
    if uploaded:
        vision_consent = st.checkbox(
            "멀티모달 분석을 위해 PDF의 표 페이지 이미지가 OpenAI API로 전송되는 것에 동의합니다.",
            key=f"vision_consent_{item['id']}_{uploaded.name}_{uploaded.size}",
        )
        if not vision_consent:
            st.info("동의 후 PDF 이미지 변환 및 Grade 추출이 시작됩니다.")
            return
    saved_analysis = {}
    try:
        saved_analysis = json.loads(item.get("requirements_json") or "{}")
    except json.JSONDecodeError:
        pass

    session_analysis = st.session_state.get(analysis_key, {})
    if uploaded:
        cache_key = f"{item['id']}:{uploaded.name}:{uploaded.size}:{_pdf_parser.PARSER_VERSION}"
    elif session_analysis.get("grades"):
        cache_key = f"session:{item['id']}:{st.session_state.get('pdf_cache_key', '')}"
    else:
        cache_key = f"saved:{item['id']}:{item.get('updated_at', '')}"

    if uploaded and vision_consent and st.session_state.get("pdf_cache_key") != cache_key:
        try:
            with st.spinner("규격번호, 개정년도, Grade별 요구특성을 추출하는 중입니다..."):
                text, analysis = extract_pdf_multimodal(uploaded)
            st.session_state.pdf_cache_key = cache_key
            st.session_state[analysis_key] = analysis
            st.session_state[text_key] = text
        except Exception as exc:
            st.error(f"PDF 분석 실패: {exc}")
            return
    elif not uploaded and session_analysis.get("grades"):
        st.session_state[analysis_key] = session_analysis
        st.session_state.setdefault(text_key, "")
        st.info("마지막으로 추출한 결과를 표시합니다. 결과 저장을 누르면 DB에 영구 보존됩니다.")
    elif not uploaded and saved_analysis.get("grades"):
        st.session_state[analysis_key] = saved_analysis
        st.session_state.setdefault(text_key, "")
        st.info(f"마지막 저장 결과를 표시합니다. 등록 PDF: {item.get('pdf_name') or '-'}")
    elif not uploaded:
        st.info("PDF를 올리면 Grade별 분석과 규격약호 비교를 시작합니다.")
        return

    analysis = st.session_state[analysis_key]
    if analysis.get("extraction_method") == "table+multimodal":
        st.caption(
            f":material/image_search: 이미지 기반 멀티모달 추출 · "
            f"{analysis.get('vision_model', '-')} · 전체 {analysis.get('rendered_page_count', 0)}페이지 중 "
            f"표 {analysis.get('vision_page_count', 0)}페이지 분석"
        )
    c1, c2, c3 = st.columns([2, 1, 1])
    detected_no = analysis["standard_no"] if analysis["standard_no"] != "미인식" else item["standard_no"]
    detected_revision = analysis["revision"] if analysis["revision"] != "미인식" else item["revision"]
    standard_no = c1.text_input("국가규격번호", detected_no, key=f"std_no_{cache_key}")
    revision = c2.text_input("개정년도", detected_revision, key=f"revision_{cache_key}")
    c3.metric("페이지", analysis.get("page_count", "-"), border=True)
    st.caption("자동 인식 결과를 원문과 대조한 뒤 저장하세요.")

    grades = analysis.get("grades", {})
    if not grades:
        st.warning("Grade를 인식하지 못했습니다. 텍스트형 PDF인지 확인해주세요.")
        return

    grade_names = list(grades)
    selected_grade = st.pills(
        "Grade",
        grade_names,
        default=grade_names[0],
        key=f"grade_{item['id']}",
    )
    grade_data = grades[selected_grade]
    with st.container(horizontal=True):
        st.metric("인식 Grade", len(grades), border=True)
        st.metric("성분 항목", len(grade_data.get("성분", {})), border=True)
        st.metric("재질 특성", len(grade_data.get("기계적 특성", {})), border=True)
        st.metric("근거 행", len(grade_data.get("근거", [])), border=True)

    left, right = st.columns(2)
    with left:
        st.markdown("**성분**")
        chemistry = pd.DataFrame([
            {"항목": name, "요구값": value.get("raw", "")}
            for name, value in grade_data.get("성분", {}).items()
        ])
        if chemistry.empty:
            st.caption("추출된 성분 값 없음")
        else:
            st.dataframe(chemistry, hide_index=True)
    with right:
        st.markdown("**기계적 특성 / 재질 특성**")
        mechanical = pd.DataFrame([
            {
                "항목": name,
                "요구값": value.get("raw", ""),
                "주석 해석": " / ".join(
                    f"{note.get('marker', '')}: {note.get('meaning', '')}" for note in value.get("notes", [])
                ),
            }
            for name, value in grade_data.get("기계적 특성", {}).items()
        ])
        if mechanical.empty:
            st.caption("추출된 특성 값 없음")
        else:
            st.dataframe(mechanical, hide_index=True)

    conditional_rows = [
        {
            "항목": name,
            "적용 조건": condition.get("condition", ""),
            "조건별 요구값": condition.get("raw", ""),
            "보정": condition.get("adjustment", ""),
            "각주": condition.get("footnote", ""),
        }
        for name, value in grade_data.get("기계적 특성", {}).items()
        for condition in value.get("conditions", [])
    ]
    if conditional_rows:
        st.markdown("**주석에 따른 조건별 요구특성**")
        st.dataframe(pd.DataFrame(conditional_rows), hide_index=True)

    with st.expander("추출 근거와 원문 미리보기"):
        if grade_data.get("근거"):
            st.dataframe(pd.DataFrame(grade_data["근거"]), hide_index=True)
        extracted_text = st.session_state.get(text_key, "")
        if extracted_text:
            st.text(extracted_text[:8000])
        else:
            st.caption("원문 미리보기는 최초 업로드 세션에서만 제공됩니다. 저장된 표 추출 결과와 근거 페이지는 유지됩니다.")

    spec_rows = rows("SELECT * FROM spec_codes ORDER BY code")
    comparisons = compare_grade_to_codes(standard_no, selected_grade, grade_data, spec_rows)
    all_comparisons = []
    for grade, data in grades.items():
        all_comparisons.extend(compare_grade_to_codes(standard_no, grade, data, spec_rows))

    st.markdown(f"**{selected_grade} 규격약호 매칭 및 비교 결과**")
    if comparisons:
        summary = pd.DataFrame([{
            "Grade": result["grade"],
            "규격약호": result["code"],
            "품종": result.get("product_type", ""),
            "규격명": result["standard_name"],
            "기관": result["agency"],
            "판정": result["status"],
            "사유": result["reason"],
        } for result in comparisons])
        mapping_event = st.dataframe(
            summary,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=f"mapping_results_{item['id']}_{selected_grade}",
        )
        st.caption("규격약호 행을 선택하면 PDF 추출값과 저장된 규격약호 값을 비교합니다.")
        if mapping_event.selection.rows:
            detail = comparisons[mapping_event.selection.rows[0]]
            st.markdown(f"### {detail['code']} 상세 비교")
            with st.container(horizontal=True):
                st.badge(detail["status"], color="green" if detail["status"] == "검토완료" else "orange")
                st.caption(
                    f"품종: {detail.get('product_type') or '-'} · "
                    f"{detail['standard_name']} · {detail['reason']}"
                )
            if detail["details"]:
                comparison_frame = pd.DataFrame(detail["details"]).rename(columns={
                    "설계값": "PDF 추출값",
                    "기준값": "규격약호 저장값",
                })
                styled_comparison = comparison_frame.style.apply(highlight_comparison_row, axis=1)
                st.dataframe(
                    styled_comparison,
                    hide_index=True,
                    column_config={
                        "항목": st.column_config.TextColumn("항목", pinned=True, width="large"),
                        "PDF 추출값": st.column_config.TextColumn("PDF 추출값", width="medium"),
                        "규격약호 저장값": st.column_config.TextColumn("규격약호 저장값", width="medium"),
                        "결과": st.column_config.TextColumn("비교 결과"),
                        "판정근거": st.column_config.TextColumn("판정 근거", width="large"),
                    },
                )
            else:
                extracted_rows = [
                    {"항목": f"{category}.{key}", "PDF 추출값": value.get("raw", ""), "규격약호 저장값": "", "비교 결과": "검토필요"}
                    for category in ("성분", "기계적 특성")
                    for key, value in grade_data.get(category, {}).items()
                ]
                if extracted_rows:
                    extracted_frame = pd.DataFrame(extracted_rows)
                    st.dataframe(extracted_frame.style.apply(highlight_comparison_row, axis=1), hide_index=True)
                st.warning("기존 규격약호에 비교 가능한 상세 기준값이 없어 검토가 필요합니다.")
            if detail.get("extracted") and st.button(
                "국가규격 추출값을 이 규격약호에 저장",
                icon=":material/save:",
                type="primary",
                key=f"apply_extracted_{item['id']}_{detail['id']}_{selected_grade}",
            ):
                now = datetime.now().isoformat(timespec="seconds")
                stored_json = json.dumps(detail["extracted"], ensure_ascii=False)
                matched_details = [
                    {
                        "항목": key,
                        "설계값": value.get("raw", ""),
                        "기준값": value.get("raw", ""),
                        "결과": "일치",
                        "판정근거": "국가규격 추출값을 규격약호 기준으로 저장",
                    }
                    for key, value in detail["extracted"].items()
                ]
                execute(
                    """UPDATE spec_codes SET properties_json=?,standard_id=?,review_status='검토완료',
                       comparison_json=?,updated_at=? WHERE id=?""",
                    (stored_json, item["id"], json.dumps(matched_details, ensure_ascii=False), now, detail["id"]),
                )
                st.session_state[f"applied_spec_{item['id']}"] = detail["code"]
                st.rerun()
    else:
        st.warning("국가규격번호와 Grade가 모두 일치하는 규격약호를 찾지 못했습니다.")

    if st.button("분석·비교 결과 저장", type="primary", icon=":material/save:", key=f"save_{item['id']}"):
        pdf_name = item.get("pdf_name") or ""
        if uploaded:
            pdf_name = uploaded.name
            target = DATA_DIR / "pdfs" / f"{item['id']}_{uploaded.name}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(uploaded.getvalue())
        for result in all_comparisons:
            execute(
                "UPDATE spec_codes SET standard_id=?,review_status=?,comparison_json=?,updated_at=? WHERE id=?",
                (item["id"], result["status"], json.dumps(result["details"], ensure_ascii=False),
                 datetime.now().isoformat(timespec="seconds"), result["id"]),
            )
        overall = "검토 완료" if all_comparisons and all(r["status"] == "검토완료" for r in all_comparisons) else "검토전"
        execute(
            """UPDATE standards SET standard_no=?,revision=?,published_date=?,requirements_json=?,
               pdf_name=?,status=?,updated_at=? WHERE id=?""",
            (standard_no, revision, revision, json.dumps(analysis, ensure_ascii=False), pdf_name,
             overall, datetime.now().isoformat(timespec="seconds"), item["id"]),
        )
        st.success(f"저장 완료 · 국가규격 상태: {overall} · 규격약호 비교 {len(all_comparisons)}건")
        st.rerun()


st.header("국가규격")

all_standards = rows("SELECT * FROM standards ORDER BY updated_at DESC")
with st.container(horizontal=True):
    st.metric("전체 규격", len(all_standards), border=True)
    st.metric("검토전", sum(row["status"] == "검토전" for row in all_standards), border=True)
    st.metric("검토 완료", sum(row["status"] == "검토 완료" for row in all_standards), border=True)
    st.metric("PDF 연결", sum(bool(row["pdf_name"]) for row in all_standards), border=True)

with st.container(border=True):
    st.subheader("KSSN 수집")
    with st.container(horizontal=True, vertical_alignment="bottom"):
        country = st.segmented_control("규격 체계", ["KS", "JIS", "EN"], default="KS")
        rule_rows = rows("SELECT * FROM crawl_rules WHERE country=?", (country,))
        rule = rule_rows[0] if rule_rows else {"keywords": "", "schedule_time": "07:00", "enabled": 1}
        if st.button("지금 크롤링", icon=":material/sync:", type="primary"):
            if not rule["enabled"]:
                st.warning("기준관리에서 해당 규격 체계가 비활성화되어 있습니다.")
            else:
                try:
                    found = crawl_kssn(country, [value.strip() for value in rule["keywords"].split(",")])
                    for found_item in found:
                        upsert_standard(found_item)
                    message = f"{len(found)}건 수집"
                    execute(
                        "UPDATE crawl_rules SET last_run=?,last_result=? WHERE country=?",
                        (datetime.now().isoformat(timespec="seconds"), message, country),
                    )
                    st.success(message)
                    st.rerun()
                except RuntimeError as exc:
                    execute(
                        "UPDATE crawl_rules SET last_run=?,last_result=? WHERE country=?",
                        (datetime.now().isoformat(timespec="seconds"), "네트워크 차단", country),
                    )
                    st.error(str(exc), icon=":material/wifi_off:")
                except Exception as exc:
                    st.error(f"수집 처리 오류: {exc}")
    st.caption(f"키워드: {rule['keywords'] or '없음'} · 예약 시각: {rule['schedule_time']}")
    with st.expander("네트워크가 차단된 경우 수동 등록"):
        with st.form("manual_standard"):
            c1, c2, c3 = st.columns(3)
            manual_country = c1.selectbox("구분", ["KS", "JIS", "EN"])
            manual_no = c2.text_input("국가규격번호", placeholder="DIN EN 10346")
            manual_revision = c3.text_input("개정년도", placeholder="2015")
            manual_title = st.text_input("제목")
            if st.form_submit_button("규격 등록", type="primary"):
                if not manual_no or not manual_title:
                    st.error("국가규격번호와 제목을 입력해주세요.")
                else:
                    upsert_standard({
                        "country": manual_country,
                        "standard_no": manual_no,
                        "revision": manual_revision,
                        "title": manual_title,
                        "published_date": "",
                        "publisher": "수동 등록",
                        "summary": "",
                        "source_url": "",
                        "status": "검토전",
                    })
                    st.success("수동 등록했습니다.")
                    st.rerun()

st.subheader("등록 국가규격")
standards = rows("SELECT * FROM standards WHERE country=? ORDER BY updated_at DESC", (country,))
if standards:
    table = pd.DataFrame(standards)[[
        "country", "standard_no", "revision", "title", "published_date", "publisher", "status", "pdf_name"
    ]]
    table.columns = ["구분", "규격번호", "개정", "제목", "발행일", "발행기관", "상태", "PDF"]
    event = st.dataframe(
        table,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="registered_standards",
    )
    st.caption("행을 클릭하면 PDF 등록 및 규격약호 비교 팝업이 열립니다.")
    if event.selection.rows:
        review_standard(standards[event.selection.rows[0]])
else:
    st.info(f"등록된 {country} 국가규격이 없습니다.")
