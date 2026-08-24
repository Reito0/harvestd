"""ホスト単位のレート制限。

**ホスト単位である点が要**。収集対象が10本あっても宛先が同じホストなら、
相手から見た負荷は合算される。ソースごとに制限をかけると簡単に踏み越える。

実装はトークンバケット。平常時は `min_interval` 通りに流し、しばらく
叩いていなかった相手には `burst` 個までまとめて投げることを許す。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass
class Limit:
    #: 1リクエストあたりの最小間隔（秒）。
    min_interval: float = 1.0
    #: 貯めておけるトークンの上限。1 なら完全な等間隔。
    burst: int = 1


class _Bucket:
    def __init__(self, limit: Limit) -> None:
        self.limit = limit
        self.tokens = float(limit.burst)
        self.updated = time.monotonic()
        self.lock = asyncio.Lock()


class HostThrottle:
    """宛先ホストごとに待ち時間を入れる。

    `acquire()` は許可が下りるまで待って戻る。呼び出し側は戻ったら
    そのままリクエストしてよい。
    """

    def __init__(self, default: Limit | None = None) -> None:
        self._default = default or Limit()
        self._overrides: dict[str, Limit] = {}
        self._buckets: dict[str, _Bucket] = {}

    def set_limit(self, host: str, limit: Limit) -> None:
        self._overrides[host] = limit
        # 既存バケットは作り直す。走行中に間隔を締める場合、古い
        # バケットに残ったトークンで一瞬だけ制限を超えるのを防ぐ。
        self._buckets.pop(host, None)

    def limit_for(self, host: str) -> Limit:
        return self._overrides.get(host, self._default)

    def _bucket(self, host: str) -> _Bucket:
        bucket = self._buckets.get(host)
        if bucket is None:
            bucket = _Bucket(self.limit_for(host))
            self._buckets[host] = bucket
        return bucket

    async def acquire(self, url: str, min_interval: float | None = None) -> float:
        """許可が下りるまで待つ。待った秒数を返す。

        `min_interval` は robots.txt の Crawl-delay を渡す口。設定値より
        相手の指定が長ければ相手が勝つ（短くても縮めない）。
        """
        host = urlparse(url).netloc
        bucket = self._bucket(host)

        interval = bucket.limit.min_interval
        if min_interval is not None:
            interval = max(interval, min_interval)

        async with bucket.lock:
            now = time.monotonic()
            elapsed = now - bucket.updated
            bucket.updated = now
            if interval > 0:
                bucket.tokens = min(
                    float(bucket.limit.burst), bucket.tokens + elapsed / interval
                )

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return 0.0

            wait = (1.0 - bucket.tokens) * interval
            bucket.tokens = 0.0
            bucket.updated = now + wait

        await asyncio.sleep(wait)
        return wait
