"""過去の全収集日について消滅判定をやり直す。

判定ロジック（窓の下限の取り方）を変えたときに、既存データへ遡って適用するためのもの。
生データ（snapshots / listed_at）だけから再計算するので何度でも安全に実行できる。

    python3 recompute_gone.py           # config の percentile で再計算
    python3 recompute_gone.py 0.05      # percentile を指定して試す
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import db

ROOT = Path(__file__).resolve().parent


def main() -> int:
    cfg = json.loads((ROOT / "config.json").read_text())
    pct = float(sys.argv[1]) if len(sys.argv) > 1 else cfg["window_bottom_percentile"]
    conn = db.connect(ROOT / "data" / "vinted.db")

    before = conn.execute("SELECT COUNT(*) FROM items WHERE status = 'gone'").fetchone()[0]
    # 個別ページで確認済みの状態(sold/removed/reserved)は上書きしない
    conn.execute("UPDATE items SET status = 'active', gone_at = NULL WHERE status = 'gone'")
    conn.commit()

    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT run_date FROM runs WHERE error IS NULL AND pages > 0 ORDER BY run_date")]
    print(f"percentile={pct} で再計算（対象 {len(dates)} 日）")
    total = 0
    for d in dates:
        n = db.mark_gone(conn, d, pct)
        total += n
        print(f"  {d}: {n} 件")

    after = conn.execute("SELECT COUNT(*) FROM items WHERE status = 'gone'").fetchone()[0]
    print(f"gone: {before} → {after} 件（うち今回新規判定 {total}）")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
