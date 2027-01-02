"""Tests for retention engine."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from enshctl.backup.catalog import BackupInfo, BackupName
from enshctl.backup.category import Category
from enshctl.backup.format import BackupFormat
from enshctl.retention import (
    RetentionConfig,
    apply_retention,
)
from enshctl.settings import AppSettings


def _make_backup(name: str, day: int, hour: int = 12, minute: int = 0) -> BackupInfo:
    return BackupInfo(
        path=Path(f"/backups/live/{name}"),
        name=BackupName(
            timestamp=datetime(2026, 5, day, hour, minute, 0, tzinfo=UTC),
            category=Category.LIVE,
            fmt=BackupFormat.ZSTD,
        ),
        size=1000,
    )


def _make_backup_at(name: str, timestamp: datetime) -> BackupInfo:
    return BackupInfo(
        path=Path(f"/backups/live/{name}"),
        name=BackupName(
            timestamp=timestamp,
            category=Category.LIVE,
            fmt=BackupFormat.ZSTD,
        ),
        size=1000,
    )


def _newest_first(backups: list[BackupInfo]) -> list[BackupInfo]:
    return sorted(backups, key=lambda b: b.name.timestamp, reverse=True)


def _deleted_names(backups: list[BackupInfo], config: RetentionConfig) -> set[str]:
    return {path.name for path in apply_retention(_newest_first(backups), config)}


def test_keep_last_floor() -> None:
    # GIVEN ten daily Backups and a keep-last of three
    backups = [_make_backup(f"b{i}.tar.zst", 20 + i, 12) for i in range(10)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=3))

    # THEN only the three newest survive
    assert deleted == {f"b{i}.tar.zst" for i in range(7)}


def test_keep_last_zero_disabled() -> None:
    # GIVEN five Backups and no retention rule configured
    backups = [_make_backup(f"b{i}.tar.zst", 20 + i) for i in range(5)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, daily=0))

    # THEN nothing is deleted
    assert deleted == set()


def test_daily_retention() -> None:
    # GIVEN fourteen Backups on fourteen distinct days and a daily keep of seven
    backups = [_make_backup(f"b{i}.tar.zst", 1 + i) for i in range(14)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, daily=7))

    # THEN the seven newest days survive
    assert deleted == {f"b{i}.tar.zst" for i in range(7)}


def test_weekly_retention() -> None:
    # GIVEN eight Backups on eight distinct Mondays and a weekly keep of four
    backups = [
        _make_backup_at(f"b{week}.tar.zst", datetime(2026, 1, 5, 12, 0, tzinfo=UTC) + timedelta(weeks=week))
        for week in range(8)
    ]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, weekly=4))

    # THEN the four newest weeks survive
    assert deleted == {f"b{week}.tar.zst" for week in range(4)}


def test_monthly_retention() -> None:
    # GIVEN twelve monthly Backups and a monthly keep of three
    backups = [
        BackupInfo(
            path=Path(f"/backups/live/b{i}.tar.zst"),
            name=BackupName(
                timestamp=datetime(2026, i, 1, 12, 0, 0, tzinfo=UTC),
                category=Category.LIVE,
                fmt=BackupFormat.ZSTD,
            ),
            size=1000,
        )
        for i in range(1, 13)
    ]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, monthly=3))

    # THEN only the last three months survive
    assert deleted == {f"b{i}.tar.zst" for i in range(1, 10)}


def test_yearly_retention() -> None:
    # GIVEN eight yearly Backups and a yearly keep of five
    backups = [
        BackupInfo(
            path=Path(f"/backups/live/b{i}.tar.zst"),
            name=BackupName(
                timestamp=datetime(2020 + i, 6, 1, 12, 0, 0, tzinfo=UTC),
                category=Category.LIVE,
                fmt=BackupFormat.ZSTD,
            ),
            size=1000,
        )
        for i in range(8)
    ]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, yearly=5))

    # THEN only the five newest years survive
    assert deleted == {f"b{i}.tar.zst" for i in range(3)}


def test_cascade_keeps_union_of_rules() -> None:
    # GIVEN twenty daily Backups and overlapping keep-last, daily, and weekly rules
    backups = [_make_backup(f"b{i}.tar.zst", 1 + i) for i in range(20)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=2, daily=3, weekly=2))

    # THEN the survivors are days 16, 18, 19, and 20: the weekly rule alone
    # rescues day 16, the newest Backup of the prior Sunday-start week
    assert deleted == {f"b{i}.tar.zst" for i in range(20)} - {
        "b15.tar.zst",
        "b17.tar.zst",
        "b18.tar.zst",
        "b19.tar.zst",
    }


def test_keep_last_negative_one() -> None:
    # GIVEN five Backups and a keep-last sentinel of -1
    backups = [_make_backup(f"b{i}.tar.zst", 1 + i) for i in range(5)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=-1))

    # THEN everything is kept
    assert deleted == set()


def test_daily_negative_one() -> None:
    # GIVEN fourteen Backups on distinct days and a daily sentinel of -1
    backups = [_make_backup(f"b{i}.tar.zst", 1 + i) for i in range(14)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, daily=-1))

    # THEN every day is kept
    assert deleted == set()


def test_hourly_retention() -> None:
    # GIVEN twelve Backups across twelve hours and an hourly keep of three
    backups = [_make_backup(f"b{i}.tar.zst", 1, 8 + i) for i in range(12)]

    # WHEN retention applies
    deleted = _deleted_names(backups, RetentionConfig(last=0, hourly=3))

    # THEN only the three newest hours survive
    assert deleted == {f"b{i}.tar.zst" for i in range(9)}


def test_retention_config_from_settings_defaults() -> None:
    # GIVEN default settings
    # WHEN building a retention config
    # THEN the shipped default keeps the newest 24 Backups with all other buckets 0
    config = RetentionConfig.from_settings(AppSettings())
    assert config == RetentionConfig(last=24)


def test_retention_config_from_settings_custom() -> None:
    # GIVEN custom keep values
    settings = replace(AppSettings(), backup_keep_last=5, backup_keep_daily=7)

    # WHEN building a retention config
    config = RetentionConfig.from_settings(settings)

    # THEN the values carry over and every other rule stays disabled
    assert config == RetentionConfig(last=5, daily=7)
