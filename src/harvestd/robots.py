"""robots.txt の取得・解釈・キャッシュ。

スクレイピング案件で最初に問われるのは「規約を守っているか」であって、
速度ではない。**既定で遵守し、外すには明示的な設定を要求する**という
方針にしてある（`RobotsPolicy.ignore` は YAML に書かない限り False）。

`Crawl-delay` を見る点が urllib.robotparser 素のままとの違い。指定が
あればレート制限側の間隔を上書きする。相手が「1秒空けてくれ」と
書いているのにこちらの設定が 0.2 秒なら、相手の指定が勝つ。
"""

from __future__ import annotations

import time
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

#: robots.txt を取り直す間隔。長すぎると相手の方針変更に追従できない。
DEFAULT_TTL_SEC = 3600.0


@dataclass
class _Entry:
    parser: urllib.robotparser.RobotFileParser
    fetched_at: float
    #: robots.txt が取れなかった場合 True。取得失敗は「全面禁止」とは
    #: 解釈しない（相手のサーバ障害でこちらが止まるのは過剰）。ただし
    #: 4xx のうち 401/403 だけは「見せない＝入るな」と解釈する。
    unavailable: bool = False
    forbidden: bool = False


@dataclass
class RobotsPolicy:
    """robots.txt をどう扱うか。

    ignore=True は公開データの自主運用など、規約上明らかに問題ない場合に
    限って使うこと。設定ファイルに明示的に書かないと有効にならない。
    """

    ignore: bool = False
    user_agent: str = "harvestd"
    ttl_sec: float = DEFAULT_TTL_SEC


class RobotsCache:
    """ホストごとに robots.txt を保持する。

    同じホストへ何度も取りに行かないよう TTL 付きで抱える。常駐前提なので
    プロセスの寿命＝キャッシュの寿命になる。
    """

    def __init__(self, policy: RobotsPolicy | None = None) -> None:
        self._policy = policy or RobotsPolicy()
        self._entries: dict[str, _Entry] = {}

    @property
    def policy(self) -> RobotsPolicy:
        return self._policy

    async def _fetch(self, client: httpx.AsyncClient, origin: str) -> _Entry:
        parser = urllib.robotparser.RobotFileParser()
        url = f"{origin}/robots.txt"
        try:
            resp = await client.get(url, timeout=10.0, follow_redirects=True)
        except httpx.HTTPError:
            return _Entry(parser, time.monotonic(), unavailable=True)

        if resp.status_code in (401, 403):
            # robots.txt 自体を見せない相手は、クロールを拒否していると解釈する。
            return _Entry(parser, time.monotonic(), forbidden=True)
        if resp.status_code >= 400:
            # 404 は「robots.txt が無い＝制限なし」。5xx は一時障害として同様に扱う。
            return _Entry(parser, time.monotonic(), unavailable=True)

        parser.parse(resp.text.splitlines())
        return _Entry(parser, time.monotonic())

    async def _entry(self, client: httpx.AsyncClient, url: str) -> _Entry:
        parts = urlparse(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._entries.get(origin)
        now = time.monotonic()
        if cached is not None and now - cached.fetched_at < self._policy.ttl_sec:
            return cached
        entry = await self._fetch(client, origin)
        self._entries[origin] = entry
        return entry

    async def allowed(self, client: httpx.AsyncClient, url: str) -> bool:
        """この URL を取得してよいか。"""
        if self._policy.ignore:
            return True
        entry = await self._entry(client, url)
        if entry.forbidden:
            return False
        if entry.unavailable:
            return True
        return entry.parser.can_fetch(self._policy.user_agent, url)

    async def crawl_delay(self, client: httpx.AsyncClient, url: str) -> float | None:
        """相手が指定した最小間隔（秒）。指定が無ければ None。

        `Crawl-delay` が無くても `Request-rate` があればそちらから換算する。
        """
        if self._policy.ignore:
            return None
        entry = await self._entry(client, url)
        if entry.unavailable or entry.forbidden:
            return None

        delay = entry.parser.crawl_delay(self._policy.user_agent)
        if delay is not None:
            return float(delay)

        rate = entry.parser.request_rate(self._policy.user_agent)
        if rate is not None and rate.requests > 0:
            return float(rate.seconds) / float(rate.requests)
        return None
