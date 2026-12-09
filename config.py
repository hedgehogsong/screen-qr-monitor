"""Configuration management and working directory setup."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "屏幕二维码实时监控"
CONFIG_FILENAME = "config.json"

MATCH_TYPE_CONTAINS = "contains"
MATCH_TYPE_EXACT = "exact"
VALID_MATCH_TYPES = (MATCH_TYPE_CONTAINS, MATCH_TYPE_EXACT)

# Immutable thread-safe snapshot of (pattern, match_type) pairs
MutedRuleSnapshot = tuple[tuple[str, str], ...]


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


def normalize_muted_rules(raw_rules: Any) -> list[dict[str, str]]:
    """Sanitize muted QR rules: drop invalid/empty items, validate match_type, dedupe patterns."""
    if not isinstance(raw_rules, (list, tuple)):
        return []

    cleaned: list[dict[str, str]] = []
    seen_patterns: set[str] = set()
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        raw_pattern = item.get("pattern")
        if not isinstance(raw_pattern, str):
            continue
        pattern = raw_pattern.strip()
        if not pattern or pattern in seen_patterns:
            continue
        raw_match = item.get("match_type")
        match_type = (
            raw_match if isinstance(raw_match, str) and raw_match in VALID_MATCH_TYPES else MATCH_TYPE_CONTAINS
        )
        seen_patterns.add(pattern)
        cleaned.append({"pattern": pattern, "match_type": match_type})
    return cleaned


def build_muted_snapshot(rules: Any) -> MutedRuleSnapshot:
    """Build an immutable tuple snapshot of normalized rules for lock-free/thread-safe reads."""
    normalized = normalize_muted_rules(rules)
    return tuple((r["pattern"], r["match_type"]) for r in normalized)


def match_muted_rule(code: str, snapshot: MutedRuleSnapshot) -> tuple[str, str] | None:
    """Return the matching ``(pattern, match_type)`` rule for ``code``, or ``None``.

    Exact rules (case-sensitive after stripping leading/trailing whitespace) are
    checked before contains rules (case-insensitive substring match) so callers
    can distinguish direct exact matches from indirect contains matches.
    """
    if not snapshot or not isinstance(code, str):
        return None
    stripped = code.strip()
    if not stripped:
        return None

    for pattern, match_type in snapshot:
        if match_type == MATCH_TYPE_EXACT and stripped == pattern:
            return (pattern, match_type)

    lowered = stripped.lower()
    for pattern, match_type in snapshot:
        if match_type == MATCH_TYPE_CONTAINS and pattern.lower() in lowered:
            return (pattern, match_type)

    return None


def classify_codes_by_mute(
    codes: list[str],
    snapshot: MutedRuleSnapshot,
) -> tuple[list[tuple[str, bool]], list[str], list[str]]:
    """Split detected codes into ``(classified, unmuted_codes, muted_codes)``."""
    classified: list[tuple[str, bool]] = []
    unmuted: list[str] = []
    muted: list[str] = []
    for code in codes:
        is_muted = match_muted_rule(code, snapshot) is not None
        classified.append((code, is_muted))
        if is_muted:
            muted.append(code)
        else:
            unmuted.append(code)
    return classified, unmuted, muted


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
    muted_rules: list[dict[str, str]] = field(default_factory=list)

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
        self.muted_rules = normalize_muted_rules(self.muted_rules)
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
