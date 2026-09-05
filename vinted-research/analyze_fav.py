"""いいね（favourite_count）の伸びから需要を分析する。

売却推定（mark_gone）が当てにならないと実測で分かったため、当面はこちらを主指標にする。
同一商品を複数日スナップショットしているので、いいねの増分は推定ではなく実測値。

    python3 analyze_fav.py            # 標準出力にレポート
"""
from __future__ import annotations

import sqlite3
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# タイトルは多言語（英/瑞/波…）なので、素直な部分一致で束ねる
GROUPS = {
    "ポケモン": ("pokemon", "pokémon", "pikachu", "eevee"),
    "サンリオ": ("sanrio", "hello kitty", "kuromi", "cinnamoroll", "my melody", "pochacco"),
    "San-X/すみっコ": ("sumikko", "rilakkuma", "korilakkuma", "san-x", "sanx"),
    "ちいかわ": ("chiikawa", "hachiware", "usagi"),
    "ジブリ": ("ghibli", "totoro", "kiki", "howl", "ponyo"),
    "鬼滅": ("kimetsu", "demon slayer", "nezuko", "tanjiro"),
    "呪術廻戦": ("jujutsu", "gojo", "sukuna", "fushiguro"),
    "ワンピース": ("one piece", "luffy", "zoro"),
    "ナルト": ("naruto", "sasuke", "akatsuki"),
    "ドラゴンボール": ("dragon ball", "dragonball", "goku", "vegeta"),
    "ガンダム": ("gundam", "gunpla"),
    "エヴァ": ("evangelion", "asuka", "rei ayanami"),
    "セーラームーン": ("sailor moon", "sailormoon"),
    "遊戯王/カード": ("yugioh", "yu-gi-oh", "trading card", "tcg", "booster"),
    "フィギュア": ("figure", "figurka", "figur", "nendoroid", "figma", "prize", "ichiban kuji"),
    "ドール": ("volks", "blythe", "licca", "dollfie", "bjd", "doll"),
    "文具/シール": ("sticker", "seal", "washi", "stationery", "notebook", "pen "),
    "着物/浴衣": ("kimono", "yukata", "haori", "obi"),
    "食器/陶器": ("ceramic", "porcelain", "teacup", "chawan", "sake", "tea set"),
    "K-pop": ("kpop", "k-pop", "bts", "twice", "stray kids", "photocard"),
}


def day_pairs(conn) -> list[dict]:
    """連続する2日で観測できた商品の「1日あたりのいいね増加」を集める。

    いいねは出品直後に集中するため、観測間隔が違うものを混ぜると
    「窓が浅い検索ほど数字が大きい」という見かけ上の差が出る。
    間隔をちょうど1日に固定し、さらに出品からの経過日数で層別して比較する。
    """
    import datetime as dt
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT run_date FROM runs WHERE error IS NULL AND pages > 0 ORDER BY run_date")]
    pairs = [(a, b) for a, b in zip(dates, dates[1:])
             if (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days == 1]
    out = []
    for a, b in pairs:
        for r in conn.execute("""
            SELECT s1.item_id, s1.favourite_count f0, s2.favourite_count f1, s1.price,
                   i.title, i.brand, i.listed_at
            FROM snapshots s1
            JOIN snapshots s2 ON s2.item_id = s1.item_id AND s2.run_date = ?
            JOIN items i ON i.id = s1.item_id
            WHERE s1.run_date = ? AND s1.favourite_count IS NOT NULL
              AND s2.favourite_count IS NOT NULL AND i.listed_at IS NOT NULL""", (b, a)):
            age = (dt.date.fromisoformat(a) - dt.date.fromisoformat(r["listed_at"][:10])).days
            out.append({
                "id": r["item_id"], "title": r["title"] or "", "brand": r["brand"] or "",
                "price": r["price"], "age": age, "delta": r["f1"] - r["f0"],
                "fav": r["f0"], "pair": f"{a}→{b}",
            })
    return out, pairs


AGE_BAND = (2, 5)  # 比較に使う層。0-2日は標本が少なく、5日以降はほぼ動かない


def summarize(label: str, rows: list[dict]) -> str:
    if len(rows) < 30:
        return f"  {label:18s} n={len(rows):5d}  （標本不足のため判断保留）"
    d = sorted(r["delta"] for r in rows)
    prices = [r["price"] for r in rows if r["price"] is not None]
    hot = sum(1 for x in d if x >= 3)
    return (f"  {label:18s} n={len(d):5d}  "
            f"平均 {sum(d)/len(d):5.2f} いいね/日  "
            f"上位25% {d[int(len(d)*0.75)]:3.0f}  上位10% {d[int(len(d)*0.90)]:3.0f}  "
            f"3以上伸び {hot/len(d):4.0%}  "
            f"価格中央値 {statistics.median(prices):6.0f} SEK")


def main() -> int:
    conn = sqlite3.connect(ROOT / "data" / "vinted.db")
    conn.row_factory = sqlite3.Row
    rows, pairs = day_pairs(conn)
    lo, hi = AGE_BAND
    band = [r for r in rows if lo <= r["age"] < hi]
    print(f"=== いいね増分の実測 ===")
    print(f"使用した連続2日ペア: {[f'{a}→{b}' for a, b in pairs]}")
    print(f"1日間隔で観測できた延べ {len(rows)} 件。うち出品後{lo}〜{hi}日の層 {len(band)} 件で比較する\n")

    print("--- 出品からの経過日数別（いいねがいつ付くか） ---")
    for a, b in ((0, 2), (2, 5), (5, 10), (10, 30), (30, 9999)):
        sub = [r for r in rows if a <= r["age"] < b]
        print(summarize(f"出品後{a}〜{b}日", sub))

    print(f"\n--- 検索カテゴリ別（出品後{lo}〜{hi}日に限定） ---")
    for k in sorted({r[0] for r in conn.execute("SELECT DISTINCT search_key FROM item_searches")}):
        ids = {r[0] for r in conn.execute(
            "SELECT item_id FROM item_searches WHERE search_key = ?", (k,))}
        print(summarize(k, [r for r in band if r["id"] in ids]))

    print(f"\n--- キャラクター/ジャンル別（出品後{lo}〜{hi}日に限定） ---")
    scored = []
    for label, words in GROUPS.items():
        sub = [r for r in band
               if any(w in (r["title"] + " " + r["brand"]).lower() for w in words)]
        if len(sub) >= 30:
            scored.append((sum(x["delta"] for x in sub) / len(sub), label, sub))
        else:
            scored.append((-1, label, sub))
    for _, label, sub in sorted(scored, reverse=True):
        print(summarize(label, sub))

    print(f"\n--- 価格帯別（出品後{lo}〜{hi}日に限定） ---")
    for a, b in ((0, 50), (50, 100), (100, 200), (200, 400), (400, 100000)):
        sub = [r for r in band if r["price"] is not None and a <= r["price"] < b]
        print(summarize(f"{a}-{b if b < 100000 else '∞'} SEK", sub))

    print("\n--- 1日で伸びた商品 上位20（全層） ---")
    for r in sorted(rows, key=lambda x: -x["delta"])[:20]:
        print(f"  +{r['delta']:4d}  出品{r['age']:3d}日目  {r['price'] or 0:6.0f} SEK  {r['title'][:50]}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
