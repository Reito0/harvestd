"""Runner の統合テスト。相手側を MockTransport で作り、一通り走らせる。

ここで確かめたいのは個々の部品ではなく「常駐させた時に壊れないか」:
1周して書けるか、1本落ちても他が生きるか、停止で取りこぼさないか。
"""

from __future__ import annotations

import asyncio
import csv
import json

import httpx

from harvestd.config import Config
from harvestd.runner import Runner
from harvestd.source import Field, Source
from harvestd.throttle import Limit


def read(path):
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def src(name="s", url="https://a.test/api", **kw):
    return Source(
        name=name,
        url=url,
        kind=kw.pop("kind", "json"),
        rows=kw.pop("rows", "items"),
        fields=kw.pop("fields", {"id": Field("id"), "v": Field("v")}),
        interval=kw.pop("interval", 0.05),
        key=kw.pop("key", "id"),
        **kw,
    )


def cfg(tmp_path, sources, **kw):
    return Config(
        sources=sources,
        out_dir=tmp_path / "out",
        state_path=tmp_path / "out" / "state.json",
        default_limit=Limit(min_interval=0.0),
        **kw,
    )


def transport(handler):
    return httpx.MockTransport(handler)


async def run_briefly(runner, seconds=0.25):
    """少しだけ走らせて止める。常駐プロセスを外から止める形を再現する。"""
    task = asyncio.create_task(runner.run())
    await asyncio.sleep(seconds)
    runner.stop()
    await asyncio.wait_for(task, timeout=5.0)


class Test基本動作:
    async def test_収集してCSVに書く(self, tmp_path):
        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, json={"items": [{"id": 1, "v": "あ"}]})

        r = Runner(cfg(tmp_path, [src()]), transport=transport(handler))
        await run_briefly(r)

        rows = read(tmp_path / "out" / "s.csv")
        assert rows[0] == ["id", "v"]
        assert rows[1] == ["1", "あ"]

    async def test_同じデータを返し続けても重複しない(self, tmp_path):
        """毎周期おなじ3件を返す相手。何周しても3行のはず。"""

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(
                200, json={"items": [{"id": i, "v": str(i)} for i in (1, 2, 3)]}
            )

        r = Runner(cfg(tmp_path, [src(interval=0.02)]), transport=transport(handler))
        await run_briefly(r, seconds=0.3)

        assert len(read(tmp_path / "out" / "s.csv")) == 4  # ヘッダ + 3行
        st = r.stats.sources["s"]
        assert st.cycles > 3, "何周も回っているはず"
        assert st.rows_written == 3
        assert st.rows_skipped > 0

    async def test_状態ファイルを書く(self, tmp_path):
        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, json={"items": [{"id": 1, "v": "a"}]})

        r = Runner(cfg(tmp_path, [src()]), transport=transport(handler))
        await run_briefly(r)

        state = json.loads((tmp_path / "out" / "state.json").read_text(encoding="utf-8"))
        assert state["sources"]["s"]["rows_written"] == 1
        assert state["sources"]["s"]["last_ok"] is not None
        assert state["uptime_sec"] >= 0


class Test障害への耐性:
    async def test_1本落ちても他は動き続ける(self, tmp_path):
        """本命。片方の相手が500を返し続けても、もう片方は収集を続ける。"""

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            if request.url.host == "broken.test":
                return httpx.Response(500)
            return httpx.Response(200, json={"items": [{"id": 1, "v": "生きてる"}]})

        sources = [
            src(name="ok", url="https://a.test/api"),
            src(name="ng", url="https://broken.test/api"),
        ]
        conf = cfg(tmp_path, sources)
        conf.retry.max_attempts = 2
        conf.retry.base_delay = 0.01
        conf.retry.max_delay = 0.02

        r = Runner(conf, transport=transport(handler))
        await run_briefly(r, seconds=0.3)

        assert read(tmp_path / "out" / "ok.csv")[1] == ["1", "生きてる"]
        assert r.stats.sources["ok"].rows_written == 1
        assert r.stats.sources["ng"].errors > 0
        assert r.stats.sources["ok"].errors == 0

    async def test_一時的な失敗から復帰する(self, tmp_path):
        calls = {"n": 0}

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(503)
            return httpx.Response(200, json={"items": [{"id": 1, "v": "復帰"}]})

        conf = cfg(tmp_path, [src()])
        conf.retry.base_delay = 0.01
        conf.retry.max_delay = 0.02

        r = Runner(conf, transport=transport(handler))
        await run_briefly(r, seconds=0.3)

        assert read(tmp_path / "out" / "s.csv")[1] == ["1", "復帰"]

    async def test_抽出に失敗しても止まらない(self, tmp_path):
        """セレクタが合っていない時、落ちずに記録して次の周期へ行く。"""

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, json={"別の構造": []})

        r = Runner(cfg(tmp_path, [src()]), transport=transport(handler))
        await run_briefly(r, seconds=0.15)

        st = r.stats.sources["s"]
        assert st.errors > 0
        assert "ExtractError" in (st.last_error or "")


class Test規約遵守:
    async def test_robotsが拒否していれば1度も取りに行かない(self, tmp_path):
        fetched = []

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
            fetched.append(str(request.url))
            return httpx.Response(200, json={"items": [{"id": 1, "v": "a"}]})

        r = Runner(cfg(tmp_path, [src()]), transport=transport(handler))
        await run_briefly(r, seconds=0.15)

        assert fetched == [], "禁止されている相手に取得を投げてはいけない"
        assert r.stats.sources["s"].blocked_by_robots is True
        assert not (tmp_path / "out" / "s.csv").exists()


class Test停止:
    async def test_停止時に書き出してから終わる(self, tmp_path):
        """SIGTERM 相当。バッファに残ったぶんが消えないこと。"""

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, json={"items": [{"id": 1, "v": "最後"}]})

        # fsync_every より少ない件数しか書かないので、close されないと消える。
        r = Runner(cfg(tmp_path, [src(interval=10.0)]), transport=transport(handler))
        await run_briefly(r, seconds=0.15)

        assert read(tmp_path / "out" / "s.csv")[1] == ["1", "最後"]

    async def test_長い間隔でも即座に止まる(self, tmp_path):
        """interval が600秒でも、停止要求から待たされないこと。"""

        def handler(request):
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, json={"items": [{"id": 1, "v": "a"}]})

        r = Runner(cfg(tmp_path, [src(interval=600.0)]), transport=transport(handler))
        task = asyncio.create_task(r.run())
        await asyncio.sleep(0.1)
        r.stop()
        await asyncio.wait_for(task, timeout=2.0)  # 600秒待たされたら失敗
