"""CsvSink。要は「再起動しても重複しないこと」。"""

from __future__ import annotations

import csv
from datetime import date

import pytest

from harvestd.sink import CsvSink


def read(path):
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def test_ヘッダは一度だけ書かれる(tmp_path):
    p = tmp_path / "out.csv"
    with CsvSink(p, ["id", "v"]) as s:
        s.write([["1", "a"]])
    with CsvSink(p, ["id", "v"]) as s:
        s.write([["2", "b"]])

    rows = read(p)
    assert rows[0] == ["id", "v"]
    assert rows.count(["id", "v"]) == 1
    assert rows[1:] == [["1", "a"], ["2", "b"]]


def test_同一プロセス内の重複を弾く(tmp_path):
    p = tmp_path / "out.csv"
    with CsvSink(p, ["id", "v"], key="id") as s:
        assert s.write([["1", "a"], ["2", "b"]]) == 2
        assert s.write([["2", "b"], ["3", "c"]]) == 1
        assert s.skipped == 1

    assert [r[0] for r in read(p)[1:]] == ["1", "2", "3"]


def test_再起動をまたいで重複を弾く(tmp_path):
    """本命。API が直近 N 件を返し続ける状況を再現する。"""
    p = tmp_path / "out.csv"
    batch = [["1", "a"], ["2", "b"], ["3", "c"]]

    with CsvSink(p, ["id", "v"], key="id") as s:
        s.write(batch)

    # プロセスが落ちて再起動。同じ返却をもう一度受ける。
    with CsvSink(p, ["id", "v"], key="id") as s:
        assert s.write(batch) == 0
        assert s.write(batch + [["4", "d"]]) == 1

    assert [r[0] for r in read(p)[1:]] == ["1", "2", "3", "4"]


def test_dedup_window_を超えた古い行は忘れる(tmp_path):
    """メモリを一定に保つ代償。窓を出た行は再度書かれる。

    これは仕様であって不具合ではない。窓を API の返却件数より十分
    大きく取れば実運用では起きない。
    """
    p = tmp_path / "out.csv"
    with CsvSink(p, ["id"], key="id", dedup_window=3) as s:
        s.write([["1"], ["2"], ["3"], ["4"]])
        assert s.write([["1"]]) == 1  # 窓から出たので通る
        assert s.write([["4"]]) == 0  # まだ窓内なので弾かれる


def test_キーがヘッダに無ければ起動時に落ちる(tmp_path):
    with pytest.raises(ValueError, match="重複判定キー"):
        CsvSink(tmp_path / "o.csv", ["a", "b"], key="id")


def test_日次ローテーション(tmp_path):
    p = tmp_path / "out.csv"
    with CsvSink(p, ["id"], rotate_daily=True) as s:
        s.write([["1"]])

    expected = tmp_path / f"out.{date.today():%Y-%m-%d}.csv"
    assert expected.exists()
    assert not p.exists()
    assert read(expected)[1:] == [["1"]]


def test_件数を数えている(tmp_path):
    with CsvSink(tmp_path / "o.csv", ["id"], key="id") as s:
        s.write([["1"], ["2"], ["1"]])
        assert (s.written, s.skipped) == (2, 1)
