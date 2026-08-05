from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "quality_design.db"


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
        now = datetime.now().isoformat(timespec="seconds")
        for country, keywords in [("KS", "강재, 냉연, 열연"), ("JIS", "steel, sheet"), ("EN", "steel, sheet, strip")]:
            con.execute(
                "INSERT OR IGNORE INTO crawl_rules(country,keywords,conditions) VALUES(?,?,?)",
                (country, keywords, "금속/강재"),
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
