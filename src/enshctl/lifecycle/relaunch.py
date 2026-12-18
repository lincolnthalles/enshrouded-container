"""Relaunch coordination — precedence, exit acceptance, and in-process relaunch loop."""

import logging
import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, cast

from enshctl.backup_protocol import Trigger
from enshctl.staging import STARTUP_ERRORS

if TYPE_CHECKING:
    from enshctl.config import SaveDirectories
    from enshctl.download.types import ManifestRecord
    from enshctl.lifecycle.types import LifecycleOutcome
    from enshctl.restore_flow import RestoreOutcome
    from enshctl.settings import AppSettings
    from enshctl.staging import PreparedServer

logger = logging.getLogger(__name__)


class RelaunchKind(StrEnum):
    """Why the lifecycle should relaunch the server in-process."""

    UPDATE = "update"
    ROLLBACK = "rollback"
    RECOVERY = "recovery"
    RESTART = "restart"

    @property
    def trigger(self) -> Trigger:
        """The ordered-exit Backup trigger for this relaunch kind."""
        return _RELAUNCH_TRIGGERS[self]

    @property
    def may_accept_after_exit(self) -> bool:
        """Whether this kind may be accepted after the server process has exited."""
        return self in (RelaunchKind.UPDATE, RelaunchKind.ROLLBACK)


_RELAUNCH_TRIGGERS = {
    RelaunchKind.UPDATE: Trigger.UPDATE,
    RelaunchKind.ROLLBACK: Trigger.ROLLBACK,
    RelaunchKind.RECOVERY: Trigger.RECOVERY,
    RelaunchKind.RESTART: Trigger.RESTART,
}

RELAUNCH_PRECEDENCE = (
    RelaunchKind.UPDATE,
    RelaunchKind.ROLLBACK,
    RelaunchKind.RECOVERY,
    RelaunchKind.RESTART,
)


@dataclass(frozen=True)
class RelaunchIntent:
    """One consumed relaunch request; only an update relaunch carries a Manifest."""

    kind: RelaunchKind
    manifest: ManifestRecord | None = None

    def __post_init__(self) -> None:
        """Reject an intent whose Manifest does not match its kind."""
        if self.kind is RelaunchKind.UPDATE and self.manifest is None:
            msg = "An update relaunch intent requires its pending Manifest"
            raise ValueError(msg)
        if self.kind is not RelaunchKind.UPDATE and self.manifest is not None:
            msg = "Only an update relaunch intent carries a Manifest"
            raise ValueError(msg)

    def accepts_exit(self, *, exit_code: int, trigger: Trigger | None) -> bool:
        """Whether this intent is valid for the ordered exit that just completed."""
        return exit_code == 0 and trigger is self.kind.trigger


class LifecycleRunner(Protocol):
    """One server lifecycle whose outcome the coordinator consumes."""

    def run(self) -> LifecycleOutcome: ...


class StageCallable(Protocol):
    """Callable that stages one Manifest selection."""

    def __call__(
        self,
        settings: AppSettings,
        *,
        target: ManifestRecord | None = None,
    ) -> PreparedServer: ...


class ActivateManifest(Protocol):
    """Callable that records the Active Manifest and starts Manifest pruning."""

    def __call__(
        self,
        settings: AppSettings,
        active_id: str,
        *,
        stop_event: threading.Event,
    ) -> threading.Thread | None: ...


class ScheduledRestore(Protocol):
    """Callable that restores the configured rollback Backup between lifecycles."""

    def __call__(
        self,
        settings: AppSettings,
        save_directories: SaveDirectories,
    ) -> RestoreOutcome | None: ...


class BuildLifecycle(Protocol):
    """Callable that constructs one Server lifecycle around the shared coordinator."""

    def __call__(
        self,
        settings: AppSettings,
        *,
        active_manifest: ManifestRecord,
        shutdown_event: threading.Event,
        save_directories: SaveDirectories,
        relaunch: RelaunchCoordinator,
    ) -> LifecycleRunner: ...


@dataclass(frozen=True)
class RelaunchDependencies:
    """Side effects the relaunch loop needs from the wiring layer."""

    stage: StageCallable
    activate_manifest: ActivateManifest
    scheduled_restore: ScheduledRestore
    build_lifecycle: BuildLifecycle


class RelaunchCoordinator:
    """Own relaunch selection, exit acceptance, and the post-exit relaunch sequence."""

    def __init__(self, settings: AppSettings, dependencies: RelaunchDependencies) -> None:
        self._settings = settings
        self._dependencies = dependencies
        self._pending: list[RelaunchIntent] = []
        self._lock = threading.Lock()

    def request(self, intent: RelaunchIntent) -> None:
        """Queue one relaunch request from a producer thread."""
        with self._lock:
            self._pending.append(intent)

    def take(self, *, process_alive: bool) -> RelaunchIntent | None:
        """Drain pending requests and select the highest-precedence acceptable intent."""
        with self._lock:
            pending = self._pending
            self._pending = []
        if not pending:
            return None
        latest: dict[RelaunchKind, RelaunchIntent] = {}
        for intent in pending:
            latest[intent.kind] = intent
        for kind in RELAUNCH_PRECEDENCE:
            intent = latest.get(kind)
            if intent is None:
                continue
            if not process_alive and not kind.may_accept_after_exit:
                continue
            return intent
        return None

    def run(self, prepared: PreparedServer, *, shutdown_event: threading.Event) -> int:
        """Run the current lifecycle and any accepted relaunch until final exit."""
        current = prepared
        while True:
            self._clear_pending()
            lifecycle = self._dependencies.build_lifecycle(
                self._settings,
                active_manifest=current.active_manifest,
                shutdown_event=shutdown_event,
                save_directories=current.save_directories,
                relaunch=self,
            )
            outcome = lifecycle.run()
            intent = outcome.relaunch
            if intent is None or outcome.exit_code != 0:
                return outcome.exit_code
            selected = cast("RelaunchIntent", intent)
            if shutdown_event.is_set():
                return outcome.exit_code
            if self._settings.rollback_enabled:
                self._dependencies.scheduled_restore(self._settings, current.save_directories)
                if shutdown_event.is_set():
                    return 0
            relaunch_result = self._prepare(current, selected)
            if relaunch_result is None:
                return 1
            next_prepared, reuse_prepared = relaunch_result
            if shutdown_event.is_set():
                return 0
            if not reuse_prepared:
                self._dependencies.activate_manifest(
                    self._settings,
                    next_prepared.active_manifest.manifest_id,
                    stop_event=shutdown_event,
                )
            current = next_prepared

    def _clear_pending(self) -> None:
        with self._lock:
            self._pending = []

    def _prepare(
        self,
        current: PreparedServer,
        intent: RelaunchIntent,
    ) -> tuple[PreparedServer, bool] | None:
        if intent.kind is RelaunchKind.UPDATE:
            target = intent.manifest
            if target is None:
                logger.error("Auto Update: restart requested without a pending Manifest")
                return None
            logger.info("Auto Update: relaunching with manifest %s", target.manifest_id)
            try:
                return self._dependencies.stage(self._settings, target=target), False
            except STARTUP_ERRORS:
                logger.exception("Update restart failed")
                return None
        if intent.kind is RelaunchKind.RESTART:
            logger.info("Auto Restart: relaunching from the prepared Game tree")
            return current, True
        if intent.kind is RelaunchKind.RECOVERY:
            logger.info("Auto Pause: relaunching after recovery restart")
            return current, True
        if intent.kind is RelaunchKind.ROLLBACK:
            try:
                return self._dependencies.stage(self._settings), False
            except STARTUP_ERRORS:
                logger.exception("Auto rollback: relaunch staging failed")
                return None
        logger.error("Start: unsupported relaunch kind %s", intent.kind)
        return None
