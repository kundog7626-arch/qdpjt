from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "quality_design.db"

# Foreign standards live behind KSSN's global search, one subcategory per publisher.
# KSSN has no standalone 'EN' category — European standards are sold only as national
# adoptions, so the EN system is collected through DIN EN and filtered on that prefix.
_KSSN_GLOBAL = (
    "https://www.kssn.net/front/search/list.do"
    "?globalYn=Y&callLoc=Y&category=TOTAL&searchSubcategory="
)

# Steel-product monitoring criteria seeded for each standard system.
# ICS 77.140 is iron/steel products, 77.040 is testing of metals.
STEEL_CRAWL_DEFAULTS = {
    "KS": {
        "keywords": "강판, 강대, 냉연, 열연, 용융아연도금, 표면처리 강판",
        "ics_codes": "77.140.50, 77.140.10, 77.140.20, 77.140.65, 77.140.70",
        "class_symbols": "KS D",
        "standard_status": "표준",
        "include_test_standards": 1,
        "source_url": "https://www.kssn.net/ks/cate.do",
    },
    "JIS": {
        "keywords": "steel, sheet, strip, cold-rolled, hot-dip galvanized",
        "ics_codes": "77.140.50, 77.140.10, 77.140.20, 77.140.70",
        "class_symbols": "JIS G",
        "standard_status": "표준",
        "include_test_standards": 1,
        "source_url": _KSSN_GLOBAL + "JIS",
    },
    "EN": {
        "keywords": "steel, sheet, strip, coated",
        "ics_codes": "77.140.50, 77.140.10, 77.140.30, 77.140.65",
        "class_symbols": "DIN EN",
        "standard_status": "표준",
        "include_test_standards": 1,
        "source_url": _KSSN_GLOBAL + "DIN",
    },
}


@contextmanager
def connect():
    DATA_DIR.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with connect() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS standards (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              country TEXT NOT NULL,
              standard_no TEXT NOT NULL,
              revision TEXT DEFAULT '',
              title TEXT NOT NULL,
              published_date TEXT DEFAULT '',
              publisher TEXT DEFAULT '',
              summary TEXT DEFAULT '',
              source_url TEXT DEFAULT '',
              status TEXT NOT NULL DEFAULT '검토전',
              requirements_json TEXT NOT NULL DEFAULT '{}',
              pdf_name TEXT DEFAULT '',
              updated_at TEXT NOT NULL,
              UNIQUE(country, standard_no, revision)
            );
            CREATE TABLE IF NOT EXISTS spec_codes (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              product_type TEXT DEFAULT '', inspection_name TEXT DEFAULT '',
              code TEXT NOT NULL, standard_name TEXT DEFAULT '', agency TEXT DEFAULT '',
              standard_id INTEGER, properties_json TEXT NOT NULL DEFAULT '{}',
              updated_at TEXT NOT NULL,
              UNIQUE(product_type, inspection_name, code)
            );
            CREATE TABLE IF NOT EXISTS crawl_rules (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              country TEXT NOT NULL UNIQUE, keywords TEXT DEFAULT '', conditions TEXT DEFAULT '',
              source_url TEXT DEFAULT '',
              ics_codes TEXT DEFAULT '', class_symbols TEXT DEFAULT '',
              standard_status TEXT DEFAULT '', include_test_standards INTEGER NOT NULL DEFAULT 1,
              enabled INTEGER NOT NULL DEFAULT 1, schedule_time TEXT DEFAULT '07:00',
              last_run TEXT DEFAULT '', last_result TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS validation_runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT, file_name TEXT NOT NULL,
              spec_code TEXT DEFAULT '', result TEXT NOT NULL,
              details_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS steel_terms (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              group_id TEXT NOT NULL,
              category TEXT DEFAULT '',
              canonical_term TEXT NOT NULL,
              definition TEXT DEFAULT '',
              alias TEXT NOT NULL,
              normalized_alias TEXT NOT NULL,
              language_type TEXT DEFAULT '',
              synonym_count INTEGER DEFAULT 0,
              source_file TEXT DEFAULT '',
              updated_at TEXT NOT NULL,
              UNIQUE(group_id, alias, language_type)
            );
            CREATE INDEX IF NOT EXISTS idx_steel_terms_alias ON steel_terms(normalized_alias);
            CREATE INDEX IF NOT EXISTS idx_steel_terms_group ON steel_terms(group_id);
            """
        )
        term_table_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='steel_terms'"
        ).fetchone()[0]
        if "UNIQUE(group_id, normalized_alias)" in term_table_sql:
            con.executescript(
                """
                DROP INDEX IF EXISTS idx_steel_terms_alias;
                DROP INDEX IF EXISTS idx_steel_terms_group;
                ALTER TABLE steel_terms RENAME TO steel_terms_legacy;
                CREATE TABLE steel_terms (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  group_id TEXT NOT NULL, category TEXT DEFAULT '', canonical_term TEXT NOT NULL,
                  definition TEXT DEFAULT '', alias TEXT NOT NULL, normalized_alias TEXT NOT NULL,
                  language_type TEXT DEFAULT '', synonym_count INTEGER DEFAULT 0,
                  source_file TEXT DEFAULT '', updated_at TEXT NOT NULL,
                  UNIQUE(group_id, alias, language_type)
                );
                INSERT OR IGNORE INTO steel_terms(
                  group_id,category,canonical_term,definition,alias,normalized_alias,
                  language_type,synonym_count,source_file,updated_at
                ) SELECT group_id,category,canonical_term,definition,alias,normalized_alias,
                         language_type,synonym_count,source_file,updated_at FROM steel_terms_legacy;
                DROP TABLE steel_terms_legacy;
                CREATE INDEX idx_steel_terms_alias ON steel_terms(normalized_alias);
                CREATE INDEX idx_steel_terms_group ON steel_terms(group_id);
                """
            )
        existing = {row[1] for row in con.execute("PRAGMA table_info(spec_codes)").fetchall()}
        if "review_status" not in existing:
            con.execute("ALTER TABLE spec_codes ADD COLUMN review_status TEXT NOT NULL DEFAULT '검토필요'")
        if "comparison_json" not in existing:
            con.execute("ALTER TABLE spec_codes ADD COLUMN comparison_json TEXT NOT NULL DEFAULT '{}'")
        crawl_rule_columns = {row[1] for row in con.execute("PRAGMA table_info(crawl_rules)").fetchall()}
        for column, ddl in (
            ("source_url", "TEXT DEFAULT ''"),
            ("ics_codes", "TEXT DEFAULT ''"),
            ("class_symbols", "TEXT DEFAULT ''"),
            ("standard_status", "TEXT DEFAULT ''"),
            ("include_test_standards", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if column not in crawl_rule_columns:
                con.execute(f"ALTER TABLE crawl_rules ADD COLUMN {column} {ddl}")
        # One-time repair: an earlier seed used status words KSSN never emits
        # (its 표준상태 column is 표준/구판/폐지), which filtered out every result.
        con.execute(
            """UPDATE crawl_rules SET standard_status='표준'
               WHERE standard_status IN ('제정, 개정, 확인','현행, 개정','Current, Revised')"""
        )
        for country, defaults in STEEL_CRAWL_DEFAULTS.items():
            con.execute(
                """INSERT OR IGNORE INTO crawl_rules(
                     country,keywords,ics_codes,class_symbols,standard_status,
                     include_test_standards,source_url
                   ) VALUES(?,?,?,?,?,?,?)""",
                (country, defaults["keywords"], defaults["ics_codes"], defaults["class_symbols"],
                 defaults["standard_status"], defaults["include_test_standards"], defaults["source_url"]),
            )
            # Backfill only blank criteria so an operator's own edits survive upgrades.
            con.execute(
                """UPDATE crawl_rules SET
                     ics_codes=CASE WHEN COALESCE(ics_codes,'')='' THEN ? ELSE ics_codes END,
                     class_symbols=CASE WHEN COALESCE(class_symbols,'')='' THEN ? ELSE class_symbols END,
                     standard_status=CASE WHEN COALESCE(standard_status,'')='' THEN ? ELSE standard_status END,
                     source_url=CASE WHEN COALESCE(source_url,'')='' THEN ? ELSE source_url END
                   WHERE country=?""",
                (defaults["ics_codes"], defaults["class_symbols"], defaults["standard_status"],
                 defaults["source_url"], country),
            )


def rows(sql: str, params=()):
    with connect() as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def execute(sql: str, params=()) -> int:
    with connect() as con:
        cur = con.execute(sql, params)
        return int(cur.lastrowid or 0)


def replace_steel_terms(records: list[tuple], source_file: str) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as con:
        con.execute("DELETE FROM steel_terms")
        con.executemany(
            """INSERT INTO steel_terms(
                 group_id,category,canonical_term,definition,alias,normalized_alias,
                 language_type,synonym_count,source_file,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            [(*record, source_file, now) for record in records],
        )
    return len(records)


def replace_standards(country: str, items: list[dict]) -> tuple[int, int]:
    """Replace one system's collected standards with a fresh crawl result.

    Rows carrying review work — an attached PDF or a completed review — are kept, so a
    re-crawl can never silently discard what a reviewer already did. Everything else is
    cleared first, which is what drops entries that no longer match the current criteria.

    Returns (removed, protected).
    """
    with connect() as con:
        protected = con.execute(
            """SELECT COUNT(*) FROM standards
               WHERE country=? AND (COALESCE(pdf_name,'')<>'' OR status='검토 완료')""",
            (country,),
        ).fetchone()[0]
        removed = con.execute(
            """DELETE FROM standards
               WHERE country=? AND COALESCE(pdf_name,'')='' AND status<>'검토 완료'""",
            (country,),
        ).rowcount
    for item in items:
        upsert_standard(item)
    return removed, protected


def upsert_standard(item: dict) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as con:
        con.execute(
            """INSERT INTO standards(country,standard_no,revision,title,published_date,publisher,summary,source_url,status,requirements_json,pdf_name,updated_at)
            VALUES(:country,:standard_no,:revision,:title,:published_date,:publisher,:summary,:source_url,:status,:requirements_json,:pdf_name,:updated_at)
            ON CONFLICT(country,standard_no,revision) DO UPDATE SET title=excluded.title,published_date=excluded.published_date,
            publisher=excluded.publisher,summary=excluded.summary,source_url=excluded.source_url,updated_at=excluded.updated_at""",
            {**item, "revision": item.get("revision", ""), "status": item.get("status", "검토전"),
             "requirements_json": json.dumps(item.get("requirements", {}), ensure_ascii=False),
             "pdf_name": item.get("pdf_name", ""), "updated_at": now},
        )
        return con.execute("SELECT id FROM standards WHERE country=? AND standard_no=? AND revision=?",
                           (item["country"], item["standard_no"], item.get("revision", ""))).fetchone()[0]
