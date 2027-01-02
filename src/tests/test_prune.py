"""Tests for prune command and retention pruning."""

from typing import TYPE_CHECKING

import pytest
from enshctl.backup.category import CATEGORIES, Category
from enshctl.retention import RetentionConfig, RetentionPolicy, prune_category

if TYPE_CHECKING:
    from pathlib import Path


def _make_backup_file(tmp_path: Path, name: str) -> Path:
    p = tmp_path / name
    p.write_bytes(b"\\x00" * 100)
    return p


def test_prune_weekly_buckets_year_boundary_week_once(tmp_path: Path) -> None:
    # GIVEN Backups in the weeks around a year boundary, spanning Dec 22 to Jan 2
    cat_dir = tmp_path / "live"
    cat_dir.mkdir()
    _make_backup_file(cat_dir, "enshrouded-20251222-120000.tar.zst")
    _make_backup_file(cat_dir, "enshrouded-20251228-120000.tar.zst")
    _make_backup_file(cat_dir, "enshrouded-20260102-120000.tar.zst")
    config = RetentionConfig(weekly=2)

    # WHEN pruning with a weekly keep of two
    deleted = prune_category(cat_dir, config, dry_run=True)

    # THEN the Dec28-Jan03 week counts once: its older duplicate is pruned
    # while the sole backup of the prior real week is kept
    deleted_names = {p.name for p in deleted}
    assert deleted_names == {"enshrouded-20251228-120000.tar.zst"}


def test_prune_returns_oldest_when_keep_last_n(tmp_path: Path) -> None:
    # GIVEN four daily Backups and a keep-last of two
    cat_dir = tmp_path / "live"
    cat_dir.mkdir()
    _make_backup_file(cat_dir, "enshrouded-20260501-120000.tar.zst")
    _make_backup_file(cat_dir, "enshrouded-20260502-120000.tar.zst")
    _make_backup_file(cat_dir, "enshrouded-20260503-120000.tar.zst")
    _make_backup_file(cat_dir, "enshrouded-20260504-120000.tar.zst")
    config = RetentionConfig(last=2)

    # WHEN pruning in dry-run mode
    deleted = prune_category(cat_dir, config, dry_run=True)

    # THEN exactly the two oldest are reported for deletion
    assert {p.name for p in deleted} == {
        "enshrouded-20260501-120000.tar.zst",
        "enshrouded-20260502-120000.tar.zst",
    }


def test_prune_deletes_files_on_non_dry_run(tmp_path: Path) -> None:
    # GIVEN three Backups and a keep-last of one
    cat_dir = tmp_path / "live"
    cat_dir.mkdir()
    f1 = _make_backup_file(cat_dir, "enshrouded-20260501-120000.tar.zst")
    f2 = _make_backup_file(cat_dir, "enshrouded-20260502-120000.tar.zst")
    f3 = _make_backup_file(cat_dir, "enshrouded-20260503-120000.tar.zst")
    config = RetentionConfig(last=1)

    # WHEN pruning without dry-run
    deleted = prune_category(cat_dir, config, dry_run=False)

    # THEN the two oldest files are actually removed and the newest remains
    assert len(deleted) == 2
    assert not f1.exists()
    assert not f2.exists()
    assert f3.exists()


@pytest.mark.parametrize("create_dir", [True, False])
def test_prune_tolerates_empty_or_missing_dir(tmp_path: Path, create_dir: bool) -> None:
    # GIVEN a Category directory that is empty or does not exist yet
    cat_dir = tmp_path / "live"
    if create_dir:
        cat_dir.mkdir()
    config = RetentionConfig(last=5)

    # WHEN pruning it
    deleted = prune_category(cat_dir, config, dry_run=True)

    # THEN nothing is reported and no error surfaces
    assert deleted == []


def test_prune_never_deletes_non_backup_files(tmp_path: Path) -> None:
    # GIVEN a Category directory holding one Backup and one unrelated file
    cat_dir = tmp_path / "live"
    cat_dir.mkdir()
    backup = _make_backup_file(cat_dir, "enshrouded-20260501-120000.tar.zst")
    stray = cat_dir / "not-a-backup.txt"
    stray.write_bytes(b"junk")
    config = RetentionConfig(last=1)

    # WHEN pruning without dry-run
    deleted = prune_category(cat_dir, config, dry_run=False)

    # THEN neither file is deleted: the Backup is within keep-last and
    # the unrelated file is outside the Backup grammar entirely
    assert deleted == []
    assert backup.exists()
    assert stray.exists()


def test_retention_policy_enforces_every_category(tmp_path: Path) -> None:
    # GIVEN two Backups in each Category directory
    base = tmp_path / "backups"
    for category in CATEGORIES:
        cat_dir = base / category
        cat_dir.mkdir(parents=True)
        suffix = "" if category is Category.LIVE else f"-{category}"
        _make_backup_file(cat_dir, f"enshrouded-20260501-120000{suffix}.tar.zst")
        _make_backup_file(cat_dir, f"enshrouded-20260502-120000{suffix}.tar.zst")
    policy = RetentionPolicy(config=RetentionConfig(last=1), base_dir=base)
    # WHEN pruning every Category
    deleted = policy.enforce()
    # THEN each Category is keyed and its older Backup is removed
    assert set(deleted) == set(CATEGORIES)
    for category, paths in deleted.items():
        suffix = "" if category is Category.LIVE else f"-{category}"
        assert [p.name for p in paths] == [f"enshrouded-20260501-120000{suffix}.tar.zst"]


def test_retention_policy_dry_run_keeps_files(tmp_path: Path) -> None:
    # GIVEN a keep-last-one policy over two Backups
    base = tmp_path / "backups"
    live = base / "live"
    live.mkdir(parents=True)
    older = _make_backup_file(live, "enshrouded-20260501-120000.tar.zst")
    newer = _make_backup_file(live, "enshrouded-20260502-120000.tar.zst")
    policy = RetentionPolicy(config=RetentionConfig(last=1), base_dir=base)

    # WHEN enforcing in dry-run mode
    deleted = policy.enforce(dry_run=True)

    # THEN the deletion is reported without removing files
    assert [path.name for path in deleted[Category.LIVE]] == [older.name]
    assert older.exists()
    assert newer.exists()
