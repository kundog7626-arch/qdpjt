from __future__ import annotations

import re
import time
from typing import Callable, NamedTuple
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

KSSN_URL = "https://www.kssn.net/ks/cate.do"
KSSN_SEARCH_URL = "https://www.kssn.net/front/search/list.do"
# KSSN defaults to 20 rows per page; pageSize/pageNum let one keyword be read in full.
# 5 pages x 100 rows covers the broadest steel keyword while keeping a UI run under a minute.
KSSN_PAGE_SIZE = 100
KSSN_MAX_PAGES = 5
KSSN_PAGE_DELAY = 0.6
KSSN_RETRIES = 2
# KSSN throttles sustained crawling and then stops answering entirely. Give up on the
# remaining keywords after this many consecutive failures instead of retrying for minutes.
KSSN_FAILURE_LIMIT = 3
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": KSSN_URL,
}


# Auxiliary standards that describe how to test/analyse a product rather than
# the product itself. ICS 77.040 is the "testing of metals" division.
_TEST_STANDARD_PATTERN = re.compile(
    r"시험\s*방법|시험방법|분석\s*방법|측정\s*방법|채취\s*방법|검사\s*방법|시험편|"
    r"test\s*method|method[s]?\s+of\s+(?:test|analysis|measurement|sampling)|"
    r"chemical\s+analys|sampling|test\s+piece",
    re.I,
)
_TEST_ICS_PREFIXES = ("77.040",)
# KSSN lists sales packages beside the standard itself; they duplicate a number already present.
_KSSN_PACKAGE_PATTERN = re.compile(r"인증표준콜렉션|레드라인|영문판|해설서|세트")
# 'KS D 3501(2023 확인)' carries the re-confirmation year inside the number column.
_KSSN_CONFIRM_PATTERN = re.compile(r"\(\s*((?:19|20)\d{2})\s*확인\s*\)")
_SUMMARY_STATUS_PATTERN = re.compile(r"표준상태\s*:\s*([^·]+)")


class CrawlNetworkError(RuntimeError):
    pass


class CrawlResult(NamedTuple):
    """Collected standards plus the keywords whose request failed part-way."""

    items: list[dict]
    failed_terms: list[str]


def _terms(values: str | list[str] | None) -> list[str]:
    if isinstance(values, str):
        return [part.strip() for part in values.split(",") if part.strip()]
    return [str(part).strip() for part in (values or []) if str(part).strip()]


def _symbol_tokens(value: str) -> list[str]:
    """Split 'KS D 3506' into ['ks','d','3506'] so letters and digits compare separately."""
    return [token.casefold() for token in re.findall(r"[A-Za-z]+|\d+", value)]


def _passes_class_symbols(standard_no: str, symbols: list[str]) -> bool:
    """Keep only standards whose leading tokens match a class symbol (KS D, JIS G, EN 10).

    Letter tokens must match exactly, so 'KS D' rejects 'KS F' and 'KS M ISO'.
    A trailing digit token is treated as a series prefix, so 'EN 10' accepts 'EN 10346'.
    """
    if not symbols:
        return True
    target = _symbol_tokens(standard_no)
    compact_no = "".join(target)
    for symbol in symbols:
        wanted = _symbol_tokens(symbol)
        if not wanted:
            continue
        if len(wanted) <= len(target) and all(
            (actual.isdigit() and actual.startswith(token)) if token.isdigit() else actual == token
            for token, actual in zip(wanted, target)
        ):
            return True
        # Unspaced numbers such as 'KSD3506' collapse into one token, so fall back to a
        # compact prefix and require a digit boundary so 'KS D' cannot match 'KSDX 100'.
        compact_symbol = "".join(wanted)
        if compact_no.startswith(compact_symbol):
            rest = compact_no[len(compact_symbol):]
            if not rest or rest[0].isdigit():
                return True
    return False


def _passes_keywords(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    lowered = text.casefold()
    return any(keyword.casefold() in lowered for keyword in keywords)


def _split_kssn_number(standard_no: str) -> tuple[str, str, bool]:
    """Split the KSSN number column into (number, confirmed year, is sales package)."""
    is_package = bool(_KSSN_PACKAGE_PATTERN.search(standard_no))
    cleaned = _KSSN_PACKAGE_PATTERN.sub("", standard_no)
    confirm = _KSSN_CONFIRM_PATTERN.search(cleaned)
    cleaned = _KSSN_CONFIRM_PATTERN.sub("", cleaned)
    return " ".join(cleaned.split()), (confirm.group(1) if confirm else ""), is_package


def _passes_status(status_text: str, wanted: list[str]) -> bool:
    if not wanted:
        return True
    lowered = status_text.casefold()
    return any(status.casefold() in lowered for status in wanted)


def _is_test_standard(text: str, ics_codes: list[str]) -> bool:
    if _TEST_STANDARD_PATTERN.search(text):
        return True
    return any(code.startswith(_TEST_ICS_PREFIXES) for code in ics_codes if code in text)


def _matches(text: str, keywords: list[str], conditions: list[str]) -> bool:
    return _passes_keywords(text, keywords) and _passes_keywords(text, conditions)


def _generic_standard_number(text: str, country: str) -> str:
    """Find a common standard identifier in arbitrary source-page text."""
    pattern = re.compile(
        r"\b(?:ASTM|ISO|JIS|KS|EN|DIN|AS|API|GB|SAE)\s*(?:[A-Z]{1,4}\s*)?\d{2,6}(?:[-./:]\d+[A-Z]?)?\b",
        re.I,
    )
    match = pattern.search(text)
    if match:
        return " ".join(match.group(0).split())
    prefix = re.compile(rf"\b{re.escape(country)}\s*[A-Z]?\s*\d[\w./:-]*\b", re.I)
    match = prefix.search(text)
    return " ".join(match.group(0).split()) if match else ""


def _crawl_generic_source(
    country: str,
    source_url: str,
    keywords: list[str],
    conditions: list[str],
    timeout: int,
    ics_codes: list[str],
    class_symbols: list[str],
    standard_status: list[str],
    include_test_standards: bool,
) -> list[dict]:
    session = requests.Session()
    session.headers.update(_BROWSER_HEADERS)
    try:
        response = session.get(source_url, timeout=(5, timeout))
        response.raise_for_status()
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise CrawlNetworkError(
            f"{country} 웹사이트 연결이 운영체제 또는 방화벽에서 차단되었습니다. 인터넷 접근 권한을 허용한 뒤 재시도하거나 수동 등록을 사용하세요."
        ) from exc
    except requests.RequestException as exc:
        raise CrawlNetworkError(f"{country} 웹사이트 응답 오류: {exc}") from exc

    soup = BeautifulSoup(response.text, "html.parser")
    hits: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add_hit(text: str, cells: list[str], link) -> None:
        if not text or not _matches(text, keywords, conditions):
            return
        standard_no = _generic_standard_number(text, country)
        if not standard_no:
            return
        if not _passes_class_symbols(standard_no, class_symbols):
            return
        if not _passes_status(text, standard_status):
            return
        if not include_test_standards and _is_test_standard(text, ics_codes):
            return
        anchor_text = " ".join(link.get_text(" ", strip=True).split()) if link else ""
        title = cells[1] if len(cells) > 1 else anchor_text or text[:160]
        published_date = ""
        for candidate in cells + [text]:
            date_match = re.search(r"(?:19|20)\d{2}[./-]\d{1,2}(?:[./-]\d{1,2})?", candidate)
            if date_match:
                published_date = date_match.group(0)
                break
        year = re.search(r"(?:19|20)\d{2}", published_date or standard_no)
        source = urljoin(response.url, link.get("href", "")) if link and link.get("href") else response.url
        key = (standard_no.casefold(), published_date)
        if key in seen:
            return
        seen.add(key)
        hits.append({
            "country": country,
            "standard_no": standard_no,
            "revision": year.group(0) if year else "",
            "title": " ".join(title.split()) or standard_no,
            "published_date": published_date,
            "publisher": source_url.split("//", 1)[-1].split("/", 1)[0],
            "summary": text[:500],
            "source_url": source,
            "status": "검토전",
        })

    for tr in soup.select("table tr"):
        cells = [" ".join(cell.get_text(" ", strip=True).split()) for cell in tr.select("th,td")]
        text = " | ".join(cells)
        add_hit(text, cells, tr.select_one("a[href]"))
    for block in soup.select("article, [class*='result'], [class*='item'], [class*='card']"):
        text = " ".join(block.get_text(" ", strip=True).split())
        add_hit(text, [text], block.select_one("a[href]"))
    return hits


def _kssn_search_endpoint(source_url: str | None) -> tuple[str, dict[str, str]]:
    """Return the KSSN search endpoint and preserve configured query filters."""
    url = (source_url or KSSN_SEARCH_URL).strip()
    parsed = urlsplit(url)
    if parsed.netloc and parsed.path.rstrip("/").endswith("/front/search/list.do"):
        fixed_params = {
            key: values[-1]
            for key, values in parse_qs(parsed.query, keep_blank_values=True).items()
            if values
        }
        endpoint = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        return endpoint, fixed_params
    return KSSN_SEARCH_URL, {}


def crawl_kssn(
    country: str,
    keywords: list[str],
    timeout: int = 20,
    search_url: str | None = None,
    ics_codes: list[str] | None = None,
    class_symbols: list[str] | None = None,
    standard_status: list[str] | None = None,
    include_test_standards: bool = True,
    max_pages: int = KSSN_MAX_PAGES,
    progress: Callable[[int, int, str], None] | None = None,
) -> CrawlResult:
    ics_codes = ics_codes or []
    class_symbols = class_symbols or []
    standard_status = standard_status or []
    search_endpoint, fixed_params = _kssn_search_endpoint(search_url)
    # KSSN searches one keyword at a time (OR), so every term is fetched separately and
    # the AND conditions are enforced per row after parsing. ICS codes only widen recall.
    keyword_terms = [k.strip() for k in keywords if k.strip()]
    terms = list(dict.fromkeys([*keyword_terms, *(c.strip() for c in ics_codes if c.strip())])) or [country]
    responses = []
    failures: list[tuple[str, Exception]] = []
    partial: list[str] = []

    # One session keeps the TLS connection alive across pages; reconnecting for every
    # page is what pushes KSSN into read timeouts and silently shrinks a run.
    session = requests.Session()

    def fetch_page(term: str, page: int):
        params = {
            **fixed_params,
            "kwd": term,
            "oldIn": "Y",
            "pageNum": str(page),
            "pageSize": str(KSSN_PAGE_SIZE),
        }
        last_error: Exception | None = None
        for attempt in range(KSSN_RETRIES):
            # The first attempt stays header-free so it matches a plain connectivity
            # check; later attempts add a browser header for perimeter filters.
            headers = {} if attempt == 0 else _BROWSER_HEADERS
            try:
                response = session.get(
                    search_endpoint, params=params, headers=headers, timeout=(5, timeout)
                )
                response.raise_for_status()
                return response
            except requests.RequestException as exc:
                last_error = exc
                if attempt + 1 < KSSN_RETRIES:
                    time.sleep(KSSN_PAGE_DELAY * 2 * (attempt + 1))
        raise last_error

    def fetch_term(term: str) -> list:
        """Walk the paged result set; KSSN returns 20 rows per page unless pageSize is set."""
        pages = []
        for page in range(1, max_pages + 1):
            if responses or pages:
                # KSSN starts refusing rapid-fire requests, which silently shrinks a run.
                time.sleep(KSSN_PAGE_DELAY)
            try:
                response = fetch_page(term, page)
            except requests.RequestException:
                if pages:
                    partial.append(term)
                    break  # Keep the pages already read instead of losing the whole term.
                raise
            pages.append(response)
            soup = BeautifulSoup(response.text, "html.parser")
            row_count = sum(1 for tr in soup.select("table tr") if len(tr.select("td")) >= 7)
            if row_count < KSSN_PAGE_SIZE:
                break
        return pages

    consecutive_failures = 0
    for index, term in enumerate(terms):
        if consecutive_failures >= KSSN_FAILURE_LIMIT:
            # The source has stopped answering; report the rest rather than hanging on each.
            partial.extend(terms[index:])
            break
        if progress:
            progress(index, len(terms), term)
        try:
            responses.extend(fetch_term(term))
            consecutive_failures = 0
        except requests.RequestException as exc:
            # A single malformed/blocked keyword should not discard results from
            # the other configured terms. The caller receives an error only when
            # every term failed, which keeps daily monitoring resilient.
            failures.append((term, exc))
            consecutive_failures += 1
    # Last resort only: every configured term failed for its own reason, so try the system
    # code itself rather than substituting terms that would break the AND conditions.
    # Skipped when the breaker tripped, since the source is already known to be unreachable.
    if not responses and failures and consecutive_failures < KSSN_FAILURE_LIMIT:
        try:
            responses.extend(fetch_term(country))
        except requests.RequestException as exc:
            failures.append((country, exc))
    if not responses and failures:
        first_error = failures[0][1]
        if isinstance(first_error, (requests.ConnectionError, requests.Timeout)):
            failed_terms = ", ".join(term for term, _ in failures)
            raise CrawlNetworkError(
                "국가규격 모니터링 연결이 운영체제 또는 방화벽에서 차단되었습니다. "
                f"실패 키워드: {failed_terms}. 인터넷 접근 권한을 허용한 뒤 재시도하거나 수동 등록을 사용하세요."
            ) from first_error
        raise CrawlNetworkError(f"국가규격 모니터링 응답 오류: {first_error}") from first_error
    hits, seen = [], set()
    # The system name is not always the number prefix: EN is sold on KSSN only as a national
    # adoption ('DIN EN 10346'), so a hardcoded '^EN' would reject every row. When the operator
    # configured 표준분류 기호조건 that is the authority; the country code is just the fallback.
    prefix = None if class_symbols else re.compile(rf"^{re.escape(country)}(?:\s|$)", re.I)
    for response in responses:
        soup = BeautifulSoup(response.text, "html.parser")
        for tr in soup.select("table tr"):
            cells = [" ".join(cell.get_text(" ", strip=True).split()) for cell in tr.select("th,td")]
            if len(cells) < 7 or cells[0].upper() == "NO":
                continue
            publisher, standard_no, title, published_date = cells[1], cells[2], cells[3], cells[4]
            if not standard_no or (prefix and not prefix.search(standard_no)):
                continue
            standard_no, confirmed_year, is_package = _split_kssn_number(standard_no)
            if is_package or not standard_no:
                # A collection/redline entry repeats a number the plain row already carries.
                continue
            # Every configured criterion must hold (AND); a list within one criterion is OR.
            subject = f"{standard_no} {title}"
            if not _passes_class_symbols(standard_no, class_symbols):
                continue
            if not _passes_keywords(subject, keyword_terms):
                continue
            # cells[6] is the KSSN "표준상태" column (표준/구판/폐지).
            if not _passes_status(cells[6], standard_status):
                continue
            if not include_test_standards and _is_test_standard(subject, ics_codes):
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
                "summary": (
                    f"판매상태: {cells[5]} · 표준상태: {cells[6]}"
                    + (f" · {confirmed_year} 확인" if confirmed_year else "")
                ),
                "source_url": source_url,
                "status": "검토전",
            })
    return CrawlResult(hits, [term for term, _ in failures] + partial)


def crawl_standard_source(
    country: str,
    source_url: str | None,
    keywords: str | list[str] | None,
    conditions: str | list[str] | None = None,
    timeout: int = 20,
    ics_codes: str | list[str] | None = None,
    class_symbols: str | list[str] | None = None,
    standard_status: str | list[str] | None = None,
    include_test_standards: bool = True,
    progress: Callable[[int, int, str], None] | None = None,
) -> CrawlResult:
    """Collect a configured standard system, using KSSN or generic HTML extraction."""
    url = (source_url or KSSN_URL).strip()
    keyword_terms = _terms(keywords)
    condition_terms = _terms(conditions)
    ics_terms = _terms(ics_codes)
    symbol_terms = _terms(class_symbols)
    status_terms = _terms(standard_status)
    if "kssn.net" in url.casefold():
        return crawl_kssn(
            country, keyword_terms, timeout=timeout, search_url=url,
            ics_codes=ics_terms, class_symbols=symbol_terms,
            standard_status=status_terms, include_test_standards=include_test_standards,
            progress=progress,
        )
    return CrawlResult(
        _crawl_generic_source(
            country, url, keyword_terms, condition_terms, timeout,
            ics_terms, symbol_terms, status_terms, include_test_standards,
        ),
        [],
    )


def rule_mismatch_reason(standard_no: str, summary: str, rule: dict) -> str:
    """Return why an already stored standard fails a rule's criteria, or '' when it matches."""
    if not _passes_class_symbols(standard_no, _terms(rule.get("class_symbols"))):
        return "표준분류 기호조건 불일치"
    # Read the value out of '판매상태: 판매 · 표준상태: 구판'; the label itself
    # contains '표준', so matching against the whole summary would never fail.
    match = _SUMMARY_STATUS_PATTERN.search(summary)
    if not match:
        return ""
    if not _passes_status(match.group(1).strip(), _terms(rule.get("standard_status"))):
        return "규격 상태 불일치"
    return ""


def crawl_rule(
    rule: dict,
    timeout: int = 20,
    progress: Callable[[int, int, str], None] | None = None,
) -> CrawlResult:
    """Run one configured crawl_rules row through the criteria it stores."""
    return crawl_standard_source(
        rule["country"],
        rule.get("source_url"),
        rule.get("keywords", ""),
        rule.get("conditions", ""),
        timeout=timeout,
        progress=progress,
        ics_codes=rule.get("ics_codes", ""),
        class_symbols=rule.get("class_symbols", ""),
        standard_status=rule.get("standard_status", ""),
        include_test_standards=bool(rule.get("include_test_standards", 1)),
    )
