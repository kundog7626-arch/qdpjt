import streamlit as st

from utils.bootstrap import bootstrap

st.set_page_config(page_title="국가규격 관리", page_icon=":material/fact_check:", layout="wide")
bootstrap()

pages = [
    st.Page("app_pages/national_standards.py", title="국가규격", icon=":material/public:"),
    st.Page("app_pages/spec_codes.py", title="규격약호", icon=":material/dataset:"),
    st.Page("app_pages/design_validation.py", title="설계검증", icon=":material/fact_check:"),
    st.Page("app_pages/settings.py", title="기준관리", icon=":material/tune:"),
]
page = st.navigation(pages, position="top")
page.run()
