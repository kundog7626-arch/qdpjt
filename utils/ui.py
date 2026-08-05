import streamlit as st


def page_intro(eyebrow: str, title: str, description: str):
    st.caption(eyebrow.upper())
    st.header(title)
    st.caption(description)


def status_badge(status: str):
    colors = {"검토 완료": "green", "검토전": "orange", "일치": "green", "불일치": "red", "확인필요": "orange"}
    st.badge(status, color=colors.get(status, "gray"))

