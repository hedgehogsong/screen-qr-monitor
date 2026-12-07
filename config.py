"""Configuration management and working directory setup."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

APP_NAME = "屏幕二维码实时监控"
CONFIG_FILENAME = "config.json"


def get_app_dir() -> Path:
    """Return the directory containing this application."""
    return Path(__file__).resolve().parent


def ensure_working_dir() -> Path:
    """Switch CWD to the application directory so relative ASCII paths always work.

    This guarantees OpenCV's C++ Caffe loader can read ``models/*.prototxt`` and
    ``models/*.caffemodel`` reliably even when the project resides under a path
    containing non-ASCII (e.g. Chinese) characters on drives without 8.3 short names.
    """
    app_dir = get_app_dir()
    os.chdir(app_dir)
    return app_dir


@dataclass
class AppConfig:
    """Persistent user settings."""

    scan_interval: float = 0.5
    alarm_mode: str = "continuous"  # "continuous" | "once"
    alarm_repeat_interval: float = 2.0
    disappear_seconds: float = 5.0
    auto_copy: bool = True
    monitor_mode: str = "primary"  # "primary" | "all"
    high_accuracy_mode: bool = True
    max_history: int = 200

    def clamp(self) -> "AppConfig":
        """Clamp numeric fields and validate enum options."""
        self.scan_interval = max(0.2, min(10.0, float(self.scan_interval)))
        self.alarm_repeat_interval = max(0.8, min(15.0, float(self.alarm_repeat_interval)))
        self.disappear_seconds = max(1.0, min(120.0, float(self.disappear_seconds)))
        if self.alarm_mode not in ("continuous", "once"):
            self.alarm_mode = "continuous"
        if self.monitor_mode not in ("primary", "all"):
            self.monitor_mode = "primary"
        self.auto_copy = bool(self.auto_copy)
        self.high_accuracy_mode = bool(self.high_accuracy_mode)
        self.max_history = max(20, min(1000, int(self.max_history)))
        return self


def load_config(path: str | Path = CONFIG_FILENAME) -> AppConfig:
    """Load config from JSON file, falling back to defaults on any error."""
    cfg_path = Path(path)
    if not cfg_path.exists():
        return AppConfig().clamp()
    try:
        raw: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
        valid_fields = set(AppConfig.__dataclass_fields__.keys())
        filtered = {k: v for k, v in raw.items() if k in valid_fields}
        return AppConfig(**filtered).clamp()
    except Exception:
        return AppConfig().clamp()


def save_config(config: AppConfig, path: str | Path = CONFIG_FILENAME) -> None:
    """Persist config to JSON file."""
    config.clamp()
    cfg_path = Path(path)
    cfg_path.write_text(
        json.dumps(asdict(config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
