"""応答から行を取り出す部分。"""

from __future__ import annotations

import pytest

from harvestd.source import ExtractError, Field, Source, dig


class Testdig:
    def test_辿れる(self):
        assert dig({"a": {"b": [10, 20]}}, "a.b.1") == 20

    def test_空パスは自身(self):
        assert dig({"a": 1}, "") == {"a": 1}

    def test_見つからなければNone(self):
        assert dig({"a": 1}, "a.b.c") is None
        assert dig({"a": [1]}, "a.5") is None


def _json_source(**kw):
    return Source(
        name="s",
        url="https://example.test/x",
        kind="json",
        rows=kw.pop("rows", "items"),
        fields=kw.pop("fields", {"id": Field("id"), "名前": Field("name")}),
        **kw,
    )


class TestJSON:
    def test_配列から取り出す(self):
        src = _json_source()
        payload = {"items": [{"id": 1, "name": "あ"}, {"id": 2, "name": "い"}]}
        assert src.extract(b"", payload) == [[1, "あ"], [2, "い"]]

    def test_単一オブジェクトも1行として扱う(self):
        src = _json_source(rows="item")
        assert src.extract(b"", {"item": {"id": 7, "name": "ぬ"}}) == [[7, "ぬ"]]

    def test_欠損はdefaultで埋まる(self):
        src = _json_source(fields={"id": Field("id"), "名前": Field("name", default="不明")})
        assert src.extract(b"", {"items": [{"id": 1}]}) == [[1, "不明"]]

    def test_rowsが見つからなければ落ちる(self):
        with pytest.raises(ExtractError, match="見つかりません"):
            _json_source().extract(b"", {"other": []})

    def test_rowsが配列でなければ落ちる(self):
        with pytest.raises(ExtractError, match="配列ではありません"):
            _json_source().extract(b"", {"items": "文字列"})


HTML = """
<html><body>
  <ul class="list">
    <li class="row"><span class="n">あ</span><a href="/a">詳細</a></li>
    <li class="row"><span class="n">い</span><a href="/b">詳細</a></li>
  </ul>
</body></html>
"""


class TestHTML:
    def test_CSSセレクタで取り出す(self):
        src = Source(
            name="s", url="https://example.test/", kind="html", rows="li.row",
            fields={"名前": Field("span.n"), "URL": Field("a", attr="href")},
        )
        assert src.extract(HTML) == [["あ", "/a"], ["い", "/b"]]

    def test_属性が無ければdefault(self):
        src = Source(
            name="s", url="https://example.test/", kind="html", rows="li.row",
            fields={"x": Field("span.n", attr="data-x", default="—")},
        )
        assert src.extract(HTML) == [["—"], ["—"]]

    def test_節点が無ければdefault(self):
        src = Source(
            name="s", url="https://example.test/", kind="html", rows="li.row",
            fields={"x": Field("span.missing", default="無")},
        )
        assert src.extract(HTML) == [["無"], ["無"]]

    def test_bytesも受ける(self):
        src = Source(
            name="s", url="https://example.test/", kind="html", rows="li.row",
            fields={"名前": Field("span.n")},
        )
        assert src.extract(HTML.encode("utf-8")) == [["あ"], ["い"]]


class Test構築時の検証:
    def test_未知のkindは弾く(self):
        with pytest.raises(ValueError, match="json か html"):
            Source(name="s", url="u", kind="xml", fields={"a": Field("a")})

    def test_fieldsが空なら弾く(self):
        with pytest.raises(ValueError, match="fields が空"):
            Source(name="s", url="u", fields={})
