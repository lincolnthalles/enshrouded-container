"""Tests for cmd subcommand registry."""

from enshctl.commands import COMMANDS
from enshctl.commands.autopause import run as autopause_run
from enshctl.commands.backup import run as backup_run
from enshctl.commands.debug_config import run as debug_config_run
from enshctl.commands.download import run as download_run
from enshctl.commands.install import run as install_run
from enshctl.commands.prune import run as prune_run
from enshctl.commands.restore import run as restore_run
from enshctl.commands.start import run as start_run
from enshctl.commands.verify import run as verify_run
from enshctl.commands.version_info import run as version_info_run


def test_registry_maps_every_command_to_its_handler() -> None:
    assert {
        "autopause": autopause_run,
        "backup": backup_run,
        "debug-config": debug_config_run,
        "download": download_run,
        "install": install_run,
        "prune": prune_run,
        "restore": restore_run,
        "start": start_run,
        "verify": verify_run,
        "version-info": version_info_run,
    } == COMMANDS
