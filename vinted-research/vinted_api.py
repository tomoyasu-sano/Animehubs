"""Vinted への HTTP アクセス層。

TLS フィンガープリント検出を避けるため、python の HTTP ライブラリではなく
curl をサブプロセスで呼ぶ（テストで動作実績のある構成をそのまま使う）。
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import time
import urllib.parse
from pathlib import Path

# 実在する近年の macOS Chrome/Safari UA を数種。warmup ごとに1つ選び、
# その検索セッション中は固定する（セッション内で UA が変わると不審なため）。
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
]

AVAILABILITY_RE = re.compile(r'"availability"\s*:\s*"([A-Za-z/:.]+)"')
PHOTO_TS_RE = re.compile(r"/(\d{10})\.(?:jpe?g|webp|png)")


class BlockedError(RuntimeError):
    """DataDome によるボット検出（403）。以降のアクセスは即中止すべき合図。"""


class VintedSession:
    def __init__(self, base_url: str, workdir: Path):
        self.base_url = base_url.rstrip("/")
        self.cookie_file = Path(workdir) / "cookies.txt"
        self.ua = USER_AGENTS[0]
        self.warmed = False

    def _curl(self, url: str, accept: str, extra_args: list[str] | None = None,
              timeout: int = 40) -> tuple[int, bytes]:
        args = [
            "curl", "-s", "-L", "--compressed",
            "-A", self.ua,
            "-H", f"Accept: {accept}",
            "-H", "Accept-Language: en-US,en;q=0.9",
            "-b", str(self.cookie_file),
            "-w", "\n%{http_code}",
        ]
        if extra_args:
            args.extend(extra_args)
        args.append(url)
        proc = subprocess.run(args, capture_output=True, timeout=timeout)
        body, _, code = proc.stdout.rpartition(b"\n")
        try:
            return int(code), body
        except ValueError:
            return 0, proc.stdout

    def warmup(self) -> None:
        """トップページを踏んで匿名セッション Cookie を取得する。

        古い cookie_file が残っていると期限切れの access_token_web を送って
        しまい API が 401 を返すため、必ず削除してからクリーンに取り直す。
        """
        self.cookie_file.unlink(missing_ok=True)
        self.ua = random.choice(USER_AGENTS)
        code, _ = self._curl(
            self.base_url + "/",
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            extra_args=["-c", str(self.cookie_file)],
        )
        if code == 403:
            raise BlockedError(f"warmup blocked: HTTP 403")
        if code != 200:
            raise RuntimeError(f"warmup failed: HTTP {code}")
        self.warmed = True

    def catalog_page(self, search_text: str, catalog_ids: str, page: int,
                     per_page: int, currency: str) -> dict:
        """カタログ検索 API の 1 ページ分を取得する。"""
        params = {
            "search_text": search_text,
            "order": "newest_first",
            "per_page": str(per_page),
            "page": str(page),
            "currency": currency,
        }
        if catalog_ids:
            params["catalog_ids"] = catalog_ids
        qs = urllib.parse.urlencode(params)
        url = f"{self.base_url}/api/v2/catalog/items?{qs}"
        referer = f"{self.base_url}/catalog?search_text={urllib.parse.quote(search_text)}"
        code, body = self._curl(url, "application/json",
                                extra_args=["-H", f"Referer: {referer}"])
        if code == 403:
            raise BlockedError(f"catalog API blocked: HTTP 403 (page={page}, search={search_text})")
        if code != 200:
            raise RuntimeError(f"catalog API HTTP {code} (page={page}, search={search_text})")
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"catalog API returned non-JSON (page={page}): {body[:120]!r}") from e

    def item_status(self, item_id: int) -> tuple[str, int]:
        """商品ページから販売状態を判定する。

        戻り値: (status, http_code)
          active   : JSON-LD が InStock（出品中）
          sold     : JSON-LD が SoldOut
          reserved : JSON-LD が予約系
          closed   : ページは存在するが JSON-LD の Product ブロックが無い
                     ＝購入導線が消えている（売却/予約/非公開のいずれか）。
                     再取得しても安定して欠落することを実測で確認済み(2026-09-04)
          removed  : 404/410（出品ごと削除）
          unknown  : 判定不能
        """
        code, body = self._curl(f"{self.base_url}/items/{item_id}", "text/html")
        if code == 404 or code == 410:
            return "removed", code
        if code == 403:
            raise BlockedError(f"item page blocked: HTTP 403 (item={item_id})")
        if code != 200:
            return "unknown", code
        html = body.decode("utf-8", errors="replace")
        m = AVAILABILITY_RE.search(html)
        if not m:
            return "closed", code
        availability = m.group(1).rsplit("/", 1)[-1].lower()
        if availability == "instock":
            return "active", code
        if availability in ("soldout", "outofstock", "sold_out"):
            return "sold", code
        if "reserved" in availability or availability == "limitedavailability":
            return "reserved", code
        return "unknown", code

    def download_image(self, url: str, dest: Path) -> bool:
        proc = subprocess.run(
            ["curl", "-s", "-f", "-A", self.ua, "-o", str(dest), url],
            capture_output=True, timeout=30,
        )
        return proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0


def extract_listed_at(item: dict) -> int | None:
    """商品 JSON から出品日時 (unix epoch) を推定する。

    メイン写真のアップロード時刻を出品時刻の近似値として使う。
    """
    photo = item.get("photo") or {}
    hi = photo.get("high_resolution") or {}
    ts = hi.get("timestamp")
    if isinstance(ts, int) and ts > 1_000_000_000:
        return ts
    m = PHOTO_TS_RE.search(photo.get("url") or "")
    if m:
        return int(m.group(1))
    return None


def sleep_range(delay_range: list[float]) -> None:
    time.sleep(random.uniform(delay_range[0], delay_range[1]))
