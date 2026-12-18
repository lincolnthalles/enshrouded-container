"""Tests for relaunch selection, exit acceptance, and the relaunch loop."""

import threading
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from enshctl.backup_protocol import Trigger
from enshctl.config import SaveDirectories
from enshctl.download.types import InstallError, ManifestRecord
from enshctl.lifecycle.relaunch import (
    RelaunchCoordinator,
    RelaunchDependencies,
    RelaunchIntent,
    RelaunchKind,
)
from enshctl.lifecycle.types import LifecycleOutcome
from enshctl.paths import SAVE_DIR
from enshctl.restore_flow import RestoreOutcome
from enshctl.settings import AppSettings
from enshctl.staging import PreparedServer

if TYPE_CHECKING:
    from collections.abc import Callable


def _settings(**overrides: object) -> AppSettings:
    return replace(AppSettings(), **overrides)  # type: ignore[arg-type]


def _prepared(manifest_id: str) -> PreparedServer:
    return PreparedServer(
        active_manifest=ManifestRecord(manifest_id, "05/29/2026 12:00:00"),
        save_directories=SaveDirectories(SAVE_DIR),
    )


class _FakeLifecycle:
    def __init__(
        self,
        outcome: LifecycleOutcome,
        events: list[object],
        on_run: Callable[[], None] | None = None,
    ) -> None:
        self._outcome = outcome
        self._events = events
        self._on_run = on_run

    def run(self) -> LifecycleOutcome:
        self._events.append("run")
        if self._on_run is not None:
            self._on_run()
        return self._outcome


class _FakeDependencies:
    def __init__(
        self,
        *,
        staged: list[PreparedServer] | None = None,
        outcomes: list[LifecycleOutcome] | None = None,
        on_run: list[Callable[[], None] | None] | None = None,
        stage_error: Exception | None = None,
        restore: Callable[[], RestoreOutcome] | None = None,
    ) -> None:
        self.events: list[object] = []
        self._staged = list(staged or [])
        self._outcomes = list(outcomes or [])
        self._on_run = list(on_run or [])
        self._stage_error = stage_error
        self._restore = restore
        self.relaunch: RelaunchCoordinator | None = None

    def stage(
        self,
        settings: AppSettings,
        *,
        target: ManifestRecord | None = None,
    ) -> PreparedServer:
        del settings
        self.events.append(("stage", target.manifest_id if target is not None else None))
        if self._stage_error is not None:
            raise self._stage_error
        return self._staged.pop(0)

    def activate_manifest(
        self,
        settings: AppSettings,
        active_id: str,
        *,
        stop_event: threading.Event,
    ) -> threading.Thread | None:
        del settings, stop_event
        self.events.append(("activate", active_id))
        return None

    def scheduled_restore(
        self,
        settings: AppSettings,
        save_directories: SaveDirectories,
    ) -> RestoreOutcome:
        del settings, save_directories
        self.events.append("restore")
        if self._restore is not None:
            return self._restore()
        return RestoreOutcome.SUCCESS

    def build_lifecycle(
        self,
        settings: AppSettings,
        *,
        active_manifest: ManifestRecord,
        shutdown_event: threading.Event,
        save_directories: SaveDirectories,
        relaunch: RelaunchCoordinator,
    ) -> _FakeLifecycle:
        del settings, shutdown_event, save_directories
        self.relaunch = relaunch
        self.events.append(("build", active_manifest.manifest_id))
        on_run = self._on_run.pop(0) if self._on_run else None
        return _FakeLifecycle(self._outcomes.pop(0), self.events, on_run=on_run)


def _coordinator(dependencies: _FakeDependencies, settings: AppSettings | None = None) -> RelaunchCoordinator:
    return RelaunchCoordinator(
        settings or _settings(),
        RelaunchDependencies(
            stage=dependencies.stage,
            activate_manifest=dependencies.activate_manifest,
            scheduled_restore=dependencies.scheduled_restore,
            build_lifecycle=dependencies.build_lifecycle,
        ),
    )


def test_take_prefers_update_and_keeps_latest_manifest() -> None:
    # GIVEN several queued requests including two update requests
    dependencies = _FakeDependencies()
    relaunch = _coordinator(dependencies)
    first = ManifestRecord("222", "05/29/2026 13:00:00")
    latest = ManifestRecord("333", "05/29/2026 14:00:00")

    # WHEN the queue is drained
    relaunch.request(RelaunchIntent(RelaunchKind.RESTART))
    relaunch.request(RelaunchIntent(RelaunchKind.UPDATE, manifest=first))
    relaunch.request(RelaunchIntent(RelaunchKind.ROLLBACK))
    relaunch.request(RelaunchIntent(RelaunchKind.UPDATE, manifest=latest))
    selected = relaunch.take(process_alive=True)

    # THEN the update outranks the others and carries the latest Manifest
    assert selected == RelaunchIntent(RelaunchKind.UPDATE, manifest=latest)
    assert relaunch.take(process_alive=True) is None


def test_take_prefers_rollback_over_recovery_and_restart() -> None:
    # GIVEN a rollback, a recovery, and a scheduled restart queued together
    relaunch = _coordinator(_FakeDependencies())

    # WHEN the queue is drained
    relaunch.request(RelaunchIntent(RelaunchKind.RESTART))
    relaunch.request(RelaunchIntent(RelaunchKind.RECOVERY))
    relaunch.request(RelaunchIntent(RelaunchKind.ROLLBACK))
    selected = relaunch.take(process_alive=True)

    # THEN rollback wins
    assert selected == RelaunchIntent(RelaunchKind.ROLLBACK)


def test_take_accepts_after_exit_only_for_update_and_rollback() -> None:
    # GIVEN recovery and scheduled requests queued after the process exited
    relaunch = _coordinator(_FakeDependencies())
    relaunch.request(RelaunchIntent(RelaunchKind.RECOVERY))
    relaunch.request(RelaunchIntent(RelaunchKind.RESTART))

    # WHEN the queue is drained with the process no longer alive
    post_exit_rejected = relaunch.take(process_alive=False)

    # THEN both are discarded
    assert post_exit_rejected is None

    # AND an update request is still accepted after exit
    target = ManifestRecord("222", "05/29/2026 13:00:00")
    relaunch.request(RelaunchIntent(RelaunchKind.UPDATE, manifest=target))
    assert relaunch.take(process_alive=False) == RelaunchIntent(RelaunchKind.UPDATE, manifest=target)

    # AND a rollback request is still accepted after exit
    relaunch.request(RelaunchIntent(RelaunchKind.ROLLBACK))
    assert relaunch.take(process_alive=False) == RelaunchIntent(RelaunchKind.ROLLBACK)


def test_intent_accepts_only_matching_trigger_and_zero_exit() -> None:
    # GIVEN a scheduled restart intent
    intent = RelaunchIntent(RelaunchKind.RESTART)

    # WHEN checked against exit results
    # THEN only a matching trigger with a clean exit is accepted
    assert intent.accepts_exit(exit_code=0, trigger=Trigger.RESTART) is True
    assert intent.accepts_exit(exit_code=1, trigger=Trigger.RESTART) is False
    assert intent.accepts_exit(exit_code=0, trigger=Trigger.SHUTDOWN) is False
    assert intent.accepts_exit(exit_code=0, trigger=None) is False


def test_intent_rejects_manifest_mismatch() -> None:
    # GIVEN an update intent without a Manifest and a restart intent with one
    target = ManifestRecord("222", "05/29/2026 13:00:00")

    # WHEN constructing mismatched intents
    # THEN both are rejected
    with pytest.raises(ValueError, match="pending Manifest"):
        RelaunchIntent(RelaunchKind.UPDATE)
    with pytest.raises(ValueError, match="Only an update"):
        RelaunchIntent(RelaunchKind.RESTART, manifest=target)


def test_run_update_stages_target_activates_and_reenters() -> None:
    # GIVEN an update relaunch followed by a clean final exit
    target = ManifestRecord("222", "05/29/2026 13:00:00")
    dependencies = _FakeDependencies(
        staged=[_prepared("222")],
        outcomes=[
            LifecycleOutcome(0, RelaunchIntent(RelaunchKind.UPDATE, manifest=target)),
            LifecycleOutcome(0),
        ],
    )
    relaunch = _coordinator(dependencies)

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=threading.Event())

    # THEN it stages the target, activates it, and re-enters with the new Manifest
    assert code == 0
    assert dependencies.relaunch is relaunch
    assert dependencies.events == [
        ("build", "111"),
        "run",
        ("stage", "222"),
        ("activate", "222"),
        ("build", "222"),
        "run",
    ]


def test_run_rollback_restores_then_stages_latest_and_activates() -> None:
    # GIVEN rollback active and a rollback relaunch followed by a clean exit
    dependencies = _FakeDependencies(
        staged=[_prepared("111")],
        outcomes=[
            LifecycleOutcome(0, RelaunchIntent(RelaunchKind.ROLLBACK)),
            LifecycleOutcome(0),
        ],
    )
    relaunch = _coordinator(dependencies, _settings(rollback_enabled=True))

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=threading.Event())

    # THEN restore runs before staging the latest Manifest and activating it
    assert code == 0
    assert dependencies.events == [
        ("build", "111"),
        "run",
        "restore",
        ("stage", None),
        ("activate", "111"),
        ("build", "111"),
        "run",
    ]


def test_run_recovery_and_restart_reuse_prepared_tree() -> None:
    # GIVEN a recovery relaunch and a scheduled relaunch with no staging available
    dependencies = _FakeDependencies(
        outcomes=[
            LifecycleOutcome(0, RelaunchIntent(RelaunchKind.RECOVERY)),
            LifecycleOutcome(0, RelaunchIntent(RelaunchKind.RESTART)),
            LifecycleOutcome(0),
        ],
    )
    relaunch = _coordinator(dependencies)

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=threading.Event())

    # THEN both relaunch from the same prepared tree without staging or activation
    assert code == 0
    assert dependencies.events == [
        ("build", "111"),
        "run",
        ("build", "111"),
        "run",
        ("build", "111"),
        "run",
    ]


def test_run_aborts_relaunch_when_shutdown_set_during_restore() -> None:
    # GIVEN rollback active and a shutdown arriving while the restore runs
    shutdown = threading.Event()
    dependencies = _FakeDependencies(
        outcomes=[LifecycleOutcome(0, RelaunchIntent(RelaunchKind.ROLLBACK))],
        restore=lambda: _set_shutdown(shutdown),
    )
    relaunch = _coordinator(dependencies, _settings(rollback_enabled=True))

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=shutdown)

    # THEN it exits cleanly without staging, activating, or re-entering
    assert code == 0
    assert dependencies.events == [("build", "111"), "run", "restore"]


def _set_shutdown(shutdown: threading.Event) -> RestoreOutcome:
    shutdown.set()
    return RestoreOutcome.SUCCESS


def test_run_returns_one_when_relaunch_staging_fails() -> None:
    # GIVEN an update relaunch whose staging fails
    target = ManifestRecord("222", "05/29/2026 13:00:00")
    dependencies = _FakeDependencies(
        outcomes=[LifecycleOutcome(0, RelaunchIntent(RelaunchKind.UPDATE, manifest=target))],
        stage_error=InstallError("update install failed"),
    )
    relaunch = _coordinator(dependencies)

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=threading.Event())

    # THEN it returns the failure exit code without activating or re-entering
    assert code == 1
    assert dependencies.events == [("build", "111"), "run", ("stage", "222")]


def test_run_returns_nonzero_exit_without_relaunching() -> None:
    # GIVEN an outcome with a nonzero exit code and a relaunch intent
    dependencies = _FakeDependencies(
        outcomes=[LifecycleOutcome(1, RelaunchIntent(RelaunchKind.RECOVERY))],
    )
    relaunch = _coordinator(dependencies)

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=threading.Event())

    # THEN the exit code is returned and no second lifecycle is built
    assert code == 1
    assert dependencies.events == [("build", "111"), "run"]


def test_run_discards_requests_arriving_during_exit_before_next_lifecycle() -> None:
    # GIVEN a request queued while the first lifecycle exits
    dependencies: _FakeDependencies

    def _request_during_exit() -> None:
        assert dependencies.relaunch is not None
        dependencies.relaunch.request(RelaunchIntent(RelaunchKind.RESTART))

    dependencies = _FakeDependencies(
        outcomes=[
            LifecycleOutcome(0, RelaunchIntent(RelaunchKind.RECOVERY)),
            LifecycleOutcome(0),
        ],
        on_run=[_request_during_exit, None],
    )
    relaunch = _coordinator(dependencies)

    # WHEN the loop runs
    code = relaunch.run(_prepared("111"), shutdown_event=threading.Event())

    # THEN the stale request does not survive for a later lifecycle
    assert code == 0
    assert relaunch.take(process_alive=True) is None
