"""robots.txt の解釈。MockTransport で相手の応答を作って確かめる。"""

from __future__ import annotations

import httpx

from harvestd.robots import RobotsCache, RobotsPolicy

ROBOTS = """\
User-agent: *
Disallow: /private/
Crawl-delay: 2

User-agent: badbot
Disallow: /
"""


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def serving(body, status=200, calls=None):
    def handler(request):
        if calls is not None:
            calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(status, text=body)
        return httpx.Response(200, text="ok")

    return handler


class Test許可判定:
    async def test_許可されたパスは通る(self):
        c = RobotsCache()
        async with client_for(serving(ROBOTS)) as cl:
            assert await c.allowed(cl, "https://a.test/public/x")

    async def test_禁止されたパスは弾く(self):
        c = RobotsCache()
        async with client_for(serving(ROBOTS)) as cl:
            assert not await c.allowed(cl, "https://a.test/private/x")

    async def test_自分のUAへの禁止が効く(self):
        c = RobotsCache(RobotsPolicy(user_agent="badbot"))
        async with client_for(serving(ROBOTS)) as cl:
            assert not await c.allowed(cl, "https://a.test/anything")

    async def test_robots_txtが無ければ制限なし(self):
        """404 は「禁止」ではない。"""
        c = RobotsCache()
        async with client_for(serving("", status=404)) as cl:
            assert await c.allowed(cl, "https://a.test/private/x")

    async def test_403は拒否と解釈する(self):
        """robots.txt を見せない相手には入らない。"""
        c = RobotsCache()
        async with client_for(serving("", status=403)) as cl:
            assert not await c.allowed(cl, "https://a.test/x")

    async def test_5xxでは止めない(self):
        """相手の一時障害でこちらの収集が全停止するのは過剰。"""
        c = RobotsCache()
        async with client_for(serving("", status=503)) as cl:
            assert await c.allowed(cl, "https://a.test/x")

    async def test_取得失敗でも止めない(self):
        def boom(request):
            raise httpx.ConnectError("届かない")

        c = RobotsCache()
        async with client_for(boom) as cl:
            assert await c.allowed(cl, "https://a.test/x")

    async def test_ignore指定なら取りに行きもしない(self):
        calls = []
        c = RobotsCache(RobotsPolicy(ignore=True))
        async with client_for(serving(ROBOTS, calls=calls)) as cl:
            assert await c.allowed(cl, "https://a.test/private/x")
        assert calls == [], "ignore の時は robots.txt を取得しない"


class TestCrawl_delay:
    async def test_指定を読む(self):
        c = RobotsCache()
        async with client_for(serving(ROBOTS)) as cl:
            assert await c.crawl_delay(cl, "https://a.test/x") == 2.0

    async def test_指定が無ければNone(self):
        c = RobotsCache()
        async with client_for(serving("User-agent: *\nDisallow:\n")) as cl:
            assert await c.crawl_delay(cl, "https://a.test/x") is None

    async def test_Request_rateから換算する(self):
        body = "User-agent: *\nRequest-rate: 1/5\n"
        c = RobotsCache()
        async with client_for(serving(body)) as cl:
            assert await c.crawl_delay(cl, "https://a.test/x") == 5.0

    async def test_ignore指定ならNone(self):
        c = RobotsCache(RobotsPolicy(ignore=True))
        async with client_for(serving(ROBOTS)) as cl:
            assert await c.crawl_delay(cl, "https://a.test/x") is None


class Testキャッシュ:
    async def test_同じホストへは一度しか取りに行かない(self):
        calls = []
        c = RobotsCache()
        async with client_for(serving(ROBOTS, calls=calls)) as cl:
            for _ in range(5):
                await c.allowed(cl, "https://a.test/x")
        assert len(calls) == 1

    async def test_ホストが違えば別々に取る(self):
        calls = []
        c = RobotsCache()
        async with client_for(serving(ROBOTS, calls=calls)) as cl:
            await c.allowed(cl, "https://a.test/x")
            await c.allowed(cl, "https://b.test/x")
        assert len(calls) == 2

    async def test_TTLが切れたら取り直す(self):
        calls = []
        c = RobotsCache(RobotsPolicy(ttl_sec=0.0))
        async with client_for(serving(ROBOTS, calls=calls)) as cl:
            await c.allowed(cl, "https://a.test/x")
            await c.allowed(cl, "https://a.test/x")
        assert len(calls) == 2
