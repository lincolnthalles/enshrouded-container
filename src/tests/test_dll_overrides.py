"""Tests for DLL override generation in mods module."""

from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from enshctl.mods import generate_dll_overrides, resolve_dll_overrides
from enshctl.settings import AppSettings

if TYPE_CHECKING:
    from pathlib import Path


def test_generate_overrides_without_dlls_returns_baseline(tmp_path: Path) -> None:
    # GIVEN a Mod overlay without any DLLs
    # WHEN generating overrides
    # THEN only the baseline entries are present
    assert generate_dll_overrides(tmp_path) == "mscoree,mshtml="


def test_generate_overrides_marks_win_prefixed_dll_for_load_order(tmp_path: Path) -> None:
    # GIVEN a win-prefixed DLL in the Mod overlay
    (tmp_path / "winhttp.dll").touch()

    # WHEN generating overrides
    # THEN the DLL is marked with the builtin load order
    assert generate_dll_overrides(tmp_path) == "mscoree,mshtml=,winhttp=n,b"


def test_generate_overrides_marks_other_dlls_native(tmp_path: Path) -> None:
    # GIVEN a non-win DLL in the Mod overlay
    (tmp_path / "dinput8.dll").touch()

    # WHEN generating overrides
    # THEN the DLL is marked native only
    assert generate_dll_overrides(tmp_path) == "mscoree,mshtml=,dinput8=n"


def test_generate_overrides_marks_mixed_dlls_by_prefix(tmp_path: Path) -> None:
    # GIVEN a win-prefixed and a non-win DLL in the Mod overlay
    (tmp_path / "winhttp.dll").touch()
    (tmp_path / "dinput8.dll").touch()

    # WHEN generating overrides
    # THEN each DLL carries the marking for its prefix, sorted by name
    assert generate_dll_overrides(tmp_path) == "mscoree,mshtml=,dinput8=n,winhttp=n,b"


def test_generate_overrides_finds_nested_dlls(tmp_path: Path) -> None:
    # GIVEN a DLL nested below the Mod overlay root
    subdir = tmp_path / "Engine" / "Binaries" / "ThirdParty"
    subdir.mkdir(parents=True)
    (subdir / "winmm.dll").touch()

    # WHEN generating overrides
    # THEN the nested DLL is included
    assert generate_dll_overrides(tmp_path) == "mscoree,mshtml=,winmm=n,b"


def test_generate_overrides_accepts_uppercase_extension(tmp_path: Path) -> None:
    # GIVEN DLLs whose extensions use mixed case
    (tmp_path / "mylib.DLL").touch()
    (tmp_path / "another.Dll").touch()

    # WHEN generating overrides
    # THEN both files are treated as DLLs
    result = generate_dll_overrides(tmp_path)
    assert "mylib=n" in result
    assert "another=n" in result


def test_generate_overrides_normalizes_win_prefix_case(tmp_path: Path) -> None:
    # GIVEN win-prefixed DLLs whose names use mixed case
    (tmp_path / "WinHTTP.dll").touch()
    (tmp_path / "WINMM.DLL").touch()

    # WHEN generating overrides
    # THEN the lowercased names carry the builtin load order
    result = generate_dll_overrides(tmp_path)
    assert "winhttp=n,b" in result
    assert "winmm=n,b" in result


def test_generate_overrides_ignores_non_dll_files(tmp_path: Path) -> None:
    # GIVEN non-DLL files alongside one DLL in the Mod overlay
    (tmp_path / "readme.txt").touch()
    (tmp_path / "config.json").touch()
    (tmp_path / "mylib.dll").touch()

    # WHEN generating overrides
    # THEN only the DLL is included
    assert generate_dll_overrides(tmp_path) == "mscoree,mshtml=,mylib=n"


def test_resolve_dll_overrides_uses_user_value() -> None:
    # GIVEN an explicit WINEDLLOVERRIDES setting
    settings = replace(AppSettings(), winedlloverrides="dinput8=n")

    # WHEN resolving overrides
    # THEN the settings value wins verbatim over generation
    with patch("enshctl.mods.generate_dll_overrides", side_effect=AssertionError("must not generate")):
        assert resolve_dll_overrides(settings) == "dinput8=n"


@pytest.mark.parametrize("value", ["", "   "])
def test_resolve_dll_overrides_preserves_explicit_value(value: str) -> None:
    # GIVEN an explicitly empty or whitespace-only WINEDLLOVERRIDES setting
    settings = replace(AppSettings(), winedlloverrides=value)

    # WHEN resolving overrides
    # THEN the explicit value passes through instead of generating overrides
    assert resolve_dll_overrides(settings) == value


def test_resolve_dll_overrides_generates_when_unset() -> None:
    # GIVEN winedlloverrides unset
    settings = replace(AppSettings(), winedlloverrides=None)

    # WHEN resolving overrides
    # THEN generated overrides apply
    with patch("enshctl.mods.generate_dll_overrides", return_value="mscoree,mshtml=,mylib=n") as mock_generate:
        assert resolve_dll_overrides(settings) == "mscoree,mshtml=,mylib=n"
    mock_generate.assert_called_once_with()
