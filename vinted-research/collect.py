"""Vinted 定点観測: 毎朝の収集ジョブ。

使い方:
    python3 collect.py            # 即時実行（手動）
    python3 collect.py --jitter   # 開始前にランダム待機（launchd 用。実行時刻を不規則にする）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import sys
import time
from pathlib import Path

import db
from vinted_api import BlockedError, VintedSession, extract_listed_at, sleep_range

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
IMAGES = DATA / "images"


def log(msg: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def collect_search(session, conn, cfg, search, run_date) -> tuple[int, int, list]:
    """1 検索キーの全ページを収集。(件数, 新規件数, 新規画像候補) を返す。

    検索ごとに warmup し直して新しい匿名セッション（Cookie + UA）で叩く。
    1 セッションに全リクエストを集中させないことで DataDome の検出を避ける。
    403（BlockedError）は握りつぶさず呼び出し側へ伝播させ、全体を中止させる。
    """
    seen, new_count, new_images = 0, 0, []
    pages_fetched = 0
    started = dt.datetime.now().isoformat(timespec="seconds")
    error = None
    try:
        # warmup も try の内側に置く。ここで 403 が出たときに runs へ記録しないと
        # 翌日のクールダウン判定が素通りしてしまう（2026-09-13 に発生）
        session.warmup()
        max_pages = search.get("max_pages", cfg["max_pages"])
        for page in range(1, max_pages + 1):
            data = session.catalog_page(
                search["search_text"], search["catalog_ids"], page,
                cfg["per_page"], cfg["currency"],
            )
            items = data.get("items", [])
            if not items:
                break
            pages_fetched += 1
            for item in items:
                ts = extract_listed_at(item)
                listed_iso = (
                    dt.datetime.fromtimestamp(ts).isoformat(timespec="seconds")
                    if ts else None
                )
                if db.upsert_item(conn, item, run_date, listed_iso, search["key"]):
                    new_count += 1
                    photo = item.get("photo") or {}
                    thumb = next(
                        (t["url"] for t in (photo.get("thumbnails") or [])
                         if t.get("type") == "thumb310x430"),
                        photo.get("url"),
                    )
                    if thumb:
                        new_images.append((item["id"], thumb))
                seen += 1
            conn.commit()
            total_pages = (data.get("pagination") or {}).get("total_pages", page)
            if page >= total_pages:
                break
            sleep_range(cfg["page_delay_range"])
    except BlockedError:
        conn.execute(
            """INSERT OR REPLACE INTO runs
               (run_date, search_key, pages, items, new_items, started_at, finished_at, error)
               VALUES (?,?,?,?,?,?,?,?)""",
            (run_date, search["key"], pages_fetched, seen, new_count, started,
             dt.datetime.now().isoformat(timespec="seconds"), "BLOCKED (HTTP 403)"),
        )
        conn.commit()
        raise
    except RuntimeError as e:
        error = str(e)
        log(f"  ERROR: {e}")
    conn.execute(
        """INSERT OR REPLACE INTO runs
           (run_date, search_key, pages, items, new_items, started_at, finished_at, error)
           VALUES (?,?,?,?,?,?,?,?)""",
        (run_date, search["key"], pages_fetched, seen, new_count, started,
         dt.datetime.now().isoformat(timespec="seconds"), error),
    )
    conn.commit()
    return seen, new_count, new_images


def download_images(session, conn, cfg, new_images) -> int:
    budget = cfg["max_image_downloads"]
    if len(new_images) > budget:
        log(f"  画像DL上限 {budget} 件に切り詰め（対象 {len(new_images)} 件）")
        new_images = new_images[:budget]
    ok = 0
    for item_id, url in new_images:
        dest = IMAGES / f"{item_id}.jpg"
        if dest.exists():
            continue
        if session.download_image(url, dest):
            conn.execute("UPDATE items SET image_file = ? WHERE id = ?",
                         (dest.name, item_id))
            ok += 1
            if ok % 50 == 0:
                conn.commit()
        sleep_range(cfg["image_delay_range"])
    conn.commit()
    return ok


def check_sold(session, conn, cfg, run_date) -> dict:
    rows = db.sold_check_candidates(
        conn, run_date, cfg["sold_check_ages_days"], cfg["max_sold_checks"])
    counts = {}
    now = dt.datetime.now().isoformat(timespec="seconds")
    session.warmup()  # 収集で使い古したセッションを引き継がない
    for row in rows:
        try:
            status, http_code = session.item_status(row["id"])
        except BlockedError as e:
            log(f"  403ブロック検知。売却チェックを中止: {e}")
            break
        if status != "unknown":
            db.record_status(conn, row["id"], status, http_code, now)
        counts[status] = counts.get(status, 0) + 1
        sleep_range(cfg["sold_check_delay_range"])
    conn.commit()
    return counts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jitter", action="store_true",
                        help="開始前にランダム待機（定時実行のパターン化を避ける）")
    parser.add_argument("--no-images", action="store_true", help="画像DLをスキップ")
    parser.add_argument("--sold-check", action="store_true",
                        help="個別ページの売却チェックを実行（通常はオフ。2週間後の検証用）")
    parser.add_argument("--force", action="store_true",
                        help="直近403によるクールダウンを無視して実行する")
    args = parser.parse_args()

    cfg = json.loads((ROOT / "config.json").read_text())
    DATA.mkdir(exist_ok=True)
    IMAGES.mkdir(exist_ok=True)

    if args.jitter:
        wait = random.uniform(0, cfg["jitter_max_seconds"])
        log(f"ジッター待機 {wait / 60:.1f} 分")
        time.sleep(wait)

    run_date = dt.date.today().isoformat()
    conn = db.connect(DATA / "vinted.db")

    # 403 の翌日は叩かない。無人の自動実行がブロック中に叩き続けるのを防ぐ
    blocked_recently = conn.execute(
        """SELECT DISTINCT run_date FROM runs
           WHERE error LIKE '%403%' AND run_date >= date(?, '-1 day')""",
        (run_date,)).fetchone()
    if blocked_recently and not args.force:
        log(f"直近({blocked_recently[0]})に403ブロックあり。クールダウンのため今日はスキップ")
        conn.close()
        return 3

    # 同じ日に2回叩かない（自動実行と手動実行がかち合うとリクエストが倍になる）
    done_today = conn.execute(
        """SELECT COUNT(*) FROM runs
           WHERE run_date = ? AND error IS NULL AND pages > 0""", (run_date,)).fetchone()[0]
    if done_today and not args.force:
        log(f"今日はすでに {done_today} 検索を収集済み。二重実行を避けてスキップ")
        conn.close()
        return 0

    session = VintedSession(cfg["base_url"], DATA)
    log(f"=== 収集開始 {run_date} ===")

    all_new_images = []
    blocked = False
    searches = list(cfg["searches"])
    random.shuffle(searches)  # 毎日同じ順序で叩かない（パターン化を避ける）
    for i, search in enumerate(searches):
        try:
            seen, new, new_images = collect_search(session, conn, cfg, search, run_date)
        except BlockedError as e:
            log(f"  403ブロック検知（{search['key']}）。残り{len(searches) - i}検索を中止しクールダウン: {e}")
            blocked = True
            break
        all_new_images.extend(new_images)
        log(f"{search['key']}: {seen} 件（新規 {new}）")
        if i < len(searches) - 1:
            sleep_range(cfg["search_delay_range"])

    gone = db.mark_gone(conn, run_date, cfg["window_bottom_percentile"])
    log(f"消えた商品（売れた/取り下げ推定）: {gone} 件")

    # ブロックされた日は画像DLを走らせない（さらなるアクセスで評価を下げないため）
    if not args.no_images and not blocked:
        ok = download_images(session, conn, cfg, all_new_images)
        log(f"画像DL: {ok} 件")

    if args.sold_check:
        counts = check_sold(session, conn, cfg, run_date)
        log(f"売却チェック: {counts or 'なし（対象0件）'}")

    total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    log(f"=== {'中断(403)' if blocked else '完了'}。累計 {total} 商品 ===")
    conn.close()
    return 2 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
