"""設定の読み込みと検証。誤りは起動時に落とす（走ってから気づくと穴が開く）。"""

from __future__ import annotations

import pytest

from harvestd.config import ConfigError, load

MINIMAL = """
sources:
  - name: s1
    url: https://a.test/api
    rows: items
    fields:
      id: id
      名前: name
"""


def write(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text, encoding="utf-8")
    return p


class Test最小構成:
    def test_読める(self, tmp_path):
        cfg = load(write(tmp_path, MINIMAL))
        assert len(cfg.sources) == 1
        s = cfg.sources[0]
        assert (s.name, s.kind, s.interval) == ("s1", "json", 300.0)
        assert s.columns == ["id", "名前"]

    def test_既定値(self, tmp_path):
        cfg = load(write(tmp_path, MINIMAL))
        assert cfg.robots.ignore is False, "robots は既定で遵守"
        assert cfg.retry.max_attempts == 5
        assert str(cfg.out_dir) == "data"


class Test検証:
    def test_ファイルが無ければ落ちる(self, tmp_path):
        with pytest.raises(ConfigError, match="見つかりません"):
            load(tmp_path / "無い.yaml")

    def test_壊れたYAMLは落ちる(self, tmp_path):
        with pytest.raises(ConfigError, match="YAML"):
            load(write(tmp_path, "sources: [\n  - name:"))

    def test_sourcesが無ければ落ちる(self, tmp_path):
        with pytest.raises(ConfigError, match="sources"):
            load(write(tmp_path, "out_dir: data\n"))

    def test_urlが無ければ落ちる(self, tmp_path):
        with pytest.raises(ConfigError, match="url は必須"):
            load(write(tmp_path, "sources:\n  - name: s\n    fields:\n      a: a\n"))

    def test_fieldsが空なら落ちる(self, tmp_path):
        with pytest.raises(ConfigError, match="fields"):
            load(write(tmp_path, "sources:\n  - name: s\n    url: https://a.test/\n"))

    def test_keyがfieldsに無ければ落ちる(self, tmp_path):
        text = MINIMAL + "    key: 存在しない列\n"
        with pytest.raises(ConfigError, match="key="):
            load(write(tmp_path, text))

    def test_source名の重複は落ちる(self, tmp_path):
        with pytest.raises(ConfigError, match="重複"):
            load(write(tmp_path, MINIMAL + MINIMAL.replace("sources:\n", "")))

    def test_未知のkindは落ちる(self, tmp_path):
        with pytest.raises(ValueError, match="json か html"):
            load(write(tmp_path, MINIMAL.replace("rows: items", "kind: xml\n    rows: items")))


FULL = """
out_dir: /tmp/out
user_agent: "mybot/1.0 (+mailto:me@example.test)"
state_path: /tmp/out/state.json

robots:
  ignore: false
  ttl_sec: 600

retry:
  max_attempts: 3
  base_delay: 2.0
  max_delay: 30.0

rate_limit:
  default:
    min_interval: 1.5
    burst: 2
  hosts:
    slow.test:
      min_interval: 10.0

sources:
  - name: html_src
    url: https://slow.test/list
    kind: html
    rows: "li.row"
    interval: 600
    rotate_daily: true
    key: URL
    headers:
      Accept-Language: ja
    fields:
      名前: "span.n"
      URL:
        selector: "a"
        attr: href
        default: "—"
"""


class Test全項目:
    def test_全部読める(self, tmp_path):
        cfg = load(write(tmp_path, FULL))
        assert cfg.user_agent.startswith("mybot/1.0")
        assert cfg.robots.ttl_sec == 600
        assert cfg.robots.user_agent == cfg.user_agent, "UA は robots 判定にも使う"
        assert cfg.retry.max_attempts == 3
        assert cfg.default_limit.burst == 2
        assert cfg.host_limits["slow.test"].min_interval == 10.0
        assert cfg.state_path is not None

        s = cfg.sources[0]
        assert (s.kind, s.rotate_daily, s.key) == ("html", True, "URL")
        assert s.headers == {"Accept-Language": "ja"}
        assert s.fields["URL"].attr == "href"
        assert s.fields["URL"].default == "—"
        assert s.fields["名前"].attr is None, "文字列指定は selector のみ"


class TestHTTPヘッダのASCII検査:
    """実装中に実際に踏んだ不具合の再発防止。

    HTTP ヘッダ値は latin-1 までしか運べない。日本語を入れると送信時に
    UnicodeEncodeError になるが、常駐プロセスでは「起動はしたが毎周期
    失敗し続ける」という気づきにくい形で出る。起動時に落とす。
    """

    def test_既定のUser_Agentは送信できる(self, tmp_path):
        cfg = load(write(tmp_path, MINIMAL))
        cfg.user_agent.encode("latin-1")  # 例外が出なければよい

    def test_日本語のUser_Agentは起動時に落ちる(self, tmp_path):
        text = 'user_agent: "収集ボット/1.0"\n' + MINIMAL
        with pytest.raises(ConfigError, match="非 ASCII"):
            load(write(tmp_path, text))

    def test_日本語のヘッダ値は起動時に落ちる(self, tmp_path):
        text = MINIMAL + '    headers:\n      X-Note: "テスト"\n'
        with pytest.raises(ConfigError, match="非 ASCII"):
            load(write(tmp_path, text))

    def test_ASCIIのヘッダは通る(self, tmp_path):
        text = MINIMAL + "    headers:\n      Accept-Language: ja\n"
        cfg = load(write(tmp_path, text))
        assert cfg.sources[0].headers == {"Accept-Language": "ja"}
