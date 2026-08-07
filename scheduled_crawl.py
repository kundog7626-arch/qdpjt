"""Run once from Windows Task Scheduler or cron for the configured daily crawl."""
from datetime import datetime

from utils.bootstrap import bootstrap
from utils.crawler import crawl_rule
from utils.db import execute, replace_standards, rows, upsert_standard

bootstrap()
for rule in rows("SELECT * FROM crawl_rules WHERE enabled=1 ORDER BY country"):
    try:
        items, failed_terms = crawl_rule(rule)
        if items and not failed_terms:
            removed, protected = replace_standards(rule["country"], items)
            result = f"{len(items)}건 수집 · 이전 {removed}건 정리"
            if protected:
                result += f" · 검토중 {protected}건 보존"
        else:
            # An incomplete or empty crawl must not wipe existing records.
            for item in items:
                upsert_standard(item)
            result = f"{len(items)}건 수집"
        if failed_terms:
            result += (
                f" · 키워드 {len(failed_terms)}건 실패({', '.join(failed_terms)})"
                " · 수집이 불완전해 이전 기록을 지우지 않았습니다"
            )
    except Exception as exc:
        result = f"실패: {exc}"
    execute("UPDATE crawl_rules SET last_run=?,last_result=? WHERE country=?",
            (datetime.now().isoformat(timespec="seconds"), result, rule["country"]))
    print(rule["country"], result)
