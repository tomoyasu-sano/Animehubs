"""消滅判定（mark_gone）の精度を個別ページで答え合わせする。

「窓から消えた＝売れた」はあくまで推定なので、標本を個別ページの JSON-LD
`availability` で実測し、判定の精度（gone のうち本当に売れた割合）と
取りこぼし（窓の下限より下だが実は売れていたもの）を測る。

Ban リスクがあるので普段は実行しない。回線を変えられるときに少量だけ回す。

    python3 calibrate_gone.py [goneの標本数] [対照群の標本数]
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import db
from vinted_api import BlockedError, VintedSession, sleep_range

ROOT = Path(__file__).resolve().parent
LATEST = "2026-09-04"


def sample(conn, sql: str, n: int) -> list[int]:
    return [r[0] for r in conn.execute(sql + " ORDER BY RANDOM() LIMIT ?", (n,))]


def check(session, conn, cfg, ids: list[int], label: str) -> dict:
    counts: dict[str, int] = {}
    now = dt.datetime.now().isoformat(timespec="seconds")
    for i, item_id in enumerate(ids, 1):
        try:
            status, http_code = session.item_status(item_id)
        except BlockedError as e:
            print(f"  403ブロック検知。中止: {e}", flush=True)
            break
        if status != "unknown":
            db.record_status(conn, item_id, status, http_code, now)
        counts[status] = counts.get(status, 0) + 1
        if i % 25 == 0:
            conn.commit()
            print(f"  {label} {i}/{len(ids)} {counts}", flush=True)
        sleep_range(cfg["sold_check_delay_range"])
    conn.commit()
    return counts


def main() -> int:
    n_gone = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    n_ctrl = int(sys.argv[2]) if len(sys.argv) > 2 else 100
    cfg = json.loads((ROOT / "config.json").read_text())
    conn = db.connect(ROOT / "data" / "vinted.db")

    # A群: 消滅と判定された商品（この判定が正しいか＝適合率）
    gone_ids = sample(conn, "SELECT id FROM items WHERE status = 'gone'", n_gone)
    # B群: 同じく窓から消えたが、窓の下限より古いため判定対象外にしたもの（＝取りこぼし率）
    ctrl_ids = sample(conn, f"""
        SELECT id FROM items WHERE status = 'active'
          AND id IN (SELECT item_id FROM snapshots WHERE run_date < '{LATEST}')
          AND id NOT IN (SELECT item_id FROM snapshots WHERE run_date = '{LATEST}')
    """, n_ctrl)

    session = VintedSession(cfg["base_url"], ROOT / "data")
    session.warmup()
    print(f"A群(gone判定 {len(gone_ids)}件) / B群(判定対象外の消滅 {len(ctrl_ids)}件) を実測", flush=True)

    a = check(session, conn, cfg, gone_ids, "A")
    print(f"A群結果: {a}", flush=True)
    b = check(session, conn, cfg, ctrl_ids, "B")
    print(f"B群結果: {b}", flush=True)

    def rate(c: dict) -> str:
        n = sum(c.values()) or 1
        hit = sum(c.get(k, 0) for k in ("sold", "removed", "reserved", "closed"))
        return f"{hit}/{n} = {hit / n:.1%}"

    print()
    print(f"適合率（gone判定のうち実際に消えていた割合）: {rate(a)}")
    print(f"取りこぼし（判定対象外のうち実は消えていた割合）: {rate(b)}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
