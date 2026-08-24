"""収集結果の書き出し。

常駐収集で実際に問題になるのは、書式でも速度でもなく **再起動と重複** だった。

多くの API は「直近 N 件」を毎回返す。ポーリング間隔がその N 件分より短ければ
毎回同じ行が返ってくるので、素朴に追記すると同じデータが何重にも入る。
systemd の `Restart=always` と組み合わさると、再起動のたびに増える。

対策は、起動時に既存ファイルからキーを読み直して突き合わせること。ただし
全部をメモリに載せると数百万行で破綻するので、直近 `dedup_window` 件だけ
保持する。API が返す件数より十分大きく取れば取りこぼさない。

日付でのローテーションも入れてある。単一 CSV が数百 MB まで育つと、
後段の読み込みも転送も扱いにくくなる。
"""

from __future__ import annotations

import csv
import os
from collections import deque
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path
from typing import IO, Any

#: 重複判定のために覚えておく直近の件数。API の1回の返却件数の
#: 10倍程度を目安にする。
DEFAULT_DEDUP_WINDOW = 5000


class CsvSink:
    """追記専用 CSV。ヘッダ管理・重複排除・日次ローテーションつき。

    `key` に列名を渡すとその列で重複を弾く。渡さなければ素通しで追記する。
    """

    def __init__(
        self,
        path: Path | str,
        header: Sequence[str],
        *,
        key: str | None = None,
        dedup_window: int = DEFAULT_DEDUP_WINDOW,
        rotate_daily: bool = False,
        fsync_every: int = 100,
    ) -> None:
        self._base = Path(path)
        self._header = list(header)
        self._rotate_daily = rotate_daily
        self._fsync_every = max(1, fsync_every)

        if key is not None and key not in self._header:
            raise ValueError(f"重複判定キー {key!r} がヘッダ {self._header} にありません")
        self._key_index = self._header.index(key) if key is not None else None

        self._window = dedup_window
        self._seen_order: deque[str] = deque(maxlen=dedup_window)
        self._seen: set[str] = set()

        self._fh: IO[str] | None = None
        self._writer: Any = None
        self._current: Path | None = None
        self._since_sync = 0
        self.written = 0
        self.skipped = 0

    # -- ファイル切り替え ------------------------------------------------

    def _path_for(self, today: date) -> Path:
        if not self._rotate_daily:
            return self._base
        return self._base.with_name(f"{self._base.stem}.{today:%Y-%m-%d}{self._base.suffix}")

    def _load_seen(self, path: Path) -> None:
        """既存ファイルの末尾からキーを読み直す。

        再起動直後に重複を書かないための処理。ファイル全体を読むが、
        保持するのは直近 `dedup_window` 件だけなのでメモリは一定。
        """
        self._seen_order.clear()
        self._seen.clear()
        if self._key_index is None or not path.exists():
            return
        with path.open(newline="", encoding="utf-8") as fh:
            reader = csv.reader(fh)
            next(reader, None)  # ヘッダ
            for row in reader:
                if len(row) > self._key_index:
                    self._seen_order.append(row[self._key_index])
        self._seen = set(self._seen_order)

    def _ensure_open(self) -> None:
        target = self._path_for(date.today())
        if self._fh is not None and self._current == target:
            return

        self.close()
        target.parent.mkdir(parents=True, exist_ok=True)
        fresh = not target.exists() or target.stat().st_size == 0
        self._load_seen(target)

        self._fh = target.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._fh)
        if fresh:
            self._writer.writerow(self._header)
        self._current = target

    # -- 書き込み --------------------------------------------------------

    def write(self, rows: Iterable[Sequence[Any]]) -> int:
        """行を追記する。実際に書いた件数を返す（重複は除く）。"""
        self._ensure_open()
        assert self._fh is not None

        count = 0
        for row in rows:
            if self._key_index is not None:
                k = str(row[self._key_index])
                if k in self._seen:
                    self.skipped += 1
                    continue
                if len(self._seen_order) == self._window and self._seen_order:
                    self._seen.discard(self._seen_order[0])
                self._seen_order.append(k)
                self._seen.add(k)
            self._writer.writerow(row)
            count += 1

        self.written += count
        self._since_sync += count
        if self._since_sync >= self._fsync_every:
            self.flush()
        return count

    def flush(self) -> None:
        """OS のページキャッシュではなくディスクまで確実に落とす。

        電源断で数十分ぶんの収集が消えるのを防ぐ。SD カードでは fsync が
        高価なので毎行ではなく `fsync_every` 件ごとにまとめる。
        """
        if self._fh is None:
            return
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._since_sync = 0

    def close(self) -> None:
        if self._fh is not None:
            self.flush()
            self._fh.close()
            self._fh = None
            self._writer = None
            self._current = None

    def __enter__(self) -> CsvSink:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
