"""Tests for the app_control tools (list_apps / open_app / close_app)."""

from __future__ import annotations

from pathlib import Path

import pytest

import ultron.tools.app_control as app_control
from ultron.tools.app_control import (
    AppListTool,
    CloseAppTool,
    OpenAppTool,
    _match,
    _normalize,
)


class TestNormalize:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Notepad", "notepad"),
            ("the Edge browser", "edge"),
            ("My Calculator app", "calculator"),
            ("visual studio code", "visual studio code"),
            ("", ""),
        ],
    )
    def test_normalize(self, raw, expected):
        assert _normalize(raw) == expected


class TestMatch:
    def test_exact_name_wins(self):
        apps = {"notepad": Path("/a/notepad.desktop")}
        assert _match("notepad", apps) == Path("/a/notepad.desktop")

    def test_word_boundary_only(self):
        # "word" must not match inside a longer name (e.g. "password").
        apps = {"password manager": Path("/a/password.desktop")}
        assert _match("word", apps) is None

    def test_shortest_whole_word_wins(self):
        apps = {
            "chrome": Path("/a/chrome.desktop"),
            "chrome somewhere": Path("/a/somewhere.desktop"),
        }
        assert _match("chrome", apps) == Path("/a/chrome.desktop")

    def test_linux_aliases(self):
        apps = {"visual studio code": Path("/a/code.desktop")}
        assert _match("vscode", apps) == Path("/a/code.desktop")


class TestListApps:
    def test_lists_apps(self, monkeypatch):
        monkeypatch.setattr(
            app_control, "_visible_apps", lambda: {"b": Path("/b"), "a": Path("/a")}
        )
        result = AppListTool().execute()
        assert result.success
        assert result.content == "a\nb"
        assert result.metadata["apps"] == ["a", "b"]

    def test_empty_desktop(self, monkeypatch):
        monkeypatch.setattr(app_control, "_visible_apps", lambda: {})
        result = AppListTool().execute()
        assert result.success
        assert "No applications" in result.content


class TestOpenApp:
    def test_spec(self):
        spec = OpenAppTool().spec
        assert spec.name == "open_app"
        assert spec.category == "system"
        assert not spec.requires_confirmation
        assert spec.parameters["required"] == ["name"]

    def test_unknown_app_fails_cleanly(self, monkeypatch):
        monkeypatch.setattr(app_control, "_visible_apps", lambda: {})
        result = OpenAppTool().execute(name="no-such-app-xyz")
        assert not result.success
        assert "no-such-app-xyz" in result.content

    def test_launches_the_matched_app(self, monkeypatch):
        launched: list[Path] = []
        apps = {"testapp": Path("/tmp/testapp.desktop")}
        monkeypatch.setattr(app_control, "_visible_apps", lambda: apps)
        monkeypatch.setattr(app_control, "_launch", lambda hit: launched.append(hit))
        result = OpenAppTool().execute(name="testapp")
        assert result.success
        assert launched == [Path("/tmp/testapp.desktop")]
        assert "Opened" in result.content

    def test_empty_name(self):
        result = OpenAppTool().execute(name="")
        assert not result.success

    def test_launch_failure_is_reported(self, monkeypatch):
        def _boom(_hit):
            raise OSError("no desktop")

        monkeypatch.setattr(
            app_control,
            "_visible_apps",
            lambda: {"testapp": Path("/tmp/testapp.desktop")},
        )
        monkeypatch.setattr(app_control, "_launch", _boom)
        result = OpenAppTool().execute(name="testapp")
        assert not result.success
        assert "Could not open" in result.content


class TestCloseApp:
    def test_spec_requires_confirmation(self):
        assert CloseAppTool().spec.requires_confirmation

    def test_missing_app_is_not_an_error(self, monkeypatch):
        monkeypatch.setattr(app_control, "_matching_processes", lambda key: iter([]))
        result = CloseAppTool().execute(name="nonexistent-app")
        assert result.success
        assert "not running" in result.content

    def test_empty_name(self):
        result = CloseAppTool().execute(name="")
        assert not result.success

    def test_terminates_matching_processes(self, monkeypatch):
        class FakeProc:
            def __init__(self, name):
                self.info = {"name": name}
                self.terminated = False

            def terminate(self):
                self.terminated = True

            def kill(self):
                raise AssertionError("should not need to kill")

        proc = FakeProc("testapp.exe")
        monkeypatch.setattr(
            app_control, "_matching_processes", lambda key: iter([proc])
        )

        import ultron.tools.app_control as mod

        monkeypatch.setattr(
            mod.psutil,
            "wait_procs",
            lambda procs, timeout=3.0: (set(procs), []),
        )

        result = CloseAppTool().execute(name="testapp")
        assert result.success
        assert proc.terminated
        assert "Closed" in result.content
        assert result.metadata["closed"] == ["testapp"]

    def test_protected_processes_are_never_matched(self, monkeypatch):
        class FakeProc:
            def __init__(self, name):
                self.info = {"name": name}

        fakes = [FakeProc(n) for n in ("python.exe", "explorer.exe", "testapp.exe")]
        monkeypatch.setattr(
            app_control.psutil, "process_iter", lambda attrs=None: iter(fakes)
        )

        matches = list(app_control._matching_processes("explorer"))
        assert matches == []  # the desktop itself is never closeable

        matches = list(app_control._matching_processes("testapp"))
        assert [p.info["name"] for p in matches] == ["testapp.exe"]
