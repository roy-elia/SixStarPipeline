"""Engine configuration loaded from ``config/sources.yaml``.

Every knob has a default here so a missing section is not an error. The YAML
file only needs the seed channel list.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

from metadata_engine import limits

DEFAULT_CONFIG_PATH = Path("config/sources.yaml")

# Players the analyst counts when it measures "title names a player". Lower
# case, matched on word boundaries. Extend it from the YAML file.
DEFAULT_PLAYERS = (
    "alcaraz",
    "sinner",
    "djokovic",
    "nadal",
    "federer",
    "medvedev",
    "zverev",
    "rune",
    "fritz",
    "draper",
    "ruud",
    "tsitsipas",
    "shelton",
    "fonseca",
    "mensik",
    "de minaur",
    "rublev",
    "musetti",
    "tommy paul",
    "tiafoe",
    "kyrgios",
    "monfils",
    "dimitrov",
    "murray",
    "wawrinka",
    "sabalenka",
    "swiatek",
    "gauff",
    "rybakina",
    "pegula",
    "osaka",
    "andreeva",
    "zheng",
    "paolini",
    "madison keys",
    "williams",
)


@dataclass
class CollectorConfig:
    shorts_max_seconds: int = limits.SHORTS_MAX_SECONDS
    uploads_per_channel: int = 50
    refresh_window_days: int = 30
    daily_quota_budget: int = 8_000


@dataclass
class DiscoveryConfig:
    enabled: bool = False
    queries: list[str] = field(default_factory=list)
    max_queries_per_week: int = 3
    max_results_per_query: int = 25
    published_within_days: int = 30


@dataclass
class AnalystConfig:
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    # Leaves room for the one retry inside the pipeline's $1.50 per-run cap:
    # Opus 5.5 at $20/M output reserves about $0.55 per attempt.
    max_tokens: int = 24_000
    min_age_days: int = 7
    min_videos_per_channel: int = 3
    shorts_only: bool = True
    sample_top: int = 15
    sample_bottom: int = 15
    timeout_seconds: float = 600.0


@dataclass
class WriterConfig:
    model: str = "claude-sonnet-5-5"
    effort: str = "medium"
    max_tokens: int = 8_000
    max_hashtags: int = 5
    # One request. A metadata draft is a few hundred output tokens; past this
    # the request is stuck, not thinking.
    timeout_seconds: float = 30.0
    # Both attempts together, before the pipeline gives up and runs its own
    # optimizer path, which has its own deadline after this one.
    total_seconds: float = 60.0

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ConfigError("writer.timeout_seconds must be positive")
        if self.total_seconds < self.timeout_seconds:
            raise ConfigError("writer.total_seconds must be at least writer.timeout_seconds")


@dataclass
class StorageConfig:
    database: Path = Path("runs/metadata_engine/metadata.sqlite3")
    playbook_dir: Path = Path("runs/metadata_engine/playbooks")


@dataclass
class EngineConfig:
    channels: list[str] = field(default_factory=list)
    # Your own channel (id or handle). Collected for the report, never analysed
    # as a competitor.
    own_channel: str = ""
    players: list[str] = field(default_factory=lambda: list(DEFAULT_PLAYERS))
    collector: CollectorConfig = field(default_factory=CollectorConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    analyst: AnalystConfig = field(default_factory=AnalystConfig)
    writer: WriterConfig = field(default_factory=WriterConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)

    @property
    def playbook_path(self) -> Path:
        """The playbook the writer uses. Only ``approve-playbook`` writes it."""

        return self.storage.playbook_dir / "playbook.md"

    @property
    def staged_playbook_path(self) -> Path:
        """Where ``analyze`` leaves a new playbook for the owner to read."""

        return self.storage.playbook_dir / "playbook.staged.md"


class ConfigError(ValueError):
    """The YAML file names a section or key the engine does not know."""


def _build(cls: type, raw: Any, where: str) -> Any:
    if raw is None:
        return cls()
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    known = {item.name: item for item in fields(cls)}
    unknown = sorted(set(raw) - set(known))
    # A mistyped key silently falling back to a default is exactly the failure
    # AGENTS.md section 4 describes for Settings, so reject it here.
    if unknown:
        raise ConfigError(f"unknown key(s) in {where}: {', '.join(unknown)}")
    values: dict[str, Any] = {}
    for name, value in raw.items():
        default = getattr(cls(), name)
        if is_dataclass(default):
            values[name] = _build(type(default), value, f"{where}.{name}")
        elif isinstance(default, Path):
            values[name] = Path(value)
        elif isinstance(default, list):
            if value is None:
                value = []
            if not isinstance(value, list):
                raise ConfigError(f"{where}.{name} must be a list")
            values[name] = [str(item).strip() for item in value if str(item).strip()]
        else:
            values[name] = type(default)(value)
    return cls(**values)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> EngineConfig:
    """Read the engine config; a missing file yields all defaults."""

    if not path.exists():
        return EngineConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    config = _build(EngineConfig, raw, path.name)
    config.players = [name.casefold() for name in config.players]
    config.own_channel = config.own_channel.strip()
    if config.own_channel and config.own_channel in config.channels:
        raise ConfigError("own_channel must not also be listed under channels")
    return config
