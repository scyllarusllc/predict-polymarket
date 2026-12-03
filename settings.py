"""Local, persistent, read-only research preferences."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

DB = Path(__file__).parent / 'data' / 'settings.sqlite3'


class ResearchSettings(BaseModel):
    cheap_limit: float = Field(default=0.02, ge=0.005, le=0.10)
    early_seconds: int = Field(default=120, ge=30, le=240)
    lock_threshold: float = Field(default=0.97, ge=0.5, le=1)
    fee_per_share: float = Field(default=0, ge=0, le=0.10)
    refresh_seconds: int = Field(default=5, ge=2, le=60)
    timezone: Literal['browser', 'UTC', 'America/Los_Angeles', 'America/New_York', 'Pacific/Saipan', 'Asia/Shanghai'] = 'browser'


def connect():
    DB.parent.mkdir(exist_ok=True)
    connection = sqlite3.connect(DB, timeout=5)
    connection.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    return connection


def load() -> ResearchSettings:
    with connect() as connection:
        values = dict(connection.execute('SELECT key, value FROM settings'))
    fields = ResearchSettings.model_fields
    data = {key: value for key, value in values.items() if key in fields}
    return ResearchSettings.model_validate(data)


def save(settings: ResearchSettings) -> ResearchSettings:
    with connect() as connection:
        connection.executemany('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                               [(key, str(value)) for key, value in settings.model_dump().items()])
    return settings
