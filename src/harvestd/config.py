"""YAML 設定の読み込み。

設定は 1 ファイルで完結させる。収集対象・間隔・出力先・遵守方針が
1 枚に収まっていれば、引き継ぎの時にコードを読ませずに済む。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .retry import RetryPolicy
from .robots import RobotsPolicy
from .source import Field, Source
from .throttle import Limit

#: 既定の User-Agent。連絡先を含めるのが作法なので、実運用では設定ファイルの
#: `user_agent` で必ず上書きすること。相手のサーバ管理者が問い合わせ先を
#: 持てない収集は、遮断されても文句が言えない。
#:
#: **HTTP ヘッダに日本語は入れられない。** ここを日本語にすると送信時に
#: UnicodeEncodeError で落ちる（実際にこの実装で踏んだ）。`_ascii_header`
#: で起動時に弾くようにしてある。
DEFAULT_USER_AGENT = "harvestd/0.1 (+contact: not-configured)"


class ConfigError(Exception):
    """設定ファイルの誤り。起動時に落とす（走ってから気づくと収集に穴が開く）。"""


@dataclass
class Config:
    sources: list[Source]
    out_dir: Path = Path("data")
    user_agent: str = DEFAULT_USER_AGENT
    robots: RobotsPolicy = field(default_factory=RobotsPolicy)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    default_limit: Limit = field(default_factory=Limit)
    host_limits: dict[str, Limit] = field(default_factory=dict)
    #: 稼働状況を書き出す先。systemd から様子を見るのに使う。
    state_path: Path | None = None


def _ascii_header(value: str, where: str) -> str:
    """HTTP ヘッダに載せられる文字列か検査する。

    ヘッダ値は latin-1 までしか運べない。日本語を入れると送信時点で
    UnicodeEncodeError になるが、常駐プロセスでは「起動はしたが毎周期
    失敗し続ける」形で表面化して気づきにくい。起動時に落とす。
    """
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        raise ConfigError(
            f"{where}: HTTP ヘッダに日本語などの非 ASCII 文字は使えません: {value!r}"
        ) from None
    return value


def _field(name: str, raw: Any) -> Field:
    if isinstance(raw, str):
        return Field(selector=raw)
    if not isinstance(raw, dict):
        raise ConfigError(f"fields.{name}: 文字列かマッピングで書いてください")
    if "selector" not in raw:
        raise ConfigError(f"fields.{name}: selector は必須です")
    return Field(
        selector=str(raw["selector"]),
        attr=raw.get("attr"),
        default=raw.get("default", ""),
    )


def _limit(raw: Any, where: str) -> Limit:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: マッピングで書いてください")
    return Limit(
        min_interval=float(raw.get("min_interval", 1.0)),
        burst=int(raw.get("burst", 1)),
    )


def _source(raw: Any, index: int) -> Source:
    if not isinstance(raw, dict):
        raise ConfigError(f"sources[{index}]: マッピングで書いてください")
    for required in ("name", "url"):
        if required not in raw:
            raise ConfigError(f"sources[{index}]: {required} は必須です")

    fields_raw = raw.get("fields")
    if not isinstance(fields_raw, dict) or not fields_raw:
        raise ConfigError(f"sources[{index}] ({raw['name']}): fields を 1 つ以上書いてください")

    fields = {str(k): _field(str(k), v) for k, v in fields_raw.items()}
    key = raw.get("key")
    if key is not None and str(key) not in fields:
        raise ConfigError(
            f"sources[{index}] ({raw['name']}): key={key!r} が fields にありません"
        )

    return Source(
        name=str(raw["name"]),
        url=str(raw["url"]),
        kind=str(raw.get("kind", "json")),
        rows=str(raw.get("rows", "")),
        fields=fields,
        interval=float(raw.get("interval", 300.0)),
        key=None if key is None else str(key),
        headers={
            _ascii_header(str(k), f"sources[{index}].headers のキー"): _ascii_header(
                str(v), f"sources[{index}].headers.{k}"
            )
            for k, v in (raw.get("headers") or {}).items()
        },
        rotate_daily=bool(raw.get("rotate_daily", False)),
    )


def load(path: Path | str) -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"設定ファイルが見つかりません: {p}")

    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML として読めません: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("最上位はマッピングにしてください")

    sources_raw = raw.get("sources")
    if not isinstance(sources_raw, list) or not sources_raw:
        raise ConfigError("sources を 1 つ以上書いてください")

    sources = [_source(s, i) for i, s in enumerate(sources_raw)]
    names = [s.name for s in sources]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ConfigError(f"source 名が重複しています: {sorted(dupes)}")

    user_agent = _ascii_header(str(raw.get("user_agent", DEFAULT_USER_AGENT)), "user_agent")

    robots_raw = raw.get("robots") or {}
    robots = RobotsPolicy(
        ignore=bool(robots_raw.get("ignore", False)),
        user_agent=user_agent,
        ttl_sec=float(robots_raw.get("ttl_sec", 3600.0)),
    )

    retry_raw = raw.get("retry") or {}
    retry = RetryPolicy(
        max_attempts=int(retry_raw.get("max_attempts", 5)),
        base_delay=float(retry_raw.get("base_delay", 1.0)),
        max_delay=float(retry_raw.get("max_delay", 60.0)),
        jitter=float(retry_raw.get("jitter", 0.5)),
    )

    limits_raw = raw.get("rate_limit") or {}
    default_limit = _limit(limits_raw.get("default", {"min_interval": 1.0}), "rate_limit.default")
    host_limits = {
        str(h): _limit(v, f"rate_limit.hosts.{h}")
        for h, v in (limits_raw.get("hosts") or {}).items()
    }

    state = raw.get("state_path")

    return Config(
        sources=sources,
        out_dir=Path(str(raw.get("out_dir", "data"))),
        user_agent=user_agent,
        robots=robots,
        retry=retry,
        default_limit=default_limit,
        host_limits=host_limits,
        state_path=Path(str(state)) if state else None,
    )
