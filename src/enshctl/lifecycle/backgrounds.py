"""Background loop composition — decides, builds, and starts every lifecycle loop."""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from enshctl import config, manifests, resources
from enshctl.download import flow as download_flow
from enshctl.lifecycle import backup, gamelog
from enshctl.lifecycle.a2s import A2SProbe, UdpA2STransport
from enshctl.lifecycle.auto_restart import start_auto_restart
from enshctl.lifecycle.auto_update import AutoUpdateController, is_auto_update_active
from enshctl.lifecycle.autopause import AutoPauseController
from enshctl.lifecycle.rollback import RollbackController, is_rollback_active, is_rollback_scheduled
from enshctl.lifecycle.wake import build_wake_source
from enshctl.presence import PresenceIntent

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

    from enshctl.config import SaveDirectories
    from enshctl.download.types import ManifestRecord
    from enshctl.lifecycle.control import ControlFiles
    from enshctl.lifecycle.pause_gate import PauseGate
    from enshctl.lifecycle.relaunch import RelaunchIntent
    from enshctl.lifecycle.types import PauseControl, PauseProcess
    from enshctl.lifecycle.wake import WakeSource
    from enshctl.presence import PresenceGate, PresenceTracker
    from enshctl.settings import AppSettings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackgroundContext:
    """Launch-time values the background loops need from the lifecycle."""

    process_pid: int
    stream_healthy: Callable[[], bool]
    tracker: PresenceTracker
    presence_gate: PresenceGate
    pause_gate: PauseGate
    save_directories: SaveDirectories
    active_manifest: ManifestRecord | None
    request_relaunch: Callable[[RelaunchIntent], None]
    stop_event: threading.Event


class LifecycleBackgrounds(Protocol):
    """Background loops owned by one server lifecycle."""

    @property
    def pause_control(self) -> PauseControl | None: ...

    def prepare(self) -> None: ...

    def start(self, context: BackgroundContext) -> None: ...

    def join(self, timeout: float) -> None: ...


@dataclass
class SystemLifecycleBackgrounds:
    """Production background adapter — decides, builds, and starts every loop."""

    settings: AppSettings
    process_control: PauseProcess
    control_files: ControlFiles
    wake_source_factory: Callable[..., WakeSource] = build_wake_source
    _pause_control: PauseControl | None = field(default=None, init=False, repr=False)
    _log_thread: threading.Thread | None = field(default=None, init=False, repr=False)

    @property
    def pause_control(self) -> PauseControl | None:
        return self._pause_control

    def prepare(self) -> None:
        """Resume any leftover stopped Wine tree and clear transient Auto Pause state."""
        try:
            if not self.process_control.resume_all():
                logger.warning("Auto Pause startup resume could not verify a clean Wine tree")
        except Exception:
            logger.exception("Auto Pause startup resume failed")
        self.control_files.clear_runtime()

    def start(self, context: BackgroundContext) -> None:
        """Start every background loop enabled by settings, in lifecycle order."""
        self._start_auto_pause(context)
        self._start_backup_scheduler(context)
        self._start_updater(context)
        self._start_rollback(context)
        self._start_auto_restart(context)
        self._start_log_tail(context)
        self._start_resource_poller(context)

    def join(self, timeout: float) -> None:
        """Join the log tail thread, the only background thread awaited on exit."""
        if self._log_thread is not None:
            self._log_thread.join(timeout=timeout)

    def _start_auto_pause(self, context: BackgroundContext) -> None:
        if not self.settings.auto_pause_enabled:
            return
        endpoint = config.generated_query_endpoint()
        a2s = A2SProbe(UdpA2STransport(endpoint)) if endpoint is not None else None
        deny_list = self.settings.auto_pause_wake_deny_sources
        wake_source = self.wake_source_factory(
            endpoint,
            deny_sources=deny_list.networks,
            deny_configured=deny_list.configured,
        )
        controller = AutoPauseController(
            settings=self.settings,
            tracker=context.tracker,
            presence_gate=context.presence_gate,
            process_control=self.process_control,
            control_files=self.control_files,
            saves_dir=context.save_directories.saves_dir,
            query_endpoint=endpoint,
            a2s=a2s,
            wake_source=wake_source,
            pause_gate=context.pause_gate,
            stream_healthy=context.stream_healthy,
            request_relaunch=context.request_relaunch,
        )
        self._pause_control = controller
        controller.start(context.stop_event)

    def _start_backup_scheduler(self, context: BackgroundContext) -> None:
        if self.settings.backup_live and not is_rollback_active(self.settings):
            backup.start_scheduler(
                self.settings.backup_cron,
                context.stop_event,
                pause_gate=context.pause_gate,
                saves_dir=context.save_directories.saves_dir,
            )
        elif is_rollback_active(self.settings):
            logger.info("Live backups disabled while auto rollback is active")
        else:
            logger.info("Live backups disabled")

    def _start_updater(self, context: BackgroundContext) -> None:
        if context.active_manifest is None or not is_auto_update_active(self.settings):
            return
        controller = AutoUpdateController(
            settings=self.settings,
            active_manifest=context.active_manifest,
            presence_gate=context.presence_gate,
            pause_gate=context.pause_gate,
            list_latest=manifests.latest_manifest,
            download=self._download_manifest,
            request_relaunch=context.request_relaunch,
            is_paused=self.control_files.is_paused,
        )
        controller.start(context.stop_event)

    def _download_manifest(self, manifest: ManifestRecord) -> None:
        download_flow.download_version(manifest.manifest_id, self.settings, version_spec="latest")
        manifests.record_latest_manifest(manifest.manifest_id, manifest.timestamp)

    def _start_rollback(self, context: BackgroundContext) -> None:
        if not is_rollback_scheduled(self.settings):
            return
        RollbackController(settings=self.settings, request_relaunch=context.request_relaunch).start(context.stop_event)

    def _start_auto_restart(self, context: BackgroundContext) -> None:
        if not self.settings.auto_restart_enabled:
            return
        start_auto_restart(
            self.settings,
            stop_event=context.stop_event,
            players_present=lambda: not context.presence_gate.evaluate(PresenceIntent.RESTART).is_allowed,
            request_relaunch=context.request_relaunch,
            rollback_active=is_rollback_active(self.settings),
        )

    def _start_log_tail(self, context: BackgroundContext) -> None:
        if self.settings.log_tail:
            self._log_thread = gamelog.start_tail(context.stop_event)

    def _start_resource_poller(self, context: BackgroundContext) -> None:
        resources.start_resource_poller(
            context.process_pid,
            context.stop_event,
            pause_gate=context.pause_gate,
            interval=self.settings.resource_poll_interval,
        )
