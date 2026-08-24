"""レート制限と再試行。時間に依存するので monotonic を実測して確かめる。"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from harvestd.retry import GaveUp, RetryPolicy, is_retryable, with_retry
from harvestd.throttle import HostThrottle, Limit


class Testレート制限:
    async def test_初回は待たない(self):
        t = HostThrottle(Limit(min_interval=0.05))
        assert await t.acquire("https://a.test/x") == 0.0

    async def test_2回目は間隔ぶん待つ(self):
        t = HostThrottle(Limit(min_interval=0.10, burst=1))
        await t.acquire("https://a.test/x")
        start = time.monotonic()
        await t.acquire("https://a.test/y")
        assert time.monotonic() - start >= 0.08

    async def test_ホストが違えば独立(self):
        t = HostThrottle(Limit(min_interval=0.20))
        await t.acquire("https://a.test/x")
        start = time.monotonic()
        await t.acquire("https://b.test/x")
        assert time.monotonic() - start < 0.05

    async def test_同一ホストなら別URLでも合算される(self):
        """ソース単位ではなくホスト単位で効くことの確認。"""
        t = HostThrottle(Limit(min_interval=0.10, burst=1))
        await t.acquire("https://a.test/one")
        start = time.monotonic()
        await t.acquire("https://a.test/two")
        assert time.monotonic() - start >= 0.08

    async def test_burstぶんは即座に通る(self):
        t = HostThrottle(Limit(min_interval=0.20, burst=3))
        start = time.monotonic()
        for _ in range(3):
            await t.acquire("https://a.test/x")
        assert time.monotonic() - start < 0.05

    async def test_ホスト個別指定が既定を上書きする(self):
        t = HostThrottle(Limit(min_interval=0.0))
        t.set_limit("slow.test", Limit(min_interval=0.10))
        await t.acquire("https://slow.test/x")
        start = time.monotonic()
        await t.acquire("https://slow.test/y")
        assert time.monotonic() - start >= 0.08

    async def test_crawl_delayが設定より長ければ優先される(self):
        t = HostThrottle(Limit(min_interval=0.01))
        await t.acquire("https://a.test/x", min_interval=0.15)
        start = time.monotonic()
        await t.acquire("https://a.test/y", min_interval=0.15)
        assert time.monotonic() - start >= 0.12

    async def test_crawl_delayが短くても設定を縮めない(self):
        t = HostThrottle(Limit(min_interval=0.15))
        await t.acquire("https://a.test/x", min_interval=0.0)
        start = time.monotonic()
        await t.acquire("https://a.test/y", min_interval=0.0)
        assert time.monotonic() - start >= 0.12


def _status_error(code, headers=None):
    req = httpx.Request("GET", "https://a.test/")
    resp = httpx.Response(code, headers=headers or {}, request=req)
    return httpx.HTTPStatusError("x", request=req, response=resp)


class Test再試行の判定:
    @pytest.mark.parametrize("code", [408, 425, 429, 500, 502, 503, 504])
    def test_一時的な失敗は再試行する(self, code):
        assert is_retryable(_status_error(code))

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
    def test_こちらの誤りは再試行しない(self, code):
        assert not is_retryable(_status_error(code))

    def test_接続断は再試行する(self):
        assert is_retryable(httpx.ConnectError("切断"))
        assert is_retryable(httpx.ReadTimeout("時間切れ"))

    def test_無関係な例外は再試行しない(self):
        assert not is_retryable(ValueError("別物"))


class Test再試行の挙動:
    async def test_成功すればそのまま返る(self):
        assert await with_retry(lambda: asyncio.sleep(0, result=42)) == 42

    async def test_一時失敗のあと成功する(self):
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise httpx.ConnectError("切断")
            return "ok"

        pol = RetryPolicy(max_attempts=5, base_delay=0.01, max_delay=0.05)
        assert await with_retry(flaky, pol) == "ok"
        assert len(calls) == 3

    async def test_上限まで失敗したらGaveUp(self):
        async def always_fail():
            raise httpx.ConnectError("切断")

        pol = RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.02)
        with pytest.raises(GaveUp) as ei:
            await with_retry(always_fail, pol)
        assert ei.value.attempts == 3
        assert isinstance(ei.value.last, httpx.ConnectError)

    async def test_再試行不能な例外は即座に上がる(self):
        calls = []

        async def bad_request():
            calls.append(1)
            raise _status_error(404)

        with pytest.raises(httpx.HTTPStatusError):
            await with_retry(bad_request, RetryPolicy(max_attempts=5, base_delay=0.01))
        assert len(calls) == 1, "再試行してはいけない"


class Testバックオフの計算:
    def test_指数的に伸びる(self):
        pol = RetryPolicy(base_delay=1.0, max_delay=100.0, jitter=0.0)
        assert [pol.delay_for(i) for i in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]

    def test_上限で頭打ちになる(self):
        pol = RetryPolicy(base_delay=1.0, max_delay=5.0, jitter=0.0)
        assert pol.delay_for(10) == 5.0

    def test_ジッタで散る(self):
        pol = RetryPolicy(base_delay=10.0, jitter=0.5)
        vals = {pol.delay_for(1) for _ in range(50)}
        assert len(vals) > 10, "同じ値ばかりでは足並みが揃う"
        assert all(5.0 <= v <= 10.0 for v in vals)

    def test_Retry_Afterが優先される(self):
        pol = RetryPolicy(base_delay=1.0, max_delay=100.0, jitter=0.0)
        assert pol.delay_for(5, retry_after=3.0) == 3.0

    def test_Retry_Afterもmax_delayで抑える(self):
        pol = RetryPolicy(max_delay=10.0, jitter=0.0)
        assert pol.delay_for(1, retry_after=9999.0) == 10.0

    async def test_429のRetry_Afterを実際に読む(self):
        calls = []

        async def rate_limited():
            calls.append(time.monotonic())
            if len(calls) < 2:
                raise _status_error(429, {"Retry-After": "0.15"})
            return "ok"

        pol = RetryPolicy(max_attempts=3, base_delay=10.0, jitter=0.0)
        assert await with_retry(rate_limited, pol) == "ok"
        # base_delay=10秒ではなく Retry-After の 0.15秒で戻ってきたはず。
        assert 0.10 < calls[1] - calls[0] < 1.0
