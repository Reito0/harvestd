"""コマンドライン。

    harvestd check   config.yaml     設定を検証する（ネットワーク不要）
    harvestd probe   config.yaml     1周だけ取得して結果を見せる（保存しない）
    harvestd run     config.yaml     常駐して収集し続ける
    harvestd stats   config.yaml     稼働状況を見る
    harvestd install config.yaml     systemd unit を生成する

`probe` を分けてあるのが要点。設定を書いてすぐ `run` すると、
セレクタの誤りに気づかないまま「動いているが空」の状態で放置される。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from .config import Config, ConfigError, load
from .runner import Runner
from .source import Source
from .unit import install_hint, render


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def cmd_check(cfg: Config, _: argparse.Namespace) -> int:
    print(f"設定 OK — ソース {len(cfg.sources)} 件、出力先 {cfg.out_dir}")
    print(f"User-Agent: {cfg.user_agent}")
    print(f"robots.txt: {'無視（明示指定）' if cfg.robots.ignore else '遵守'}")
    print(f"既定レート: {cfg.default_limit.min_interval}秒間隔 / burst {cfg.default_limit.burst}")
    for host, lim in cfg.host_limits.items():
        print(f"  {host}: {lim.min_interval}秒間隔 / burst {lim.burst}")
    print()
    for s in cfg.sources:
        key = f" key={s.key}" if s.key else ""
        print(f"  [{s.name}] {s.kind} {s.interval:.0f}秒ごと{key}")
        print(f"      {s.url}")
        print(f"      列: {', '.join(s.columns)}")
    return 0


async def _probe(cfg: Config, limit: int) -> int:
    runner = Runner(cfg)
    failed = 0
    headers = {"User-Agent": cfg.user_agent}
    async with httpx.AsyncClient(headers=headers, follow_redirects=True) as client:
        for src in cfg.sources:
            print(f"\n=== {src.name} ===")
            allowed = await runner._robots.allowed(client, src.url)  # noqa: SLF001
            if not allowed:
                print("  robots.txt により拒否されています。収集しません。")
                failed += 1
                continue
            delay = await runner._robots.crawl_delay(client, src.url)  # noqa: SLF001
            if delay:
                print(f"  robots.txt の Crawl-delay: {delay}秒（設定より長ければ優先されます）")
            try:
                t0 = time.monotonic()
                body, payload = await runner._fetch(client, src)  # noqa: SLF001
                rows = src.extract(body, payload)
                dt = time.monotonic() - t0
            except Exception as exc:  # noqa: BLE001 - 診断用なので全部見せる
                print(f"  失敗: {type(exc).__name__}: {exc}")
                failed += 1
                continue

            print(f"  {len(rows)}行 / {dt:.2f}秒")
            if not rows:
                print("  ⚠ 0行です。rows セレクタを確認してください。")
                failed += 1

            if not _check_key(src, rows):
                failed += 1

            for row in rows[:limit]:
                print("   ", dict(zip(src.columns, row, strict=True)))
    return 1 if failed else 0


def _check_key(src: Source, rows: list[list[Any]]) -> bool:
    """重複判定キーが本当に一意か、1回の取得結果の中で検算する。

    **キーの選択ミスは最も見つけにくい事故**。一意でない列をキーにすると
    重複排除が正常なデータを捨て、しかも「重複を除外しました」という
    正常なログを出し続けるので気づけない。走らせる前にここで止める。
    """
    if src.key is None or not rows:
        return True

    idx = src.columns.index(src.key)
    values = [str(r[idx]) for r in rows]
    unique = len(set(values))
    if unique == len(values):
        print(f"  キー {src.key!r}: {unique}件すべて一意 — 重複排除に使えます")
        return True

    dup = len(values) - unique
    print(
        f"  ⚠ キー {src.key!r} が一意ではありません: {len(values)}行中 {unique}種 "
        f"（{dup}行が失われます）"
    )
    counts = Counter(values)
    worst, n = counts.most_common(1)[0]
    print(f"    例: {worst!r} が {n} 回出現しています。")
    print("    別の列をキーにするか、key を外してください。")

    for name in src.columns:
        if name == src.key:
            continue
        i = src.columns.index(name)
        if len({str(r[i]) for r in rows}) == len(rows):
            print(f"    候補: {name!r} はこの取得結果では一意です。")
    return False


def cmd_probe(cfg: Config, args: argparse.Namespace) -> int:
    return asyncio.run(_probe(cfg, args.limit))


def cmd_run(cfg: Config, _: argparse.Namespace) -> int:
    asyncio.run(Runner(cfg).run())
    return 0


def cmd_stats(cfg: Config, _: argparse.Namespace) -> int:
    if cfg.state_path is None:
        print("state_path が設定されていません", file=sys.stderr)
        return 2
    if not cfg.state_path.exists():
        print(f"まだ状態ファイルがありません: {cfg.state_path}", file=sys.stderr)
        return 1

    data = json.loads(cfg.state_path.read_text(encoding="utf-8"))
    up = data.get("uptime_sec", 0)
    print(f"稼働 {up / 3600:.1f} 時間")
    now = time.time()
    for name, s in data.get("sources", {}).items():
        last = s.get("last_ok")
        ago = f"{now - last:.0f}秒前" if last else "まだ成功なし"
        flag = " ⚠robots拒否" if s.get("blocked_by_robots") else ""
        print(
            f"  [{name}] 周期{s['cycles']} 書込{s['rows_written']} "
            f"重複{s['rows_skipped']} 失敗{s['errors']} 最終成功 {ago}{flag}"
        )
        if s.get("last_error"):
            print(f"      直近の失敗: {s['last_error']}")
    return 0


def cmd_install(cfg: Config, args: argparse.Namespace) -> int:
    name = args.name or Path(args.config).stem
    text = render(name, args.config, python=sys.executable)
    default_dir = Path.home() / ".config/systemd/user"
    out = Path(args.output) if args.output else default_dir / f"harvestd-{name}.service"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(install_hint(name, out))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harvestd", description="常駐データ収集")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name, help_text in [
        ("check", "設定を検証する"),
        ("probe", "1周だけ取得して結果を見る"),
        ("run", "常駐して収集する"),
        ("stats", "稼働状況を見る"),
        ("install", "systemd unit を生成する"),
    ]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("config", help="設定 YAML")
        if name == "probe":
            p.add_argument("--limit", type=int, default=3, help="表示する行数")
        if name == "install":
            p.add_argument("--name", help="unit 名（既定は設定ファイル名）")
            p.add_argument("--output", help="出力先")

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    try:
        cfg = load(args.config)
    except ConfigError as exc:
        print(f"設定エラー: {exc}", file=sys.stderr)
        return 2

    handlers = {
        "check": cmd_check,
        "probe": cmd_probe,
        "run": cmd_run,
        "stats": cmd_stats,
        "install": cmd_install,
    }
    try:
        return handlers[args.cmd](cfg, args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
