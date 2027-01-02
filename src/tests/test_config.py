"""Tests for config module."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from enshctl.config import (
    QueryEndpoint,
    env_to_dict,
    generate_config,
    generated_query_endpoint,
    generated_save_directories,
    write_generated_config,
)
from enshctl.paths import SAVE_DIR
from enshctl.settings import AppSettings


def _settings(backup_dir: Path = Path("/data/backups")) -> AppSettings:
    return AppSettings(backup_dir=str(backup_dir))


def _read_save_dir(config_path: Path, *, backup_dir: Path = Path("/data/backups")) -> Path:
    return generated_save_directories(config_path, settings=_settings(backup_dir)).saves_dir


def test_generate_config_keeps_untargeted_nested_fields_and_preserves_base() -> None:
    from unittest.mock import patch

    # GIVEN a base config with game-written nested fields
    base: dict[str, Any] = {"name": "Base", "gameSettings": {"isPvp": False, "slots": 4}}

    # WHEN generating with one nested env override
    with patch("enshctl.config.load_base_config", return_value=base):
        result = generate_config({"ENSHROUDED_GAME_SETTINGS__IS_PVP": "true"}, is_persisted=False)

    # THEN the override applies, the untargeted sibling survives, and the base is unmodified
    assert result["gameSettings"] == {"isPvp": True, "slots": 4}
    assert result["name"] == "Base"
    assert base == {"name": "Base", "gameSettings": {"isPvp": False, "slots": 4}}


def test_env_to_dict_without_source_reads_process_environment() -> None:
    from unittest.mock import patch

    # GIVEN a process environment carrying an ENSHROUDED_* value
    with patch("enshctl.config.environ", {"ENSHROUDED_NAME": "Ambient"}):
        # WHEN parsing without an explicit mapping
        result = env_to_dict()
    # THEN the ambient value is used
    assert result["name"] == "Ambient"


def test_env_to_dict_with_explicit_source_ignores_process_environment() -> None:
    from unittest.mock import patch

    # GIVEN ambient and explicit values that differ
    with patch(
        "enshctl.config.environ",
        {"ENSHROUDED_NAME": "Ambient", "ENSHROUDED_SAVE_DIRECTORY": "/ambient/saves"},
    ):
        # WHEN parsing an explicit mapping
        result = env_to_dict({"ENSHROUDED_NAME": "Explicit"})
    # THEN only the supplied mapping contributes
    assert result == {"name": "Explicit"}


def test_env_to_dict_simple() -> None:
    result = env_to_dict({"ENSHROUDED_NAME": "Test Server"})
    assert result["name"] == "Test Server"


def test_env_to_dict_snake_case_key() -> None:
    result = env_to_dict({"ENSHROUDED_SLOT_COUNT": "8"})
    assert result["slotCount"] == 8


def test_env_to_dict_nested() -> None:
    result = env_to_dict({"ENSHROUDED_GAME_SETTINGS__IS_PVP": "true"})
    assert result["gameSettings"]["isPvp"] is True


def test_env_to_dict_ignores_empty_prefix_remainder() -> None:
    # GIVEN a prefixed variable whose remainder is empty
    # WHEN parsing it
    # THEN it does not produce a config key
    assert env_to_dict({"ENSHROUDED_": "ignored"}) == {}


def test_env_to_dict_parses_float_value() -> None:
    # GIVEN a nested day-time factor key with a decimal value
    # WHEN parsing it
    # THEN the value is the float, not the raw string
    result = env_to_dict({"ENSHROUDED_GAME_SETTINGS__DAY_TIME_FACTOR": "1.5"})
    assert result == {"gameSettings": {"dayTimeFactor": 1.5}}


def test_env_to_dict_parses_json_array_value() -> None:
    # GIVEN a key whose value is a JSON array
    # WHEN parsing it
    # THEN the value is the parsed array
    result = env_to_dict({"ENSHROUDED_TAGS": '["English", "Exploration"]'})
    assert result == {"tags": ["English", "Exploration"]}


def test_env_to_dict_ignores_non_enshrouded() -> None:
    result = env_to_dict({"SERVER_NAME": "ignored"})
    assert result == {}


def test_env_to_dict_mixed_case_prefix() -> None:
    result = env_to_dict({"Enshrouded_MIXED_case_TEST": "1"})
    assert result["mixedCaseTest"] == 1


def test_generate_config_resolves_name_keyed_array_override() -> None:
    from unittest.mock import patch

    # GIVEN a base config whose userGroups are an array, overridden per group by env vars
    base: dict[str, Any] = {"userGroups": [{"name": "default"}], "bans": []}
    source = {
        "ENSHROUDED_USER_GROUPS__ADMIN__PASSWORD": "AdminXXXXXXXX",
        "ENSHROUDED_USER_GROUPS__ADMIN__CAN_KICK_BAN": "true",
        "ENSHROUDED_USER_GROUPS__FRIEND__PASSWORD": "FriendXXXXXXXX",
        "ENSHROUDED_USER_GROUPS__FRIEND__CAN_KICK_BAN": "false",
    }

    # WHEN generating the config
    with patch("enshctl.config.load_base_config", return_value=base):
        result = generate_config(source, is_persisted=False)

    # THEN each env group becomes an array entry carrying its group name
    assert result["userGroups"] == [
        {"password": "AdminXXXXXXXX", "canKickBan": True, "name": "admin"},
        {"password": "FriendXXXXXXXX", "canKickBan": False, "name": "friend"},
    ]
    assert result["bans"] == []


def test_generate_config_resolves_nested_name_keyed_array_override() -> None:
    from unittest.mock import patch

    # GIVEN a nested base array overridden per entry by env vars
    base: dict[str, Any] = {"outer": {"items": []}}
    source = {
        "ENSHROUDED_OUTER__ITEMS__A__VALUE": "1",
        "ENSHROUDED_OUTER__ITEMS__B__VALUE": "2",
    }

    # WHEN generating the config
    with patch("enshctl.config.load_base_config", return_value=base):
        result = generate_config(source, is_persisted=False)

    # THEN the nested entries become an array carrying their entry names
    assert result["outer"]["items"] == [
        {"value": 1, "name": "a"},
        {"value": 2, "name": "b"},
    ]


def test_generated_save_dir_reads_absolute_path(tmp_path: Path) -> None:
    # GIVEN a Generated config naming an absolute save directory
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"saveDirectory": "/mnt/nfs/saves"}')
    # WHEN resolving the save directory
    # THEN that path is used
    assert _read_save_dir(config_file, backup_dir=Path("/data/backups")) == Path("/mnt/nfs/saves")


def test_generated_save_dir_defaults_when_missing(tmp_path: Path) -> None:
    # GIVEN no Generated config file
    # WHEN resolving the save directory
    # THEN the volume default is used
    assert _read_save_dir(tmp_path / "missing.json", backup_dir=Path("/data/backups")) == SAVE_DIR


def test_generated_save_dir_defaults_when_relative(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN a Generated config with a relative save directory
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"saveDirectory": "saves"}')
    with caplog.at_level("WARNING", logger="enshctl.config"):
        # WHEN resolving the save directory
        result = _read_save_dir(config_file, backup_dir=Path("/data/backups"))
    # THEN the volume default is used with a warning
    assert result == SAVE_DIR
    assert "not absolute" in caplog.text


@pytest.mark.parametrize("broken_path", ["invalid_json", "directory"])
def test_generated_save_dir_defaults_when_unreadable(
    tmp_path: Path,
    broken_path: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN an invalid JSON file or a directory at the Generated config path
    config_path = tmp_path / "enshrouded_server.json"
    if broken_path == "invalid_json":
        config_path.write_text("not json")
    else:
        config_path = tmp_path
    with caplog.at_level("WARNING", logger="enshctl.config"):
        # WHEN resolving the save directory
        result = _read_save_dir(config_path, backup_dir=Path("/data/backups"))
    # THEN the volume default is used with a warning
    assert result == SAVE_DIR
    assert "Could not read Generated config" in caplog.text


@pytest.mark.parametrize(
    "configured",
    [
        "/data",
        "/",
        "/data/saves/../backups",
        "//data/backups",
    ],
)
def test_generated_save_dir_defaults_when_unsafe(
    tmp_path: Path,
    configured: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN a Generated config whose save directory overlaps protected data
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text(json.dumps({"saveDirectory": configured}))
    with caplog.at_level("WARNING", logger="enshctl.config"):
        # WHEN resolving the save directory
        result = _read_save_dir(config_file, backup_dir=Path("/data/backups"))
    # THEN the volume default is used with a warning
    assert result == SAVE_DIR
    assert "overlaps protected path" in caplog.text


def test_generated_save_dir_defaults_when_symlinked_protected(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN a symlink whose target is the backups directory
    backups = tmp_path / "backups"
    backups.mkdir()
    link = tmp_path / "saves-link"
    link.symlink_to(backups)
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text(f'{{"saveDirectory": "{link}"}}')
    with caplog.at_level("WARNING", logger="enshctl.config"):
        # WHEN resolving the save directory
        result = _read_save_dir(config_file, backup_dir=backups)
    # THEN the volume default is used with a warning
    assert result == SAVE_DIR
    assert "overlaps protected path" in caplog.text


def test_generated_save_dir_warns_for_non_string(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN a Generated config with a numeric save directory
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"saveDirectory": 123}')
    with caplog.at_level("WARNING", logger="enshctl.config"):
        # WHEN resolving the save directory
        result = _read_save_dir(config_file, backup_dir=Path("/data/backups"))
    # THEN the volume default is used with a warning
    assert result == SAVE_DIR
    assert "not a string" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        '{"saveDirectory": "a\\u0000b"}',
        '{"saveDirectory": "/mnt/\\u0000/saves"}',
    ],
)
def test_generated_save_dir_defaults_for_malformed_values(tmp_path: Path, payload: str) -> None:
    # GIVEN a Generated config with a malformed save directory value
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text(payload)
    # WHEN resolving the save directory
    # THEN the volume default is used
    assert _read_save_dir(config_file, backup_dir=Path("/data/backups")) == SAVE_DIR


def test_generated_save_directories_pair_sibling_restore_tmp(tmp_path: Path) -> None:
    # GIVEN a Generated config naming an absolute save directory
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"saveDirectory": "/mnt/nfs/saves"}')

    # WHEN resolving the save locations
    result = generated_save_directories(config_file, settings=_settings())

    # THEN the restore staging directory is a sibling of the save directory
    assert result.saves_dir == Path("/mnt/nfs/saves")
    assert result.restore_tmp_dir == Path("/mnt/nfs/saves-restore-tmp")


@pytest.mark.parametrize(
    "configured",
    [
        "/data",
        "/mnt/\x00/saves",
    ],
)
def test_write_generated_config_resolves_invalid_save_dir_before_write(
    configured: str,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    # GIVEN a Generated config whose saveDirectory is protected or malformed
    written: list[dict[str, Any]] = []

    def capture(config: dict[str, Any], **_kwargs: object) -> None:
        written.append(deepcopy(config))

    with (
        patch("enshctl.config.environ", {"ENSHROUDED_SAVE_DIRECTORY": configured}),
        patch("enshctl.config.load_base_config", return_value={}),
        patch("enshctl.config.write_config", side_effect=capture),
        caplog.at_level("WARNING", logger="enshctl.config"),
    ):
        # WHEN writing the Generated config
        result = write_generated_config(
            _settings(),
            tracking_file=tmp_path / ".enshrouded-tracked.json",
            is_persisted=False,
        )

    # THEN the safe directory is returned and only the safe value is written
    assert result.saves_dir == SAVE_DIR
    assert result.restore_tmp_dir == SAVE_DIR.parent / "saves-restore-tmp"
    assert len(written) == 1
    assert written[0]["saveDirectory"] == str(SAVE_DIR)
    assert "Using save directory" in caplog.text


def test_write_generated_config_preserves_absolute_save_dir_without_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import patch

    # GIVEN an absolute, non-protected save directory with a trailing separator
    saves = tmp_path / "custom" / "saves"
    configured = f"{saves}/"
    written: list[dict[str, Any]] = []

    def capture(config: dict[str, Any], **_kwargs: object) -> None:
        written.append(deepcopy(config))

    with (
        patch("enshctl.config.environ", {"ENSHROUDED_SAVE_DIRECTORY": configured}),
        patch("enshctl.config.load_base_config", return_value={}),
        patch("enshctl.config.write_config", side_effect=capture),
        caplog.at_level("WARNING", logger="enshctl.config"),
    ):
        # WHEN writing the Generated config
        result = write_generated_config(
            _settings(),
            tracking_file=tmp_path / ".enshrouded-tracked.json",
            is_persisted=False,
        )

    # THEN the equivalent path is written unchanged without a warning
    assert result.saves_dir == saves
    assert len(written) == 1
    assert written[0]["saveDirectory"] == configured
    assert "Using save directory" not in caplog.text


def test_write_generated_config_round_trips_through_reader(tmp_path: Path) -> None:
    from unittest.mock import patch

    # GIVEN a Generated config whose unsafe saveDirectory resolves before writing
    written: list[dict[str, Any]] = []

    def capture(config: dict[str, Any], **_kwargs: object) -> None:
        written.append(deepcopy(config))

    with (
        patch("enshctl.config.environ", {"ENSHROUDED_SAVE_DIRECTORY": "/data"}),
        patch("enshctl.config.load_base_config", return_value={}),
        patch("enshctl.config.write_config", side_effect=capture),
    ):
        written_dirs = write_generated_config(
            _settings(),
            tracking_file=tmp_path / ".enshrouded-tracked.json",
            is_persisted=False,
        )

    # WHEN reading the written config back through the consumer path
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text(json.dumps(written[0]))
    read_dirs = generated_save_directories(config_file, settings=_settings())

    # THEN the writer and reader agree on the save locations
    assert read_dirs == written_dirs


def test_generated_query_endpoint_reads_wildcard_ip(tmp_path: Path) -> None:
    # GIVEN a Generated config binding the wildcard address
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"ip": "0.0.0.0", "queryPort": 15637}')

    # WHEN resolving the query endpoint
    endpoint = generated_query_endpoint(config_file)

    # THEN the loopback address and port are used
    assert endpoint == QueryEndpoint("127.0.0.1", 15637)


def test_generated_query_endpoint_reads_ipv6_wildcard(tmp_path: Path) -> None:
    # GIVEN an IPv6 wildcard bind
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"ip": "::", "queryPort": 15637}')

    # WHEN resolving the query endpoint
    endpoint = generated_query_endpoint(config_file)

    # THEN the IPv6 loopback is used
    assert endpoint == QueryEndpoint("::1", 15637)


@pytest.mark.parametrize("port", [0, 65536, True, "15637", 15637.0])
def test_generated_query_endpoint_rejects_invalid_port(
    tmp_path: Path,
    port: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN an invalid query port
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text(json.dumps({"ip": "0.0.0.0", "queryPort": port}))  # noqa: S104

    # WHEN resolving the query endpoint
    with caplog.at_level("WARNING", logger="enshctl.config"):
        endpoint = generated_query_endpoint(config_file)

    # THEN no endpoint is returned and the value is named
    assert endpoint is None
    assert "queryPort" in caplog.text


def test_generated_query_endpoint_rejects_missing_or_invalid_document(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # GIVEN missing and non-object Generated configs
    missing = tmp_path / "missing.json"
    invalid = tmp_path / "invalid.json"
    invalid.write_text("[]")

    # WHEN resolving either endpoint
    with caplog.at_level("WARNING", logger="enshctl.config"):
        missing_endpoint = generated_query_endpoint(missing)
        invalid_endpoint = generated_query_endpoint(invalid)

    # THEN both are unavailable and a warning is logged
    assert missing_endpoint is None
    assert invalid_endpoint is None
    assert "Auto Pause query endpoint is unavailable" in caplog.text


def test_generated_query_endpoint_rejects_invalid_address(tmp_path: Path) -> None:
    # GIVEN an unparseable bind address
    config_file = tmp_path / "enshrouded_server.json"
    config_file.write_text('{"ip": "not an address", "queryPort": 15637}')

    # WHEN resolving the query endpoint
    endpoint = generated_query_endpoint(config_file)

    # THEN loopback is used for A2S
    assert endpoint == QueryEndpoint("127.0.0.1", 15637)


def test_generate_config_without_source_reads_process_environment() -> None:
    from unittest.mock import patch

    # GIVEN an ambient ENSHROUDED_* value and an empty base config
    with (
        patch("enshctl.config.environ", {"ENSHROUDED_NAME": "Ambient"}),
        patch("enshctl.config.load_base_config", return_value={}),
    ):
        # WHEN generating without an explicit mapping
        result = generate_config(is_persisted=False)
    # THEN the ambient override is applied
    assert result["name"] == "Ambient"


def test_generate_config_with_explicit_source_ignores_process_environment() -> None:
    from unittest.mock import patch

    # GIVEN ambient values that differ from the supplied mapping
    with (
        patch(
            "enshctl.config.environ",
            {"ENSHROUDED_NAME": "Ambient", "ENSHROUDED_SAVE_DIRECTORY": "/ambient/saves"},
        ),
        patch("enshctl.config.load_base_config", return_value={}),
    ):
        # WHEN generating from an explicit mapping
        result = generate_config({"ENSHROUDED_NAME": "Explicit"}, is_persisted=False)
    # THEN only the supplied mapping contributes
    assert result["name"] == "Explicit"
    assert result["saveDirectory"] == "/data/saves"


def test_generate_config_remaps_relative_save_directory(caplog: pytest.LogCaptureFixture) -> None:
    from unittest.mock import patch

    # GIVEN a base config with a relative saveDirectory
    with (
        patch("enshctl.config.load_base_config", return_value={"saveDirectory": "./savegame"}),
        caplog.at_level("WARNING", logger="enshctl.config"),
    ):
        # WHEN generating the config
        result = generate_config({}, is_persisted=False)
    # THEN it remaps to the volume path with a warning naming the value
    assert result["saveDirectory"] == "/data/saves"
    assert "./savegame" in caplog.text


def test_generate_config_remaps_relative_log_directory() -> None:
    from unittest.mock import patch

    # GIVEN a base config with a relative logDirectory
    with patch("enshctl.config.load_base_config", return_value={"logDirectory": "logs"}):
        # WHEN generating the config
        result = generate_config({}, is_persisted=False)
    # THEN it remaps to the volume path
    assert result["logDirectory"] == "/data/logs"


def test_generate_config_remaps_env_relative_save_directory() -> None:
    from unittest.mock import patch

    # GIVEN a relative save directory in the supplied mapping
    source = {"ENSHROUDED_SAVE_DIRECTORY": "./savegame"}
    with patch("enshctl.config.load_base_config", return_value={}):
        # WHEN generating the config
        result = generate_config(source, is_persisted=False)
    # THEN the env value is remapped, not passed through
    assert result["saveDirectory"] == "/data/saves"


def test_generate_config_empty_save_directory_falls_back_to_default() -> None:
    from unittest.mock import patch

    # GIVEN an empty save directory in the supplied mapping
    source = {"ENSHROUDED_SAVE_DIRECTORY": ""}
    with patch("enshctl.config.load_base_config", return_value={}):
        # WHEN generating the config
        result = generate_config(source, is_persisted=False)
    # THEN the default volume path is used, not the empty string
    assert result["saveDirectory"] == "/data/saves"


def test_generate_config_whitespace_base_save_directory_falls_back_to_default() -> None:
    from unittest.mock import patch

    # GIVEN a whitespace-only save directory in the base config
    with patch("enshctl.config.load_base_config", return_value={"saveDirectory": "   "}):
        # WHEN generating the config
        result = generate_config({}, is_persisted=False)
    # THEN the default volume path is used
    assert result["saveDirectory"] == "/data/saves"


def test_generate_config_keeps_absolute_custom_paths() -> None:
    from unittest.mock import patch

    # GIVEN absolute custom paths in the supplied mapping
    source = {
        "ENSHROUDED_SAVE_DIRECTORY": "/mnt/nfs/saves",
        "ENSHROUDED_LOG_DIRECTORY": "/mnt/nfs/logs",
    }
    with patch("enshctl.config.load_base_config", return_value={}):
        # WHEN generating the config
        result = generate_config(source, is_persisted=False)
    # THEN they pass through untouched
    assert result["saveDirectory"] == "/mnt/nfs/saves"
    assert result["logDirectory"] == "/mnt/nfs/logs"
