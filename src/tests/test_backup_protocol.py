"""Tests for the shared Backup trigger and request contract."""

import argparse
from argparse import Namespace
from pathlib import Path
from typing import cast

import pytest
from enshctl.backup.category import Category
from enshctl.backup_protocol import BackupRequest, Trigger, add_arguments


@pytest.mark.parametrize(
    ("trigger", "wait_seconds", "expected"),
    [
        (Trigger.SCHEDULED, None, BackupRequest(category=Category.LIVE)),
        (Trigger.SHUTDOWN, 5, BackupRequest(category=Category.COLD, wait_seconds=5, detach=True)),
        (Trigger.UPDATE, 5, BackupRequest(category=Category.COLD, wait_seconds=5, detach=True)),
        (Trigger.RESTART, 5, BackupRequest(category=Category.COLD, wait_seconds=5, detach=True)),
        (Trigger.CRASH, None, BackupRequest(category=Category.EMERGENCY, detach=True)),
    ],
)
def test_for_trigger_maps_backup_request(
    trigger: Trigger,
    wait_seconds: int | None,
    expected: BackupRequest,
) -> None:
    # GIVEN a lifecycle trigger and optional lock wait
    # WHEN building its Backup request
    # THEN the trigger maps to the expected Category, detachment, and wait
    if wait_seconds is None:
        request = BackupRequest.for_trigger(trigger)
    else:
        request = BackupRequest.for_trigger(trigger, wait_seconds=wait_seconds)
    assert request == expected


@pytest.mark.parametrize(
    ("trigger", "match"),
    [
        (Trigger.MANUAL, "explicitly"),
        (Trigger.RECOVERY, "Recovery"),
    ],
)
def test_for_trigger_rejects_non_backup_triggers(trigger: Trigger, match: str) -> None:
    # GIVEN a trigger that does not produce a Backup
    # WHEN building a Backup request for that trigger
    # THEN it fails with the trigger-specific reason
    with pytest.raises(ValueError, match=match):
        BackupRequest.for_trigger(trigger)


@pytest.mark.parametrize(
    ("category", "flag"),
    [
        (Category.LIVE, []),
        (Category.COLD, ["--cold"]),
        (Category.EMERGENCY, ["--emergency"]),
    ],
)
def test_backup_request_argv_round_trip(category: Category, flag: list[str]) -> None:
    # GIVEN a typed Backup request
    request = BackupRequest(category=category, wait_seconds=7)
    # WHEN it crosses the child-process seam
    assert request.to_argv() == [*flag, "--wait", "7"]
    args = Namespace(
        cold=category is Category.COLD,
        emergency=category is Category.EMERGENCY,
        wait=7,
        format=None,
        level=None,
        saves_dir=None,
    )
    # THEN the child reconstructs the same request
    assert BackupRequest.from_argv(args) == request


def test_backup_request_argv_carries_compression_options() -> None:
    # GIVEN a request with per-invocation compression options
    request = BackupRequest(category=Category.COLD, fmt="gzip", level=5)

    # WHEN it crosses the child-process seam
    assert request.to_argv() == ["--cold", "--format", "gzip", "--level", "5"]
    args = Namespace(cold=True, emergency=False, wait=0, format="gzip", level=5, saves_dir=None)

    # THEN the child reconstructs the same request
    assert BackupRequest.from_argv(args) == request


def test_backup_request_argv_carries_resolved_save_dir() -> None:
    # GIVEN a request carrying the parent's resolved Save directory
    saves = Path("/mnt/nfs/saves")
    request = BackupRequest(category=Category.LIVE, saves_dir=saves)

    # WHEN it crosses the child-process seam
    assert request.to_argv() == ["--saves-dir", str(saves)]
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    args = parser.parse_args(["--saves-dir", str(saves)])

    # THEN the child parser reconstructs the same request
    assert BackupRequest.from_argv(args) == request


def test_saves_dir_flag_is_hidden_from_help() -> None:
    # GIVEN the backup child parser
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    # WHEN rendering help
    help_text = parser.format_help()

    # THEN the internal parent-to-child flag is not advertised
    assert "--saves-dir" not in help_text


def test_backup_request_rejects_unknown_category() -> None:
    # GIVEN an unknown Category string at the protocol boundary
    # WHEN constructing a request
    # THEN it fails before reaching argv
    with pytest.raises(ValueError, match="warm"):
        BackupRequest(category=cast("Category", "warm"))


def test_parser_rejects_both_cold_and_emergency() -> None:
    # GIVEN the backup child parser
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    # WHEN both Category flags are supplied
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--cold", "--emergency"])

    # THEN argparse rejects the ambiguous request
    assert exc_info.value.code == 2


def test_parser_lowercases_format_and_rejects_unknown() -> None:
    # GIVEN the backup child parser
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    # WHEN an uppercase format is supplied
    args = parser.parse_args(["--format", "ZSTD"])

    # THEN it is accepted in lowercase
    assert args.format == "zstd"

    # AND an unrecognized format is rejected by argparse
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--format", "lz4"])
    assert exc_info.value.code == 2
