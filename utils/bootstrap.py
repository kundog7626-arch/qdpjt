from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from utils.db import ROOT, connect, init_db, upsert_standard
from utils.excel_parser import parse_spec_codes


def bootstrap() -> None:
    init_db()
    source = ROOT / "spec_codes_source.xlsx"
    with connect() as con:
        count = con.execute("SELECT COUNT(*) FROM spec_codes").fetchone()[0]
        if count == 0 and source.exists():
            now = datetime.now().isoformat(timespec="seconds")
            df = parse_spec_codes(str(source))
            con.executemany(
                "INSERT OR IGNORE INTO spec_codes(product_type,inspection_name,code,standard_name,agency,updated_at) VALUES(?,?,?,?,?,?)",
                [(*row, now) for row in df.itertuples(index=False, name=None)],
            )
    with connect() as con:
        if con.execute("SELECT COUNT(*) FROM standards").fetchone()[0] == 0:
            upsert_standard({"country": "EN", "standard_no": "EN 10346", "revision": "2015",
                "title": "Continuously hot-dip coated steel flat products", "published_date": "2015-10",
                "publisher": "CEN", "summary": "설계검증 데모용 검토 대상 규격", "source_url": "", "status": "검토전"})

