"""Start subcommand — CLI entry point for the lifecycle composition root."""

import logging
from os import environ
from typing import TYPE_CHECKING

from enshctl.commands.parser import CommandParser
from enshctl.lifecycle import composition
from enshctl.settings import load_settings

if TYPE_CHECKING:
    from collections.abc import Sequence

    from enshctl.settings import AppSettings

logger = logging.getLogger(__name__)


def run(
    settings: AppSettings | None = None,
    argv: Sequence[str] = (),
    *,
    seams: composition.StartupSeams | None = None,
) -> int:
    """Run the start subcommand through the lifecycle composition root."""
    _ = CommandParser("Start subcommand").parse(argv)
    settings = settings or load_settings()
    if "BACKUP_RETENTION" in environ:
        logger.warning("BACKUP_RETENTION is ignored. Use BACKUP_KEEP_LAST, BACKUP_KEEP_DAILY, etc. instead.")
    return composition.run(settings, seams or composition.StartupSeams())
