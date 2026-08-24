"""常駐して収集し続ける本体。

設計上の要点は 3 つ。

1. **1 ソースの失敗で全体を止めない。** 収集対象が 8 本あって 1 本の
   相手が落ちている時、残り 7 本は動き続けるべき。各ソースを独立した
   タスクにして例外をそこで閉じ込める。
2. **SIGTERM で確実に落とす。** systemd は停止時に SIGTERM を送る。
   受けたらバッファを吐いてから終わる。ここを作らないと停止のたびに
   末尾が欠ける。
3. **状態を外から見えるようにする。** 常駐プロセスは「動いているが
   何も取れていない」が最悪の失敗。最終成功時刻を JSON に書き出して、
   監視側が拾えるようにする。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import tempfile
import time
from dataclasses import asdict, dataclass, field

import httpx

from .config import Config
from .retry import GaveUp, with_retry
from .robots import RobotsCache
from .sink import CsvSink
from .source import ExtractError, Source
from .throttle import HostThrottle

log = logging.getLogger("harvestd")


@dataclass
class SourceStats:
    name: str
    cycles: int = 0
    rows_written: int = 0
    rows_skipped: int = 0
    errors: int = 0
    last_ok: float | None = None
    last_error: str | None = None
    blocked_by_robots: bool = False


@dataclass
class RunStats:
    started_at: float = field(default_factory=time.time)
    sources: dict[str, SourceStats] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "started_at": self.started_at,
                "uptime_sec": round(time.time() - self.started_at, 1),
                "sources": {k: asdict(v) for k, v in self.sources.items()},
            },
            ensure_ascii=False,
            indent=2,
        )


class Runner:
    def __init__(
        self, config: Config, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        # transport はテストで相手側の応答を差し込むための口。実運用では None。
        self._transport = transport
        self.config = config
        self.stats = RunStats()
        self._robots = RobotsCache(config.robots)
        self._throttle = HostThrottle(config.default_limit)
        for host, limit in config.host_limits.items():
            self._throttle.set_limit(host, limit)
        self._stop = asyncio.Event()
        self._sinks: list[CsvSink] = []

    def stop(self) -> None:
        """収集を止める。各ソースは現在の周期を終えてから抜ける。"""
        self._stop.set()

    # -- 状態の書き出し ----------------------------------------------------

    def _write_state(self) -> None:
        """稼働状況を原子的に書き出す。

        書き換え途中のファイルを監視側が読むと壊れた JSON を掴むので、
        別名で書いてから rename する。
        """
        path = self.config.state_path
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(self.stats.to_json())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    # -- 1 ソースぶんのループ ----------------------------------------------

    async def _fetch(self, client: httpx.AsyncClient, src: Source) -> tuple[bytes, object]:
        delay = await self._robots.crawl_delay(client, src.url)
        await self._throttle.acquire(src.url, delay)

        async def once() -> httpx.Response:
            resp = await client.get(src.url, headers=src.headers, timeout=30.0)
            resp.raise_for_status()
            return resp

        resp = await with_retry(once, self.config.retry, label=src.name)
        payload = resp.json() if src.kind == "json" else None
        return resp.content, payload

    async def _run_source(self, client: httpx.AsyncClient, src: Source) -> None:
        st = SourceStats(name=src.name)
        self.stats.sources[src.name] = st

        if not await self._robots.allowed(client, src.url):
            st.blocked_by_robots = True
            st.last_error = "robots.txt により拒否されています"
            log.error("%s: robots.txt が許可していないため収集しません (%s)", src.name, src.url)
            self._write_state()
            return

        sink = CsvSink(
            self.config.out_dir / f"{src.name}.csv",
            src.columns,
            key=src.key,
            rotate_daily=src.rotate_daily,
        )
        self._sinks.append(sink)

        log.info("%s: 収集開始 (%.0f秒ごと)", src.name, src.interval)
        try:
            while not self._stop.is_set():
                cycle_start = time.monotonic()
                try:
                    body, payload = await self._fetch(client, src)
                    rows = src.extract(body, payload)
                    written = sink.write(rows)
                    st.cycles += 1
                    st.rows_written += written
                    st.rows_skipped = sink.skipped
                    st.last_ok = time.time()
                    if written:
                        log.debug("%s: %d行 (重複除外 %d)", src.name, written, sink.skipped)
                except (GaveUp, ExtractError, httpx.HTTPError, ValueError) as exc:
                    # 個々の失敗は記録して次の周期へ。ここで抜けると
                    # 相手の一時障害で収集が永久に止まる。
                    st.errors += 1
                    st.last_error = f"{type(exc).__name__}: {exc}"
                    log.error("%s: %s", src.name, st.last_error)

                self._write_state()

                elapsed = time.monotonic() - cycle_start
                wait = max(0.0, src.interval - elapsed)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=wait)
        finally:
            sink.close()
            log.info("%s: 停止 (書込 %d行 / 重複除外 %d / 失敗 %d回)",
                     src.name, st.rows_written, st.rows_skipped, st.errors)

    # -- 起動 --------------------------------------------------------------

    def _install_signals(self, loop: asyncio.AbstractEventLoop) -> None:
        def handle(sig: signal.Signals) -> None:
            log.info("%s を受信。書き出してから停止します", sig.name)
            self._stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, handle, sig)

    async def run(self) -> None:
        self._install_signals(asyncio.get_running_loop())
        self.config.out_dir.mkdir(parents=True, exist_ok=True)

        headers = {"User-Agent": self.config.user_agent}
        async with httpx.AsyncClient(
            headers=headers, follow_redirects=True, transport=self._transport
        ) as client:
            tasks = [
                asyncio.create_task(self._run_source(client, s), name=s.name)
                for s in self.config.sources
            ]
            try:
                await asyncio.gather(*tasks)
            finally:
                self._stop.set()
                for sink in self._sinks:
                    sink.close()
                self._write_state()
