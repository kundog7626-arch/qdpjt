"""Run once from Windows Task Scheduler or cron for the configured daily crawl."""
from datetime import datetime

from utils.bootstrap import bootstrap
from utils.crawler import crawl_kssn
from utils.db import execute, rows, upsert_standard

bootstrap()
for rule in rows("SELECT * FROM crawl_rules WHERE enabled=1 ORDER BY country"):
    try:
        items = crawl_kssn(rule["country"], [x.strip() for x in rule["keywords"].split(",")])
        for item in items:
            upsert_standard(item)
        result = f"{len(items)}건 수집"
    except Exception as exc:
        result = f"실패: {exc}"
    execute("UPDATE crawl_rules SET last_run=?,last_result=? WHERE country=?",
            (datetime.now().isoformat(timespec="seconds"), result, rule["country"]))
    print(rule["country"], result)

