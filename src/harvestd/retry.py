"""再試行。指数バックオフ＋ジッタ。

ジッタを入れるのは、複数のソースが同じ相手を見ている時に再試行が
足並みを揃えてしまうため。障害から復帰した瞬間に全員が同時に殴ると
相手をもう一度落とす。

`Retry-After` が返ってきたらそちらを優先する。相手が待てと言っている
秒数を無視してバックオフ計算に任せると、429 を繰り返して弾かれる。
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

import httpx

log = logging.getLogger(__name__)

T = TypeVar("T")

#: 再試行しても意味があるステータス。4xx は基本的に諦める（こちらの誤り）が、
#: 408/425/429 は時間で解決しうる。
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class GaveUp(Exception):
    """上限まで再試行しても成功しなかった。"""

    def __init__(self, attempts: int, last: BaseException) -> None:
        super().__init__(f"{attempts}回試行して失敗: {last!r}")
        self.attempts = attempts
        self.last = last


@dataclass
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 60.0
    #: 算出した待ち時間に掛ける乱数の幅。0.5 なら 50%〜100% の範囲に散る。
    jitter: float = 0.5

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_delay)
        raw = min(self.base_delay * (2.0 ** (attempt - 1)), self.max_delay)
        return float(raw * (1.0 - self.jitter * random.random()))


def _retry_after(exc: BaseException) -> float | None:
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    raw = exc.response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        # HTTP-date 形式。ここでは扱わず通常のバックオフに任せる。
        return None


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS
    # 接続断・タイムアウトは常駐収集では日常的に起きる。
    return isinstance(exc, httpx.TransportError)


async def with_retry(
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy | None = None,
    *,
    label: str = "",
) -> T:
    """`fn` を成功するまで再試行する。"""
    pol = policy or RetryPolicy()
    last: BaseException | None = None

    for attempt in range(1, pol.max_attempts + 1):
        try:
            return await fn()
        except Exception as exc:  # noqa: BLE001 - 呼び出し側の任意処理を包む
            if not is_retryable(exc):
                raise
            last = exc
            if attempt >= pol.max_attempts:
                break
            wait = pol.delay_for(attempt, _retry_after(exc))
            log.warning(
                "%s 失敗 (%d/%d): %s — %.1f秒後に再試行",
                label or "リクエスト",
                attempt,
                pol.max_attempts,
                exc,
                wait,
            )
            await asyncio.sleep(wait)

    assert last is not None
    raise GaveUp(pol.max_attempts, last)
