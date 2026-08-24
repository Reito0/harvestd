"""systemd の unit ファイルを生成する。

常駐収集は「動かし始める」より「落ちた時に戻ってくる」方が難しい。
手で unit を書くと `Restart=` の指定漏れや作業ディレクトリの取り違えが
起きるので、設定から生成してしまう。

**user 単位で入れる前提**にしてある（`systemctl --user`）。root を
要求しないほうが導入の敷居が低く、収集用途では権限も足りる。
ただしログアウトで止まらないよう linger の有効化が要る（下の手順に出す）。
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

TEMPLATE = """\
[Unit]
Description={description}
# ネットワークが上がる前に起動すると初回が必ず失敗する。
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={workdir}
ExecStart={exec_start}
# 落ちても戻す。収集は穴が開くと後から埋められない。
Restart=always
RestartSec=10
# 停止時は SIGTERM でバッファを吐かせる。余裕を持って待つ。
KillSignal=SIGTERM
TimeoutStopSec=30
StandardOutput=journal
StandardError=journal
SyslogIdentifier={identifier}

[Install]
WantedBy=default.target
"""


def render(
    name: str,
    config_path: Path | str,
    *,
    python: str | None = None,
    workdir: Path | str | None = None,
    description: str | None = None,
) -> str:
    """unit ファイルの中身を返す。

    パスは全て絶対に解決してから埋める。systemd は相対パスを解釈しない。
    """
    cfg = Path(config_path).resolve()
    wd = Path(workdir).resolve() if workdir else cfg.parent
    py = python or sys.executable

    exec_start = " ".join(shlex.quote(x) for x in [py, "-m", "harvestd", "run", str(cfg)])
    return TEMPLATE.format(
        description=description or f"harvestd 収集: {name}",
        workdir=wd,
        exec_start=exec_start,
        identifier=f"harvestd-{name}",
    )


def install_hint(name: str, path: Path) -> str:
    unit = f"harvestd-{name}.service"
    return f"""\
unit を書き出しました: {path}

有効化する手順:

    systemctl --user daemon-reload
    systemctl --user enable --now {unit}

状態とログ:

    systemctl --user status {unit}
    journalctl --user -u {unit} -f

**ログアウトで止めないために linger を有効にしてください**（一度だけ）:

    sudo loginctl enable-linger $USER
"""
