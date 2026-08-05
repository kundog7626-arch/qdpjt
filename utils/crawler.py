from __future__ import annotations

import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

KSSN_URL = "https://www.kssn.net/ks/cate.do"
KSSN_SEARCH_URL = "https://www.kssn.net/front/search/list.do"


class CrawlNetworkError(RuntimeError):
    pass


def crawl_kssn(country: str, keywords: list[str], timeout: int = 20) -> list[dict]:
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 QualityStandardMonitor/1.1", "Accept": "text/html"})
    terms = [k.strip() for k in keywords if k.strip()] or [country]
    responses = []
    try:
        for term in terms:
            response = session.get(
                KSSN_SEARCH_URL,
                params={"CATAGORY": "TOTAL", "kwd": term, "oldIn": "Y"},
                timeout=(5, timeout),
            )
            response.raise_for_status()
            responses.append(response)
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise CrawlNetworkError(
            "KSSN 연결이 운영체제 또는 방화벽에서 차단되었습니다. 인터넷 접근 권한을 허용한 뒤 재시도하거나 수동 등록을 사용하세요."
        ) from exc
    except requests.RequestException as exc:
        raise CrawlNetworkError(f"KSSN 응답 오류: {exc}") from exc
    hits, seen = [], set()
    prefix = re.compile(rf"^{re.escape(country)}(?:\s|$)", re.I)
    for response in responses:
        soup = BeautifulSoup(response.text, "html.parser")
        for tr in soup.select("table tr"):
            cells = [" ".join(cell.get_text(" ", strip=True).split()) for cell in tr.select("th,td")]
            if len(cells) < 7 or cells[0].upper() == "NO":
                continue
            publisher, standard_no, title, published_date = cells[1], cells[2], cells[3], cells[4]
            if not standard_no or not prefix.search(standard_no):
                continue
            link = tr.select_one("a[onclick*='location.href']")
            onclick = link.get("onclick", "") if link else ""
            path_match = re.search(r"location\.href=['\"]([^'\"]+)", onclick)
            source_url = urljoin(response.url, path_match.group(1)) if path_match else response.url
            year = re.search(r"(?:19|20)\d{2}", published_date)
            key = (country, standard_no.upper(), published_date)
            if key in seen:
                continue
            seen.add(key)
            hits.append({
                "country": country,
                "standard_no": standard_no,
                "revision": year.group(0) if year else "",
                "title": title or standard_no,
                "published_date": published_date,
                "publisher": publisher,
                "summary": f"판매상태: {cells[5]} · 표준상태: {cells[6]}",
                "source_url": source_url,
                "status": "검토전",
            })
    return hits
