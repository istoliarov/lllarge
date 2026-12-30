"""Application configuration, cross-platform paths, and bounded logging."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Literal

from platformdirs import user_data_dir
from pydantic import BaseModel, Field, field_validator

from lllarge import i18n


class UserSettings(BaseModel):
    """Persisted user preferences."""

    language: i18n.Language = "ru-RU"
    concurrency: Literal["auto"] | Annotated[int, Field(ge=1, le=3)] = "auto"
    speed_limit_mbps: float | None = Field(default=None, ge=0.5, le=1000.0)
    prevent_sleep: bool = True
    check_remote: bool = True
    warm_cloud_catalog: bool = True
    live_photo_mode: str = Field(default="pair", pattern="^(pair|still_only|separate)$")
    ignore_system_files: bool = True
    theme: str = Field(default="system", pattern="^(system|light|dark)$")
    ui_scale: int = Field(default=100, ge=90, le=150)
    remember_login: bool = True
    show_install_offer: bool = True
    update_repo: str = Field(default="istoliarov/lllarge")
    auto_check_updates: bool = True
    auto_install_updates: bool = False
    allowed_extensions: list[str] = Field(
        default_factory=lambda: [
            ".heic",
            ".heif",
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".webp",
            ".dng",
            ".raw",
            ".mov",
            ".mp4",
            ".m4v",
            ".aae",
        ]
    )

    @field_validator("language", mode="before")
    @classmethod
    def normalize_language(cls, value: object) -> object:
        return i18n.LANGUAGES.get(value.lower(), value) if isinstance(value, str) else value


class AppPaths:
    """Isolated local working directory — never writes inside user photo folders."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or Path(user_data_dir("lllarge", appauthor=False))).resolve()
        self.sessions_dir = self.root / "sessions"
        self.logs_dir = self.root / "logs"
        self.reports_dir = self.root / "reports"
        self.updates_dir = self.root / "updates"
        self.db_path = self.root / "state.sqlite"
        self.settings_path = self.root / "settings.json"

    def ensure(self) -> AppPaths:
        self.root.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.updates_dir.mkdir(parents=True, exist_ok=True)
        return self

    def db_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            try:
                total += p.stat().st_size
            except FileNotFoundError:
                # SQLite may finish a checkpoint while the settings page is opening.
                continue
        return total


def load_settings(paths: AppPaths) -> UserSettings:
    paths.ensure()
    try:
        raw = json.loads(paths.settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError):
        return UserSettings(language=i18n.detect_language())
    if not isinstance(raw, dict):
        return UserSettings(language=i18n.detect_language())
    first_run = str(raw.get("language", "")).lower() not in i18n.LANGUAGES
    if first_run:
        raw["language"] = i18n.detect_language()
    try:
        settings = UserSettings.model_validate(raw)
    except ValueError:
        return UserSettings(language=raw["language"])
    if first_run:
        try:
            save_settings(paths, settings)
        except OSError:
            logging.getLogger(__name__).warning("Could not persist initial language")
    return settings


def save_settings(paths: AppPaths, settings: UserSettings) -> UserSettings:
    paths.ensure()
    tmp = paths.settings_path.with_suffix(".json.tmp")
    tmp.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(paths.settings_path)
    return settings


def configure_logging(paths: AppPaths, level: int = logging.INFO) -> Path:
    """Set up size-capped rotating log files (max ~15 MB total)."""
    paths.ensure()
    log_file = paths.logs_dir / "lllarge.log"
    root_logger = logging.getLogger("lllarge")
    root_logger.setLevel(level)
    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        handler = RotatingFileHandler(
            log_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)
    return log_file
