"""収集対象の定義と、応答から行を取り出す処理。

JSON API と HTML の両方を同じ形（列名 -> 取り出し方）で書けるようにしてある。
案件では「最初は API があると聞いていたが実は HTML だった」が普通に起きるので、
切り替えが設定 1 行で済む形にした。

セレクタは意図的に貧弱にしてある。JSON はドット区切りのパス、HTML は CSS
セレクタだけ。任意の式を評価できるようにすると設定ファイルがプログラムに
なり、レビューも引き継ぎもできなくなる。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from selectolax.parser import HTMLParser, Node


class ExtractError(Exception):
    """応答の構造が想定と違う。"""


def dig(data: Any, path: str) -> Any:
    """ドット区切りのパスで JSON を辿る。

    `a.b.0.c` のように数値は配列添字として扱う。空文字は data 自身を指す。
    見つからなければ None（例外にしない — 欠損は日常的に起きるため）。
    """
    if path == "":
        return data
    cur = data
    for part in path.split("."):
        if cur is None:
            return None
        if part.isdigit() and isinstance(cur, (list, tuple)):
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


@dataclass
class Field:
    """1列の取り出し方。

    HTML では `selector` で節点を選び、`attr` があれば属性を、無ければ
    テキストを取る。JSON では `selector` をドットパスとして使う。
    """

    selector: str
    attr: str | None = None
    #: 見つからなかった時に入れる値。
    default: Any = ""


@dataclass
class Source:
    name: str
    url: str
    #: "json" か "html"。
    kind: str = "json"
    #: 行の集合を指すセレクタ。JSON はドットパス、HTML は CSS セレクタ。
    rows: str = ""
    fields: dict[str, Field] = field(default_factory=dict)
    #: 収集間隔（秒）。
    interval: float = 300.0
    #: 重複判定に使う列名。
    key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    #: 日次でファイルを分けるか。
    rotate_daily: bool = False

    def __post_init__(self) -> None:
        if self.kind not in ("json", "html"):
            raise ValueError(f"kind は json か html: {self.kind!r}")
        if not self.fields:
            raise ValueError(f"{self.name}: fields が空です")

    @property
    def columns(self) -> list[str]:
        return list(self.fields)

    # -- 抽出 ------------------------------------------------------------

    def extract(self, body: str | bytes, payload: Any = None) -> list[list[Any]]:
        if self.kind == "json":
            return self._extract_json(payload)
        return self._extract_html(body)

    def _extract_json(self, payload: Any) -> list[list[Any]]:
        container = dig(payload, self.rows)
        if container is None:
            raise ExtractError(f"{self.name}: rows={self.rows!r} が見つかりません")
        if isinstance(container, dict):
            container = [container]
        if not isinstance(container, list):
            raise ExtractError(
                f"{self.name}: rows={self.rows!r} が配列ではありません ({type(container).__name__})"
            )

        out: list[list[Any]] = []
        for item in container:
            row: list[Any] = []
            for spec in self.fields.values():
                value = dig(item, spec.selector)
                row.append(spec.default if value is None else value)
            out.append(row)
        return out

    def _extract_html(self, body: str | bytes) -> list[list[Any]]:
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        tree = HTMLParser(text)
        nodes = tree.css(self.rows) if self.rows else [tree.body or tree.root]

        out: list[list[Any]] = []
        for node in nodes:
            if node is None:
                continue
            row: list[Any] = []
            for spec in self.fields.values():
                row.append(self._pick(node, spec))
            out.append(row)
        return out

    @staticmethod
    def _pick(node: Node, spec: Field) -> Any:
        target = node.css_first(spec.selector) if spec.selector else node
        if target is None:
            return spec.default
        if spec.attr:
            value = target.attributes.get(spec.attr)
            return spec.default if value is None else value
        return target.text(strip=True)
