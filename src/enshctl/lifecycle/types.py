"""Lifecycle value types and the server process contract."""

from dataclasses import dataclass
from enum import StrEnum
from typing import IO, TYPE_CHECKING, Protocol

from enshctl.backup_protocol import Trigger

if TYPE_CHECKING:
    from enshctl.download.types import ManifestRecord


class ServerProcess(Protocol):
    """The subset of a running server process the lifecycle controls."""

    pid: int
    stdout: IO[bytes] | None

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def send_signal(self, sig: int) -> None: ...

    def kill(self) -> None: ...


class PauseControl(Protocol):
    """The lifecycle exit seam for Auto Pause."""

    def stop(self) -> None: ...

    def resume_for_shutdown(self) -> None: ...


@dataclass(frozen=True)
class ExitRequest:
    """One ordered lifecycle exit, carrying its Backup trigger and exit code."""

    trigger: Trigger | None
    exit_code: int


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


@dataclass(frozen=True)
class LifecycleOutcome:
    """The result of one lifecycle run: its exit code and accepted relaunch, if any."""

    exit_code: int
    relaunch: RelaunchIntent | None = None
