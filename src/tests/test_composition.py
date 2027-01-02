"""Tests for the lifecycle composition root and background loop selection."""

import threading
from dataclasses import replace
from ipaddress import IPv4Network
from typing import IO, TYPE_CHECKING
from unittest.mock import MagicMock, patch

from enshctl.config import SaveDirectories
from enshctl.download.types import ManifestRecord
from enshctl.lifecycle import backgrounds as backgrounds_mod, composition
from enshctl.lifecycle.backgrounds import BackgroundContext, SystemLifecycleBackgrounds
from enshctl.lifecycle.control import AutoPauseStatus, ControlFiles
from enshctl.lifecycle.pause_gate import PauseGate
from enshctl.lifecycle.relaunch import RelaunchCoordinator, RelaunchDependencies
from enshctl.lifecycle.runtime import ServerLifecycle
from enshctl.presence import PresenceGate, PresenceTracker
from enshctl.settings import AppSettings, WakeDenyList

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from enshctl.lifecycle.types import ServerProcess


def _settings(**overrides: object) -> AppSettings:
    return replace(AppSettings(), **overrides)  # type: ignore[arg-type]


class _Process:
    pid = 4321
    stdout: IO[bytes] | None = None

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

    def send_signal(self, sig: int) -> None:
        del sig

    def kill(self) -> None:
        return None


class _ProcessControl:
    def __init__(self) -> None:
        self.resume_calls = 0

    def start(self) -> ServerProcess:
        return _Process()

    def signal_game(self, sig: int) -> bool:
        del sig
        return True

    def suspend_all(self) -> bool:
        return True

    def resume_all(self) -> bool:
        self.resume_calls += 1
        return True

    def stream(
        self,
        process: ServerProcess,
        *,
        on_line: Callable[[str], None] | None = None,
    ) -> threading.Thread:
        del process, on_line
        thread = threading.Thread(target=lambda: None)
        thread.start()
        return thread


class _LifecycleIO:
    def backup_needed(self) -> bool:
        return False

    def run_backup(self, request: object) -> None:
        del request

    def cleanup_wine(self) -> None:
        return None

    def write_pid(self, pid: int) -> None:
        del pid

    def clear_pid(self) -> None:
        return None


def _relaunch() -> RelaunchCoordinator:
    return RelaunchCoordinator(
        _settings(),
        RelaunchDependencies(
            stage=MagicMock(),
            activate_manifest=MagicMock(),
            scheduled_restore=MagicMock(),
            build_lifecycle=MagicMock(),
        ),
    )


def _context(
    tmp_path: Path,
    *,
    active_manifest: ManifestRecord | None = None,
) -> BackgroundContext:
    tracker = PresenceTracker()
    return BackgroundContext(
        process_pid=4321,
        stream_healthy=lambda: True,
        tracker=tracker,
        presence_gate=PresenceGate(tracker.snapshot, stream_healthy=lambda: True),
        pause_gate=PauseGate(),
        save_directories=SaveDirectories(tmp_path),
        active_manifest=active_manifest,
        request_relaunch=MagicMock(),
        stop_event=threading.Event(),
    )


def _backgrounds(
    tmp_path: Path,
    settings: AppSettings,
    process: _ProcessControl,
    *,
    control_files: ControlFiles | None = None,
    wake_source_factory: MagicMock | None = None,
) -> SystemLifecycleBackgrounds:
    return SystemLifecycleBackgrounds(
        settings=settings,
        process_control=process,
        control_files=control_files or ControlFiles(tmp_path / "autopause", puid=0, pgid=0),
        wake_source_factory=wake_source_factory or MagicMock(),
    )


def test_prepare_resumes_tree_and_clears_transient_state(tmp_path: Path) -> None:
    # GIVEN leftover runtime state and an enabled marker
    control_files = ControlFiles(root=tmp_path / "autopause", puid=0, pgid=0)
    control_files.set_disabled()
    control_files.set_paused()
    control_files.write_status(AutoPauseStatus(state="paused", updated_at=1.0, controller_pid=1))
    control_files.write_request("resume", "token", now=1.0)
    process = _ProcessControl()
    backgrounds = _backgrounds(tmp_path, _settings(), process, control_files=control_files)

    # WHEN the backgrounds prepare before launch
    backgrounds.prepare()

    # THEN transient state is cleared, the tree is resumed, and disabled survives
    assert process.resume_calls == 1
    assert control_files.is_disabled() is True
    assert control_files.is_paused() is False
    assert control_files.status_path.exists() is False
    assert control_files.request_path.exists() is False


def test_scheduler_starts_when_live_backups_enabled(tmp_path: Path) -> None:
    # GIVEN live backups enabled with a resolved Save directory
    settings = _settings(backup_live=True)
    context = _context(tmp_path)

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod.backup, "start_scheduler") as start_scheduler,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        _backgrounds(tmp_path, settings, _ProcessControl()).start(context)

    # THEN the scheduler receives the cron, stop event, pause gate, and Save directory
    start_scheduler.assert_called_once_with(
        settings.backup_cron,
        context.stop_event,
        pause_gate=context.pause_gate,
        saves_dir=tmp_path,
    )


def test_scheduler_skipped_when_live_backups_disabled(tmp_path: Path) -> None:
    # GIVEN live backups disabled
    settings = _settings(backup_live=False)

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod.backup, "start_scheduler") as start_scheduler,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        _backgrounds(tmp_path, settings, _ProcessControl()).start(_context(tmp_path))

    # THEN no scheduler starts
    start_scheduler.assert_not_called()


def test_rollback_suppresses_scheduler_and_starts_rollback(tmp_path: Path) -> None:
    # GIVEN rollback scheduled with live backups otherwise enabled
    settings = _settings(
        rollback_enabled=True,
        rollback_file="b.tar.zst",
        rollback_cron="*/30 * * * *",
        backup_live=True,
    )
    context = _context(tmp_path)

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod.backup, "start_scheduler") as start_scheduler,
        patch.object(backgrounds_mod, "RollbackController") as controller_type,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        _backgrounds(tmp_path, settings, _ProcessControl()).start(context)

    # THEN the scheduler is suppressed while the rollback controller starts
    start_scheduler.assert_not_called()
    controller_type.assert_called_once_with(settings=settings, request_relaunch=context.request_relaunch)
    controller_type.return_value.start.assert_called_once_with(context.stop_event)


def test_auto_pause_wires_wake_deny_list_and_context(tmp_path: Path) -> None:
    # GIVEN Auto Pause enabled with a configured wake deny list
    networks = (IPv4Network("192.0.2.0/24"),)
    settings = _settings(
        auto_pause_enabled=True,
        auto_pause_wake_deny_sources=WakeDenyList(configured=True, networks=networks),
        backup_live=False,
    )
    context = _context(tmp_path)
    wake_factory = MagicMock(return_value=MagicMock())
    controller = MagicMock()

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod.config, "generated_query_endpoint", return_value=None),
        patch.object(backgrounds_mod, "AutoPauseController", return_value=controller) as controller_type,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        backgrounds = _backgrounds(
            tmp_path,
            settings,
            _ProcessControl(),
            wake_source_factory=wake_factory,
        )
        backgrounds.start(context)

    # THEN the wake factory receives the deny list and the controller receives launch context
    wake_factory.assert_called_once_with(None, deny_sources=networks, deny_configured=True)
    kwargs = controller_type.call_args.kwargs
    assert kwargs["tracker"] is context.tracker
    assert kwargs["presence_gate"] is context.presence_gate
    assert kwargs["saves_dir"] == tmp_path
    assert kwargs["pause_gate"] is context.pause_gate
    assert kwargs["wake_source"] is wake_factory.return_value
    assert kwargs["stream_healthy"] is context.stream_healthy
    assert kwargs["request_relaunch"] is context.request_relaunch
    controller.start.assert_called_once_with(context.stop_event)
    assert backgrounds.pause_control is controller


def test_auto_pause_disabled_does_not_build_controller(tmp_path: Path) -> None:
    # GIVEN Auto Pause disabled
    settings = _settings(auto_pause_enabled=False, backup_live=False)
    wake_factory = MagicMock()

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod, "AutoPauseController") as controller_type,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        backgrounds = _backgrounds(tmp_path, settings, _ProcessControl(), wake_source_factory=wake_factory)
        backgrounds.start(_context(tmp_path))

    # THEN no wake source or controller is built
    wake_factory.assert_not_called()
    controller_type.assert_not_called()
    assert backgrounds.pause_control is None


def test_updater_starts_only_with_active_latest_manifest(tmp_path: Path) -> None:
    # GIVEN an active Manifest with Auto Update enabled for latest tracking
    active = ManifestRecord("111", "05/29/2026 12:00:00")
    settings = _settings(version="latest", auto_update_enabled=True, backup_live=False)
    context = _context(tmp_path, active_manifest=active)

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod, "AutoUpdateController") as controller_type,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        _backgrounds(tmp_path, settings, _ProcessControl()).start(context)

    # THEN the updater receives the active Manifest and lifecycle seams
    kwargs = controller_type.call_args.kwargs
    assert kwargs["settings"] == settings
    assert kwargs["active_manifest"] == active
    assert kwargs["presence_gate"] is context.presence_gate
    assert kwargs["pause_gate"] is context.pause_gate
    assert kwargs["request_relaunch"] is context.request_relaunch
    controller_type.return_value.start.assert_called_once_with(context.stop_event)


def test_updater_skipped_without_active_manifest_or_latest_tracking(tmp_path: Path) -> None:
    # GIVEN an active Manifest with a pinned Version spec
    settings = _settings(version="111", auto_update_enabled=True, backup_live=False)

    # WHEN the backgrounds start with a pinned spec, and again with no active Manifest
    with (
        patch.object(backgrounds_mod, "AutoUpdateController") as controller_type,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        _backgrounds(tmp_path, settings, _ProcessControl()).start(
            _context(tmp_path, active_manifest=ManifestRecord("111", "05/29/2026 12:00:00"))
        )
        _backgrounds(tmp_path, _settings(auto_update_enabled=True, backup_live=False), _ProcessControl()).start(
            _context(tmp_path)
        )

    # THEN no updater starts
    controller_type.assert_not_called()


def test_auto_restart_receives_rollback_gate(tmp_path: Path) -> None:
    # GIVEN rollback mode with Auto Restart enabled
    settings = _settings(
        auto_restart_enabled=True,
        auto_restart_cron="@every 24h",
        rollback_enabled=True,
        backup_live=False,
    )
    context = _context(tmp_path)

    # WHEN the backgrounds start
    with (
        patch.object(backgrounds_mod, "start_auto_restart") as start_auto_restart,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        _backgrounds(tmp_path, settings, _ProcessControl()).start(context)

    # THEN the factory is told rollback is active and receives lifecycle evidence
    start_auto_restart.assert_called_once()
    kwargs = start_auto_restart.call_args.kwargs
    assert kwargs["rollback_active"] is True
    assert kwargs["stop_event"] is context.stop_event
    assert kwargs["players_present"]() is False
    assert callable(kwargs["request_relaunch"])


def test_log_tail_starts_and_joins(tmp_path: Path) -> None:
    # GIVEN log tailing enabled
    settings = _settings(log_tail=True, backup_live=False)
    context = _context(tmp_path)
    thread = MagicMock()

    # WHEN the backgrounds start and later join
    with (
        patch.object(backgrounds_mod.gamelog, "start_tail", return_value=thread) as start_tail,
        patch.object(backgrounds_mod.resources, "start_resource_poller"),
    ):
        backgrounds = _backgrounds(tmp_path, settings, _ProcessControl())
        backgrounds.start(context)
        backgrounds.join(timeout=5)

    # THEN the tail starts on the lifecycle stop event and is joined on exit
    start_tail.assert_called_once_with(context.stop_event)
    thread.join.assert_called_once_with(timeout=5)


def test_resource_poller_receives_context(tmp_path: Path) -> None:
    # GIVEN a resource polling interval
    settings = _settings(resource_poll_interval=42, backup_live=False)
    context = _context(tmp_path)

    # WHEN the backgrounds start
    with patch.object(backgrounds_mod.resources, "start_resource_poller") as start_poller:
        _backgrounds(tmp_path, settings, _ProcessControl()).start(context)

    # THEN the poller receives the process, stop event, gate, and interval
    start_poller.assert_called_once_with(
        context.process_pid,
        context.stop_event,
        pause_gate=context.pause_gate,
        interval=42,
    )


def test_lifecycle_shares_one_pause_gate(tmp_path: Path) -> None:
    # GIVEN a lifecycle with Auto Pause and live backups enabled
    settings = _settings(
        auto_pause_enabled=True,
        backup_live=True,
        backup_cold=False,
        backup_emergency=False,
    )
    captured: dict[str, object] = {}

    class _CapturedAutoPause:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def start(self, stop_event: threading.Event) -> None:
            del stop_event

        def stop(self) -> None:
            return None

        def resume_for_shutdown(self) -> None:
            return None

    class _CapturedReporter:
        def __init__(self, tracker: object, settings: object, *, pause_gate: PauseGate) -> None:
            del tracker, settings
            captured["reporter_gate"] = pause_gate

        def start(self, stop_event: threading.Event) -> None:
            del stop_event

        def observe(self, line: str) -> None:
            del line

    def _capture_scheduler(_cron: str, _stop: threading.Event, *, pause_gate: PauseGate, saves_dir: Path) -> None:
        captured["scheduler_gate"] = pause_gate
        captured["scheduler_saves_dir"] = saves_dir

    def _capture_poller(_pid: int, _stop: threading.Event, *, pause_gate: PauseGate, interval: int) -> None:
        del interval
        captured["poller_gate"] = pause_gate

    process = _ProcessControl()
    backgrounds = _backgrounds(tmp_path, settings, process)
    lifecycle = ServerLifecycle(
        settings,
        relaunch=_relaunch(),
        process_control=process,
        lifecycle_io=_LifecycleIO(),
        backgrounds=backgrounds,
        save_directories=SaveDirectories(tmp_path),
    )

    # WHEN the lifecycle runs
    with (
        patch.object(backgrounds_mod.config, "generated_query_endpoint", return_value=None),
        patch.object(backgrounds_mod, "AutoPauseController", _CapturedAutoPause),
        patch.object(backgrounds_mod.backup, "start_scheduler", side_effect=_capture_scheduler),
        patch.object(backgrounds_mod.resources, "start_resource_poller", side_effect=_capture_poller),
        patch("enshctl.lifecycle.runtime.PlayerReporter", _CapturedReporter),
        patch("enshctl.lifecycle.runtime.signal.signal"),
    ):
        code = lifecycle.run().exit_code

    # THEN the Auto Pause controller, reporter, scheduler, and resource poller share one gate
    gate = captured["pause_gate"]
    assert code == 0
    assert isinstance(gate, PauseGate)
    assert captured["reporter_gate"] is gate
    assert captured["scheduler_gate"] is gate
    assert captured["poller_gate"] is gate
    assert captured["saves_dir"] == tmp_path
    assert captured["scheduler_saves_dir"] == tmp_path


def test_compose_lifecycle_shares_process_control_and_wires_save_directories(tmp_path: Path) -> None:
    # GIVEN production adapters and a resolved Save directory
    settings = _settings()
    save_directories = SaveDirectories(tmp_path)
    manifest = ManifestRecord("111", "05/29/2026 12:00:00")
    shutdown_event = threading.Event()
    relaunch = _relaunch()
    process_control = MagicMock()

    # WHEN the production lifecycle is composed
    with (
        patch.object(composition, "SystemProcessControl", return_value=process_control) as process_type,
        patch.object(composition, "SystemLifecycleIO") as io_type,
        patch.object(composition, "ControlFiles") as control_type,
        patch.object(composition, "SystemLifecycleBackgrounds") as backgrounds_type,
        patch.object(composition, "ServerLifecycle") as lifecycle_type,
    ):
        result = composition.compose_lifecycle(
            settings,
            active_manifest=manifest,
            shutdown_event=shutdown_event,
            save_directories=save_directories,
            relaunch=relaunch,
        )

    # THEN one process adapter and one Save directory reach every part of the lifecycle
    assert result is lifecycle_type.return_value
    process_type.assert_called_once_with(settings)
    io_type.assert_called_once_with(settings=settings, save_directories=save_directories)
    control_type.assert_called_once_with(composition.AUTOPAUSE_DIR, puid=settings.puid, pgid=settings.pgid)
    backgrounds_type.assert_called_once_with(
        settings=settings,
        process_control=process_control,
        control_files=control_type.return_value,
    )
    lifecycle_type.assert_called_once_with(
        settings,
        relaunch=relaunch,
        process_control=process_control,
        lifecycle_io=io_type.return_value,
        backgrounds=backgrounds_type.return_value,
        save_directories=save_directories,
        active_manifest=manifest,
        shutdown_event=shutdown_event,
    )
