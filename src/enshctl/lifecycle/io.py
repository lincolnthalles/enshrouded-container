"""Lifecycle seams and their production adapters."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from enshctl.backup.core import backup_needed as backup_is_needed
from enshctl.lifecycle import backup, server, wine
from enshctl.pidfile import PidFile

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

    from enshctl.backup_protocol import BackupRequest
    from enshctl.config import SaveDirectories
    from enshctl.lifecycle.types import ServerProcess
    from enshctl.settings import AppSettings


class ProcessControl(Protocol):
    """Launch, signal, and output stream operations for one server process."""

    def start(self) -> ServerProcess: ...

    def signal_game(self, sig: int) -> bool: ...

    def stream(
        self,
        process: ServerProcess,
        *,
        on_line: Callable[[str], None] | None = None,
    ) -> threading.Thread: ...


class LifecycleIO(Protocol):
    """Backup, Wine, and PID side effects of one lifecycle exit."""

    def backup_needed(self) -> bool: ...

    def run_backup(self, request: BackupRequest) -> None: ...

    def cleanup_wine(self) -> None: ...

    def write_pid(self, pid: int) -> None: ...

    def clear_pid(self) -> None: ...


@dataclass(frozen=True)
class SystemProcessControl:
    """Production process adapter — Wine launch, signaling, and output streaming."""

    settings: AppSettings

    def start(self) -> ServerProcess:
        return server.start(self.settings)

    def signal_game(self, sig: int) -> bool:
        return server.signal_game(sig)

    def stream(
        self,
        process: ServerProcess,
        *,
        on_line: Callable[[str], None] | None = None,
    ) -> threading.Thread:
        return server.stream(process, on_line=on_line)

    def suspend_all(self) -> bool:
        return server.suspend_all()

    def resume_all(self) -> bool:
        return server.resume_all()


@dataclass(frozen=True)
class SystemLifecycleIO:
    """Production exit adapter — backup spawning, Wine cleanup, and the PID file."""

    settings: AppSettings
    save_directories: SaveDirectories
    pid_file: PidFile = field(default_factory=PidFile)

    def backup_needed(self) -> bool:
        return backup_is_needed(self.save_directories.saves_dir)

    def run_backup(self, request: BackupRequest) -> None:
        backup.run_backup(request, saves_dir=self.save_directories.saves_dir)

    def cleanup_wine(self) -> None:
        wine.cleanup(self.settings)

    def write_pid(self, pid: int) -> None:
        self.pid_file.write(pid)

    def clear_pid(self) -> None:
        self.pid_file.clear()
