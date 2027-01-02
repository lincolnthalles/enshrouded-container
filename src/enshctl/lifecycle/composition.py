"""Startup composition root — host preparation, staging, and lifecycle construction."""

import logging
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from os import environ
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from enshctl import manifest_retention, mods, staging
from enshctl.files import chown_tree
from enshctl.lifecycle import ServerLifecycle
from enshctl.lifecycle.auto_update import is_auto_update_active
from enshctl.lifecycle.backgrounds import SystemLifecycleBackgrounds
from enshctl.lifecycle.control import ControlFiles
from enshctl.lifecycle.io import SystemLifecycleIO, SystemProcessControl
from enshctl.lifecycle.relaunch import (
    ActivateManifest,
    BuildLifecycle,
    RelaunchCoordinator,
    RelaunchDependencies,
    ScheduledRestore,
    StageCallable,
)
from enshctl.lifecycle.rollback import (
    describe_startup,
    is_rollback_active,
    restore_at_startup,
    restore_for_restart,
)
from enshctl.lifecycle.wine import ensure_prefix
from enshctl.paths import (
    AUTOPAUSE_DIR,
    BACKUP_BASE_DIR,
    CONFIG_DIR,
    LOG_DIR,
    MANIFESTS_DIR,
    MOD_OVERLAY_DIR,
    SAVE_DIR,
    WINE_PREFIX,
    X11_DIR,
)
from enshctl.restore_flow import RestoreOutcome
from enshctl.staging import STARTUP_ERRORS, PreparedServer

if TYPE_CHECKING:
    from collections.abc import Callable

    from enshctl.config import SaveDirectories
    from enshctl.download.types import ManifestRecord
    from enshctl.settings import AppSettings

logger = logging.getLogger(__name__)


class CleanupPrune(Protocol):
    """Callable that removes interrupted Manifest deletion data."""

    def __call__(self) -> None: ...


class HostSetup(Protocol):
    """Callable that validates and prepares the container host before prune cleanup."""

    def __call__(self, settings: AppSettings) -> None: ...


class RuntimeSetup(Protocol):
    """Callable that prepares the X11 socket and Wine prefix after prune cleanup."""

    def __call__(self, settings: AppSettings) -> None: ...


def _setup_directories(settings: AppSettings) -> None:
    uid, gid = settings.puid, settings.pgid
    xdg_dir = f"/var/run/user/{uid}"
    dirs = [
        SAVE_DIR,
        LOG_DIR,
        BACKUP_BASE_DIR,
        MOD_OVERLAY_DIR,
        MANIFESTS_DIR,
        CONFIG_DIR,
        xdg_dir,
        WINE_PREFIX,
    ]

    logger.info("Recursively setting permissions for working directories under /data")
    logger.info("UID: %d, GID: %d", uid, gid)
    paths = (Path(str(p)) for p in dirs)
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            chown_tree(p, uid=uid, gid=gid)


def _setup_x11_socket() -> None:
    X11_DIR.mkdir(parents=True, exist_ok=True)
    X11_DIR.chmod(0o1777)


def _setup_timezone(settings: AppSettings) -> None:
    tz = settings.tz
    zone_path = Path(f"/usr/share/zoneinfo/{tz}")
    if zone_path.exists():
        localtime = Path("/etc/localtime")
        if localtime.is_symlink() or localtime.exists():
            localtime.unlink()
        localtime.symlink_to(zone_path)
        environ["TZ"] = tz
        with suppress(AttributeError):
            time.tzset()  # musl libc on Alpine does not support tzset
        logger.info("Timezone set to %s", tz)
    else:
        logger.warning("Timezone %s not found, defaulting to UTC", tz)
        environ["TZ"] = "UTC"


def prepare_host(settings: AppSettings) -> None:
    """Validate data roots and prepare directories before prune cleanup."""
    mods.GameTreePlan.from_settings("", settings)
    _setup_timezone(settings)
    _setup_directories(settings)


def prepare_runtime(settings: AppSettings) -> None:
    """Prepare the X11 socket and Wine prefix after prune cleanup."""
    _setup_x11_socket()
    ensure_prefix(settings)


def compose_lifecycle(
    settings: AppSettings,
    *,
    active_manifest: ManifestRecord,
    shutdown_event: threading.Event,
    save_directories: SaveDirectories,
    relaunch: RelaunchCoordinator,
) -> ServerLifecycle:
    """Build the production ServerLifecycle with its process, exit, and background adapters."""
    process_control = SystemProcessControl(settings)
    control_files = ControlFiles(AUTOPAUSE_DIR, puid=settings.puid, pgid=settings.pgid)
    return ServerLifecycle(
        settings,
        relaunch=relaunch,
        process_control=process_control,
        lifecycle_io=SystemLifecycleIO(settings=settings, save_directories=save_directories),
        backgrounds=SystemLifecycleBackgrounds(
            settings=settings,
            process_control=process_control,
            control_files=control_files,
        ),
        save_directories=save_directories,
        active_manifest=active_manifest,
        shutdown_event=shutdown_event,
    )


@dataclass(frozen=True)
class StartupSeams:
    """Host, staging, retention, rollback, and lifecycle construction seams for one start."""

    host_setup: HostSetup = prepare_host
    cleanup_prune: CleanupPrune = manifest_retention.cleanup_prune_dir
    runtime_setup: RuntimeSetup = prepare_runtime
    stage: StageCallable = staging.stage
    activate_manifest: ActivateManifest = manifest_retention.retain_after_start
    build_lifecycle: BuildLifecycle = compose_lifecycle
    startup_restore: Callable[[AppSettings, SaveDirectories], RestoreOutcome | None] = restore_at_startup
    scheduled_restore: ScheduledRestore = restore_for_restart


def _apply_startup_rollback(
    settings: AppSettings,
    prepared: PreparedServer,
    resolved: StartupSeams,
) -> int | None:
    if not is_rollback_active(settings):
        return None
    logger.info("%s", describe_startup(settings))
    logger.warning("Auto rollback: automatic live/cold/emergency backups are disabled while rollback is active")
    startup_outcome = resolved.startup_restore(settings, prepared.save_directories)
    if startup_outcome is not RestoreOutcome.SUCCESS:
        logger.error("Auto rollback: startup restore failed; not launching server")
        return 1
    return None


def run(settings: AppSettings, seams: StartupSeams) -> int:
    """Prepare the host, stage the server, and run the lifecycle relaunch loop."""
    shutdown_event = threading.Event()
    try:
        # Validate the roots before any setup I/O; the install entry is checked on the final plan.
        seams.host_setup(settings)
        seams.cleanup_prune()
        seams.runtime_setup(settings)
        prepared = seams.stage(settings)
        _ = seams.activate_manifest(settings, prepared.active_manifest.manifest_id, stop_event=shutdown_event)
    except STARTUP_ERRORS:
        logger.exception("Start failed")
        return 1

    if is_auto_update_active(settings) and mods.mod_files():
        logger.warning("Auto Update: mod files are present; automatic updates may break mods")

    if (rollback_abort := _apply_startup_rollback(settings, prepared, seams)) is not None:
        return rollback_abort

    relaunch = RelaunchCoordinator(
        settings,
        RelaunchDependencies(
            stage=seams.stage,
            activate_manifest=seams.activate_manifest,
            scheduled_restore=seams.scheduled_restore,
            build_lifecycle=seams.build_lifecycle,
        ),
    )
    return relaunch.run(prepared, shutdown_event=shutdown_event)
