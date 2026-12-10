"""Local, persistent, read-only research preferences."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

import app_store

DB = Path(__file__).parent / 'data' / 'settings.sqlite3'
TRADE_THRESHOLDS = {
    'roi': ('trade_roi_schedule', 'basis_points', 10_000),
    'z': ('trade_z_schedule', 'hundredths', 100),
    'safe_ask': ('trade_safe_ask_schedule', 'mills', 1000),
    'fade_roi': ('trade_fade_roi_schedule', 'basis_points', 10_000),
    'fade_z': ('trade_fade_z_schedule', 'hundredths', 100),
    'fade_gap_min': ('trade_fade_gap_min_schedule', 'cents', 100),
    'fade_gap_max': ('trade_fade_gap_max_schedule', 'cents', 100),
}
TradeThreshold = Literal['roi', 'z', 'safe_ask', 'fade_roi', 'fade_z', 'fade_gap_min', 'fade_gap_max']


class ResearchSettings(BaseModel):
    cheap_limit: float = Field(default=0.02, ge=0.005, le=0.10)
    early_seconds: int = Field(default=120, ge=30, le=240)
    lock_threshold: float = Field(default=0.97, ge=0.5, le=1)
    fee_per_share: float = Field(default=0, ge=0, le=0.10)
    refresh_seconds: float = Field(default=5, ge=0.2, le=60)
    fireworks_seconds: float = Field(default=4.2, ge=1, le=10, multiple_of=.1, allow_inf_nan=False)
    timezone: Literal['browser', 'UTC', 'America/Los_Angeles', 'America/New_York', 'Pacific/Saipan', 'Asia/Shanghai'] = 'browser'


class FadeEntryFilters(BaseModel):
    model_config = ConfigDict(frozen=True)

    window: int = Field(default=120, ge=1, le=300)
    min_ask_cents: float = Field(default=85, ge=.1, le=99.9, multiple_of=.1)
    max_ask_cents: float = Field(default=99, ge=.1, le=99.9, multiple_of=.1)
    ratio: float = Field(default=2, ge=0, allow_inf_nan=False)
    trained: int = Field(default=30, ge=1)
    min_fade_depth: float = Field(default=0, ge=0, allow_inf_nan=False)
    late_gap_rate: float = Field(default=1, gt=0, allow_inf_nan=False)
    lead_roi_filter: bool = True
    history_sample_filter: bool = True

    @model_validator(mode='after')
    def ordered_prices(self):
        if self.min_ask_cents > self.max_ask_cents:
            raise ValueError('最高领先侧卖一必须大于或等于最低卖一。')
        return self


def connect():
    if app_store.configured_url():
        return app_store.connect('settings')
    DB.parent.mkdir(exist_ok=True)
    connection = sqlite3.connect(DB, timeout=5)
    connection.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    connection.execute('CREATE TABLE IF NOT EXISTS fade_entry_filter_schedule (opened INTEGER PRIMARY KEY, filters TEXT NOT NULL)')
    for table, field, _ in TRADE_THRESHOLDS.values():
        connection.execute(f"""
            CREATE TABLE IF NOT EXISTS {table} (
                opened INTEGER PRIMARY KEY, {field} INTEGER NOT NULL
            )
        """)
    return connection


def load() -> ResearchSettings:
    with closing(connect()) as connection, connection:
        values = dict(connection.execute('SELECT key, value FROM settings'))
    fields = ResearchSettings.model_fields
    data = {key: value for key, value in values.items() if key in fields}
    return ResearchSettings.model_validate(data)


def save(settings: ResearchSettings) -> ResearchSettings:
    values = settings.model_dump()
    legacy_input = 'fireworks_seconds' not in settings.model_fields_set
    if legacy_input:
        del values['fireworks_seconds']
    with closing(connect()) as connection, connection:
        connection.executemany('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                               [(key, str(value)) for key, value in values.items()])
        if legacy_input:
            row = connection.execute('SELECT value FROM settings WHERE key=?', ('fireworks_seconds',)).fetchone()
            if row:
                settings = settings.model_copy(update={'fireworks_seconds': float(row[0])})
    return settings


def cheap_side_retest_start() -> int | None:
    with closing(connect()) as connection, connection:
        row = connection.execute("SELECT value FROM settings WHERE key='cheap_side_retest_start'").fetchone()
    return int(row[0]) if row else None


def start_cheap_side_retest(opened: int) -> None:
    if opened <= 0 or opened % 300:
        raise ValueError('Retest must start on a BTC five-minute round boundary.')
    with closing(connect()) as connection, connection:
        connection.execute("INSERT OR REPLACE INTO settings VALUES ('cheap_side_retest_start', ?)", (str(opened),))


TAKE_PROFIT_TARGETS = {
    'lead-fade': ('fade_take_profit_mills', 300),
    'safe-lead-realtime': ('safe_lead_take_profit_mills', 990),
}


def take_profit_target(strategy: str) -> int:
    key, default = TAKE_PROFIT_TARGETS[strategy]
    with closing(connect()) as con:
        row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return int(row[0]) if row else default


def save_take_profit_target(mills: int, strategy: str) -> None:
    with closing(connect()) as con, con:
        con.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (TAKE_PROFIT_TARGETS[strategy][0], str(mills)))


def trade_schedule(con, kind: TradeThreshold):
    table, field, scale = TRADE_THRESHOLDS[kind]
    return tuple((opened, value / scale) for opened, value in con.execute(
        f'SELECT opened, {field} FROM {table} ORDER BY opened'
    ))


def read_trade_schedule(kind: TradeThreshold):
    with closing(connect()) as con:
        return trade_schedule(con, kind)


def initialize_safe_ask_schedule():
    with closing(connect()) as con, con:
        con.execute('CREATE TABLE IF NOT EXISTS trade_safe_ask_schedule (opened BIGINT PRIMARY KEY, mills INTEGER NOT NULL)')


def seed_fade_thresholds(opened, z, roi):
    with closing(connect()) as con, con:
        con.execute('BEGIN IMMEDIATE')
        for kind, fallback in (('z', round(z * 100)), ('roi', round(roi * 10_000))):
            source, field, _ = TRADE_THRESHOLDS[kind]
            target, _, _ = TRADE_THRESHOLDS[f'fade_{kind}']
            con.execute(f"""
                INSERT INTO {target} (opened, {field})
                SELECT ?, COALESCE((SELECT {field} FROM {source} WHERE opened<=?
                                    ORDER BY opened DESC LIMIT 1), ?)
                WHERE NOT EXISTS (SELECT 1 FROM {target})
            """, (opened, opened, fallback))
        row = con.execute('''
            SELECT filters FROM fade_entry_filter_schedule WHERE opened<=?
            ORDER BY opened DESC LIMIT 1
        ''', (opened,)).fetchone()
        active = FadeEntryFilters.model_validate_json(row[0]) if row else FadeEntryFilters()
        if 'late_gap_rate' not in active.model_fields_set:
            con.execute('INSERT OR REPLACE INTO fade_entry_filter_schedule VALUES (?, ?)',
                        (opened, active.model_dump_json()))
        for start, raw in con.execute('SELECT opened, filters FROM fade_entry_filter_schedule WHERE opened>?', (opened,)):
            pending = FadeEntryFilters.model_validate_json(raw)
            if 'late_gap_rate' not in pending.model_fields_set:
                pending = pending.model_copy(update={'late_gap_rate': active.late_gap_rate})
                con.execute('UPDATE fade_entry_filter_schedule SET filters=? WHERE opened=?',
                            (pending.model_dump_json(), start))


def trade_strategy_schedules():
    with closing(connect()) as con, con:
        con.execute('BEGIN')
        schedules = {kind: trade_schedule(con, kind) for kind in TRADE_THRESHOLDS}
        schedules['fade_entry_filters'] = tuple((opened, FadeEntryFilters.model_validate_json(filters)) for opened, filters in
                                                con.execute('SELECT opened, filters FROM fade_entry_filter_schedule ORDER BY opened'))
    for kind in ('roi', 'z'):
        fade = schedules[f'fade_{kind}']
        schedules[f'fade_{kind}'] = (tuple(row for row in schedules[kind] if row[0] < fade[0][0]) + fade
                                     if fade else schedules[kind])
    return schedules


def schedule_fade_entry_filters(filters, period):
    with closing(connect()) as con, con:
        con.execute('BEGIN IMMEDIATE')
        opened = (int(time.time()) // period + 1) * period
        con.execute('INSERT OR REPLACE INTO fade_entry_filter_schedule VALUES (?, ?)', (opened, filters.model_dump_json()))


def schedule_trade_threshold(kind: TradeThreshold, value, period):
    return schedule_trade_thresholds({kind: value}, period)


def schedule_trade_thresholds(values: dict[TradeThreshold, int], period):
    with closing(connect()) as con, con:
        con.execute('BEGIN IMMEDIATE')
        effective_open = (int(time.time()) // period + 1) * period
        for kind, value in values.items():
            table, field, _ = TRADE_THRESHOLDS[kind]
            con.execute(f"""
                INSERT INTO {table} (opened, {field}) VALUES (?, ?)
                ON CONFLICT(opened) DO UPDATE SET {field}=excluded.{field}
            """, (effective_open, value))
    return effective_open
