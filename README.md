# 품질설계 Agent

철강 국가규격 수집, 규격약호 관리, 설계결과 적합성 검증을 위한 Streamlit 앱입니다.

## 실행

```powershell
python -m pip install -r requirements.txt
python -m streamlit run streamlit_app.py
```

최초 실행 시 `spec_codes_source.xlsx`의 1,547개 규격약호를 SQLite DB에 적재합니다.

## 매일 수집

Windows 작업 스케줄러에서 아래 명령을 기준관리 화면에 지정한 시각으로 매일 실행하도록 등록합니다.

```powershell
python scheduled_crawl.py
```

KSSN의 공개 페이지 구조가 변경되거나 로그인/구매 권한이 필요한 원문에는 접근하지 않습니다. PDF는 정당한 사용 권한이 있는 문서를 사용자가 직접 등록하고, 자동 추출 결과는 검토 완료 전까지 규격약호에 반영되지 않습니다.

## 데이터 흐름

1. 기준관리에서 KS/JIS/EN 키워드와 조건을 관리합니다.
2. 국가규격에서 신규 메타데이터를 수집하고 PDF를 등록합니다.
3. pypdf가 추출한 요구특성을 담당자가 확인·수정한 후 규격약호에 반영합니다.
4. 설계검증에서 EN54D형 문서를 올리면 설계서의 `규격` 행만 최신 규격약호 기준과 비교합니다.
