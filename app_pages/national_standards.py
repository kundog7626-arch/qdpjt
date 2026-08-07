import importlib
import json
from datetime import datetime

import pandas as pd
import pydeck as pdk
import streamlit as st

from utils import crawler as _crawler
from utils import multimodal_pdf_parser as _multimodal_pdf_parser
from utils import pdf_parser as _pdf_parser
from utils.db import DATA_DIR, execute, replace_standards, rows, upsert_standard
from utils.geo import REVIEW_CLEAR_COLOR, REVIEW_PENDING_COLOR, locate, to_rgb
from utils.spec_mapping import compare_grade_to_codes

_crawler = importlib.reload(_crawler)
_pdf_parser = importlib.reload(_pdf_parser)
_multimodal_pdf_parser = importlib.reload(_multimodal_pdf_parser)
crawl_rule = _crawler.crawl_rule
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


def split_condition_key(name: str) -> tuple[str, str]:
    """Split 'EL (Elongation) [6 이상 16 이하]' into ('EL (Elongation)', '6 이상 16 이하')."""
    text = str(name or "")
    if text.endswith("]") and " [" in text:
        head, _, scope = text.rpartition(" [")
        return head, scope[:-1]
    return text, ""


def property_row(name: str, value: dict) -> dict:
    """Render one property as item / condition / requirement columns."""
    label, scope = split_condition_key(name)
    return {"항목": label, "조건": str(value.get("조건") or scope), "요구값": value.get("raw", "")}


def render_spec_code_detail(detail: dict, item: dict, grade_data: dict, selected_grade: str) -> None:
    """Show one 규격약호's comparison inside its popover, with the apply action."""
    st.markdown(f"**{detail['code']} 상세 비교**")
    st.badge(detail["status"], color="green" if detail["status"] == "검토완료" else "orange")
    st.caption(
        f"품종: {detail.get('product_type') or '-'} · "
        f"PDF 코팅: {', '.join('+' + value for value in detail.get('coatings', [])) or '-'} · "
        f"{detail['standard_name']} · {detail['reason']}"
    )
    if detail["details"]:
        comparison_frame = pd.DataFrame(detail["details"]).rename(columns={
            "설계값": "PDF 추출값",
            "기준값": "규격약호 저장값",
        })
        # Thickness variants are stored as 'EL [6 이상 16 이하]'; show the scope separately
        # so the 설계기준 reads as item + condition + value rather than one long key.
        if "항목" in comparison_frame.columns:
            split = comparison_frame["항목"].apply(split_condition_key)
            comparison_frame.insert(1, "조건", [scope for _, scope in split])
            comparison_frame["항목"] = [label for label, _ in split]
        st.dataframe(
            comparison_frame.style.apply(highlight_comparison_row, axis=1),
            hide_index=True,
            column_config={
                "항목": st.column_config.TextColumn("항목", pinned=True, width="medium"),
                "조건": st.column_config.TextColumn("조건", width="small"),
                "PDF 추출값": st.column_config.TextColumn("PDF 추출값", width="small"),
                "규격약호 저장값": st.column_config.TextColumn("규격약호 저장값", width="small"),
                "결과": st.column_config.TextColumn("비교 결과"),
                "판정근거": st.column_config.TextColumn("판정 근거", width="medium"),
            },
        )
    else:
        extracted_rows = [
            {
                "항목": f"{category}.{property_row(key, value)['항목']}",
                "조건": property_row(key, value)["조건"],
                "PDF 추출값": value.get("raw", ""),
                "규격약호 저장값": "",
                "비교 결과": "검토필요",
            }
            for category in ("성분", "기계적 특성")
            for key, value in grade_data.get(category, {}).items()
        ]
        if extracted_rows:
            st.dataframe(
                pd.DataFrame(extracted_rows).style.apply(highlight_comparison_row, axis=1),
                hide_index=True,
            )
        st.warning("기존 규격약호에 비교 가능한 상세 기준값이 없어 검토가 필요합니다.")
    if detail.get("extracted") and st.button(
        "국가규격 추출값을 이 규격약호에 저장",
        icon=":material/save:",
        type="primary",
        key=f"apply_extracted_{item['id']}_{detail['id']}_{selected_grade}",
    ):
        now = datetime.now().isoformat(timespec="seconds")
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
            (json.dumps(detail["extracted"], ensure_ascii=False), item["id"],
             json.dumps(matched_details, ensure_ascii=False), now, detail["id"]),
        )
        st.session_state[f"applied_spec_{item['id']}"] = detail["code"]
        st.rerun()


# st.dialog rejects an empty title, so a single space leaves the header blank while the
# standard number rendered inside the dialog body acts as the heading.
@st.dialog(" ", width="large")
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
            st.button(
                "",
                icon=":material/close:",
                type="tertiary",
                key=f"cancel_pdf_{item['id']}",
                help="PDF 등록 취소",  # Icon-only button keeps the action discoverable.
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
            # Vision analysis of a long standard runs for minutes; report real page progress
            # instead of an opaque spinner so the reviewer can tell it is still working.
            progress_bar = st.progress(0.0, text="PDF를 이미지로 변환하는 중입니다...")

            def report_progress(page_no: int, total: int, message: str) -> None:
                progress_bar.progress(
                    min(page_no / max(total, 1), 1.0), text=f"{message} · {page_no}/{total}페이지"
                )

            text, analysis = extract_pdf_multimodal(uploaded, progress=report_progress)
            progress_bar.empty()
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
    # Page count is derived from the PDF, so it is shown read-only in the same field style.
    c3.text_input("페이지", str(analysis.get("page_count", "-")), disabled=True, key=f"pages_{cache_key}")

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
    if grade_data.get("coatings"):
        st.caption(
            "PDF 코팅 기호: " + ", ".join(f"+{value}" for value in grade_data["coatings"])
            + " · 비교 품종 매핑: Z→FG, ZF→FA, ZM→HA, AZ→HE"
        )

    left, right = st.columns(2)
    for column, category, empty_message in (
        (left, "성분", "추출된 성분 값 없음"),
        (right, "기계적 특성", "추출된 특성 값 없음"),
    ):
        with column:
            st.markdown(f"**{'성분' if category == '성분' else '기계적 특성 / 재질 특성'}**")
            frame = pd.DataFrame([
                property_row(name, value) for name, value in grade_data.get(category, {}).items()
            ])
            if frame.empty:
                st.caption(empty_message)
            else:
                st.dataframe(
                    frame,
                    hide_index=True,
                    column_config={
                        "항목": st.column_config.TextColumn("항목", width="medium"),
                        "조건": st.column_config.TextColumn("조건", width="medium"),
                        "요구값": st.column_config.TextColumn("요구값", width="small"),
                    },
                )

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
            "PDF 코팅": ", ".join(f"+{value}" for value in result.get("coatings", [])),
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
        if mapping_event.selection.rows:
            # Streamlit forbids a dialog inside a dialog, so the detail opens as a bordered
            # panel over the list rather than a floating modal. Re-click the row to close it.
            with st.container(border=True):
                render_spec_code_detail(
                    comparisons[mapping_event.selection.rows[0]], item, grade_data, selected_grade
                )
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


all_standards = rows("SELECT * FROM standards ORDER BY updated_at DESC")
counts_by_country: dict[str, dict[str, int]] = {}
for row in all_standards:
    bucket = counts_by_country.setdefault(row["country"], {"total": 0, "pending": 0, "done": 0})
    bucket["total"] += 1
    if row["status"] == "검토 완료":
        bucket["done"] += 1
    else:
        bucket["pending"] += 1

MAP_LAYER_ID = "standard-systems"


def render_world_map(countries: list[str]) -> None:
    """Draw one dot per standard system; hovering names it and clicking selects it."""
    points = []
    for country in countries:
        place = locate(country)
        if not place:
            continue
        counts = counts_by_country.get(country, {"total": 0, "pending": 0, "done": 0})
        pending = counts["pending"]
        points.append({
            "system": country,
            "country": place["name"],
            "lat": place["lat"],
            "lon": place["lon"],
            "tooltip": f"{country} · {place['name']} · 검토전 {pending}건 / 전체 {counts['total']}건",
            "color": to_rgb(REVIEW_PENDING_COLOR if pending else REVIEW_CLEAR_COLOR),
        })
    if not points:
        st.info("지도에 표시할 규격 체계가 없습니다. 기준관리에서 먼저 등록해주세요.")
        return

    layer = pdk.Layer(
        "ScatterplotLayer",
        id=MAP_LAYER_ID,  # on_select requires every layer to carry an id.
        data=points,
        get_position=["lon", "lat"],
        get_fill_color="color",
        get_radius=260000,
        radius_min_pixels=5,
        radius_max_pixels=9,
        pickable=True,
        auto_highlight=True,
    )
    deck = pdk.Deck(
        layers=[layer],
        initial_view_state=pdk.ViewState(latitude=32, longitude=65, zoom=0.5),
        tooltip={"text": "{tooltip}"},
        map_style=None,  # Let Streamlit pick the basemap that matches the theme.
    )
    event = st.pydeck_chart(
        deck,
        width="stretch",
        height=250,
        selection_mode="single-object",
        on_select="rerun",
        key="standard_system_map",
    )
    picked = (event.selection or {}).get("objects", {}).get(MAP_LAYER_ID, [])
    if picked:
        clicked = picked[0].get("system")
        # Apply a click only when it changes, so the sticky map selection does not
        # keep overriding the segmented control on every rerun.
        if clicked and st.session_state.get("map_last_pick") != clicked:
            st.session_state["map_last_pick"] = clicked
            st.session_state["national_standard_country"] = clicked
            st.rerun()
    st.caption(":red[●] 검토 필요 · :green[●] 검토할 규격 없음")


st.header("국가규격")

configured_rules = rows("SELECT * FROM crawl_rules ORDER BY id")
if not configured_rules:
    st.info("기준관리에서 국가규격 체계와 웹사이트를 먼저 등록해주세요.")
else:
    configured_countries = [rule["country"] for rule in configured_rules]
    rule_by_country = {rule["country"]: rule for rule in configured_rules}
    default_country = "KS" if "KS" in configured_countries else configured_countries[0]

    map_panel, control_panel = st.columns([2, 3], vertical_alignment="top")
    with map_panel:
        # Both panels stretch to the taller column so their borders line up.
        with st.container(border=True, height="stretch"):
            # Runs before the segmented control below, so a map click applies this rerun.
            render_world_map(configured_countries)

    with control_panel:
        with st.container(border=True, height="stretch"):
            with st.container(horizontal=True, vertical_alignment="bottom"):
                selected_country = st.segmented_control(
                    "규격 체계",
                    configured_countries,
                    default=default_country,
                    key="national_standard_country",
                )
                selected_country = selected_country or default_country
                selected_rule = rule_by_country[selected_country]
                source_url = (selected_rule.get("source_url") or _crawler.KSSN_URL).strip()
                if st.button("지금 크롤링", icon=":material/sync:", type="primary", key="crawl_selected_standard"):
                    if not selected_rule.get("enabled", 1):
                        st.warning("기준관리에서 해당 규격 체계가 비활성화되어 있습니다.")
                    else:
                        try:
                            # A full run takes minutes; show which keyword is being fetched.
                            crawl_progress = st.progress(0.0, text=f"{selected_country} 수집 준비 중...")

                            def report_crawl(index: int, total: int, term: str) -> None:
                                crawl_progress.progress(
                                    min(index / max(total, 1), 1.0),
                                    text=f"'{term}' 검색 중 · 키워드 {index + 1}/{total}",
                                )

                            found, failed_terms = crawl_rule(
                                {**selected_rule, "source_url": source_url}, progress=report_crawl
                            )
                            crawl_progress.empty()
                            if found and not failed_terms:
                                # Clean replace: drops rows that no longer match the criteria.
                                removed, protected = replace_standards(selected_country, found)
                                message = f"{len(found)}건 수집 · 이전 {removed}건 정리"
                                if protected:
                                    message += f" · 검토중 {protected}건 보존"
                            else:
                                # An incomplete or empty crawl must not wipe existing records.
                                for found_item in found:
                                    upsert_standard(found_item)
                                message = f"{len(found)}건 수집"
                            if failed_terms:
                                # Without this the run looks successful even when most keywords were dropped.
                                message += (
                                    f" · 키워드 {len(failed_terms)}건 실패({', '.join(failed_terms)})"
                                    " · 수집이 불완전해 이전 기록을 지우지 않았습니다"
                                )
                            execute(
                                "UPDATE crawl_rules SET last_run=?,last_result=? WHERE country=?",
                                (datetime.now().isoformat(timespec="seconds"), message, selected_country),
                            )
                            # st.rerun() discards anything rendered now, so carry it across.
                            st.session_state["crawl_message"] = (message, bool(failed_terms))
                            st.rerun()
                        except RuntimeError as exc:
                            execute(
                                "UPDATE crawl_rules SET last_run=?,last_result=? WHERE country=?",
                                (datetime.now().isoformat(timespec="seconds"), "네트워크 차단", selected_country),
                            )
                            st.error(str(exc), icon=":material/wifi_off:")
                        except Exception as exc:
                            st.error(f"수집 처리 오류: {exc}")

            st.subheader("등록 국가규격")
            standards = rows(
                "SELECT * FROM standards WHERE country=? ORDER BY updated_at DESC", (selected_country,)
            )
            selected_counts = counts_by_country.get(
                selected_country, {"total": 0, "pending": 0, "done": 0}
            )
            with st.container(horizontal=True):
                st.metric(f"{selected_country} 수집 규격", selected_counts["total"], border=True)
                st.metric(f"{selected_country} 검토전", selected_counts["pending"], border=True)
                st.metric(f"{selected_country} 검토 완료", selected_counts["done"], border=True)
                st.metric(
                    f"{selected_country} PDF 연결",
                    sum(bool(row["pdf_name"]) for row in standards),
                    border=True,
                )

    crawl_message = st.session_state.pop("crawl_message", None)
    if crawl_message:
        text, has_failures = crawl_message
        (st.warning if has_failures else st.success)(text)

    if standards:
        # A collected system runs to a few hundred rows, so the list needs the same
        # filtering the 규격약호 screen already has.
        with st.container(horizontal=True, vertical_alignment="bottom"):
            number_query = st.text_input(
                "규격번호 검색", placeholder="예: 3506", key=f"filter_no_{selected_country}"
            )
            title_query = st.text_input(
                "제목 검색", placeholder="예: 냉간 압연", key=f"filter_title_{selected_country}"
            )
            status_choice = st.selectbox(
                "상태", ["전체", "검토전", "검토 완료"], key=f"filter_status_{selected_country}"
            )
            pdf_choice = st.selectbox(
                "PDF", ["전체", "연결됨", "미연결"], key=f"filter_pdf_{selected_country}"
            )

        def matches(record: dict) -> bool:
            if number_query.strip() and number_query.strip().casefold() not in (record["standard_no"] or "").casefold():
                return False
            if title_query.strip() and title_query.strip().casefold() not in (record["title"] or "").casefold():
                return False
            if status_choice != "전체" and record["status"] != status_choice:
                return False
            if pdf_choice == "연결됨" and not record["pdf_name"]:
                return False
            if pdf_choice == "미연결" and record["pdf_name"]:
                return False
            return True

        standards = [record for record in standards if matches(record)]
        if not standards:
            st.info("검색 조건에 맞는 국가규격이 없습니다.")
            st.stop()
        table = pd.DataFrame(standards)[[
            "country", "standard_no", "revision", "title", "published_date", "publisher", "status", "pdf_name"
        ]]
        table.columns = ["구분", "규격번호", "개정", "제목", "발행일", "발행기관", "상태", "PDF"]
        st.caption(f"{len(standards):,}건 표시")
        event = st.dataframe(
            table,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=f"registered_standards_{selected_country}",
        )
        st.caption("행을 클릭하면 PDF 등록 및 규격약호 비교 팝업이 열립니다.")
        if event.selection.rows:
            review_standard(standards[event.selection.rows[0]])
    else:
        st.info(f"등록된 {selected_country} 국가규격이 없습니다.")
