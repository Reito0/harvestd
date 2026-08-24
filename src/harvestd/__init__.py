"""harvestd — 止まらないデータ収集のための常駐フレームワーク。"""

from __future__ import annotations

__version__ = "0.1.0"

from .config import Config, ConfigError, load
from .retry import GaveUp, RetryPolicy
from .robots import RobotsCache, RobotsPolicy
from .runner import Runner
from .sink import CsvSink
from .source import Field, Source
from .throttle import HostThrottle, Limit

__all__ = [
    "Config",
    "ConfigError",
    "CsvSink",
    "Field",
    "GaveUp",
    "HostThrottle",
    "Limit",
    "RetryPolicy",
    "RobotsCache",
    "RobotsPolicy",
    "Runner",
    "Source",
    "load",
    "__version__",
]
