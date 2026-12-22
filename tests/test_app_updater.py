"""The game updater (towerpilot/app_updater.py) on a scripted device: never a real ADB socket."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.test_nav import SpyFrames, _point_in_rect, _read_events, _tick_now, _update_popup_collector
from towerpilot import adb, app_updater, screens
from towerpilot.app_updater import STORE_PKG, AppUpdater, update_button
from towerpilot.input import TapRefused

_REAL_START = AppUpdater.start  # tests/conftest.py stubs it for every other test
_SHAPE = (2560, 1080, 3)
_UPDATE_RECT = (560, 700, 460, 108)


def _node(text: str = "", *, desc: str = "", rect=(0, 0, 1080, 2560), clickable: bool = False, enabled: bool = True,
          pkg: str = STORE_PKG, inner: str = "") -> str:
    x, y, w, h = rect
    return (
        f'<node text="{text}" content-desc="{desc}" package="{pkg}" clickable="{str(clickable).lower()}" '
        f'enabled="{str(enabled).lower()}" bounds="[{x},{y}][{x + w},{y + h}]">{inner}</node>'
    )


def _page(*buttons: str, title: str = "The Tower - Idle Tower Defense") -> str:
    body = _node(title, rect=(200, 300, 800, 90)) + "".join(buttons)
    return f"<?xml version='1.0'?><hierarchy rotation=\"0\">{_node(inner=body)}</hierarchy>\nUI hierchary dumped to: /dev/tty"


_UPDATE = _node(desc="Update", rect=_UPDATE_RECT, clickable=True, inner=_node("Update", rect=(700, 730, 160, 50)))
_UNINSTALL = _node("Uninstall", rect=(60, 700, 460, 108), clickable=True)


def test_the_update_button_is_read_from_the_games_page():
    button = update_button(_page(_UNINSTALL, _UPDATE), _SHAPE)
    assert button is not None and button.rect == _UPDATE_RECT


@pytest.mark.parametrize(
    "dump",
    [
        "",
        "ERROR: could not get idle state.",
        "<hierarchy><node></hierarchy>",
        _page(_UNINSTALL, _node("Open", rect=_UPDATE_RECT, clickable=True)),  # nothing to update
        _page(_UPDATE, title="Another Game"),
        _page(_UPDATE, _node("Update", rect=(560, 1500, 460, 108), clickable=True)),  # two of them
        _page(_node("Update", rect=_UPDATE_RECT, clickable=True, enabled=False)),
        _page(_node("Update", rect=_UPDATE_RECT)),  # a label, not a button
        _page(_node(rect=_UPDATE_RECT, clickable=True, inner=_node("Update") + _node("$4.99"))),
        _page(_node("Install", rect=_UPDATE_RECT, clickable=True)),
        _page(_node("Update", rect=(900, 700, 460, 108), clickable=True)),  # off the screen
        _page(_UPDATE, _node("Allow", pkg="com.android.permissioncontroller")),
    ],
)
def test_no_other_page_has_an_update_button(dump):
    assert update_button(dump, _SHAPE) is None


class Device:
    """The emulator: which app is in front, the installed version, and what each command does to them."""

    def __init__(self, *, page: str = _page(_UNINSTALL, _UPDATE), installs: bool = True) -> None:
        self.front, self.version, self.page, self.installs = adb.GAME_PKG, 1330, page, installs
        self.commands: list[str] = []

    def exec_out(self, _serial: str, command: str, timeout: float = 0.0) -> bytes:
        self.commands.append(command)
        if command.startswith("dumpsys package"):
            return f"versionCode={self.version} minSdk=32".encode()
        if command.startswith("uiautomator"):
            return self.page.encode()
        if command.startswith("am start"):
            self.front = STORE_PKG
        elif command.startswith("monkey"):
            self.front = adb.GAME_PKG
        else:
            raise AssertionError(command)
        return b""

    def windows(self, *_a: Any, **_kw: Any) -> list[str]:
        return ["StatusBar", f"{self.front}/Activity"]

    def tapped(self, rec: dict[str, Any]) -> None:
        assert self.front == STORE_PKG and _point_in_rect(rec["x"], rec["y"], _UPDATE_RECT), rec
        if self.installs:
            self.version += 10
            self.front = "launcher"  # Android closes the game to replace it


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(app_updater.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def wire(monkeypatch):
    """A collector with the UPDATE AVAILABLE dialog over Home, on the scripted device."""
    monkeypatch.setattr(AppUpdater, "start", _REAL_START)

    def build(tmp_path: Path, device: Device, *, flow_on: bool = True):
        sim = {"screen": "update"}
        collector, tapper, toasts, log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=True, flow_on=flow_on)
        monkeypatch.setattr(adb, "exec_out", device.exec_out)
        monkeypatch.setattr(adb, "visible_windows", device.windows)
        close_popup = tapper._on_tap

        def on_tap(rec):
            if rec["reason"] == "app_update:update":
                device.tapped(rec)
                sim["screen"] = "home" if device.installs else "update"
            else:
                assert device.front == adb.GAME_PKG, rec
                close_popup(rec)

        tapper._on_tap = on_tap
        return collector, tapper, toasts, log_path, sim

    return build


def _run(collector, ticks: int = 12) -> None:
    for _ in range(ticks):
        collector._updater._next_step_at = 0.0
        _tick_now(collector)


def test_the_update_dialog_over_home_updates_the_game_and_comes_back(tmp_path, wire):
    device = Device()
    collector, tapper, toasts, log_path, sim = wire(tmp_path, device)
    _run(collector)
    assert [c["reason"] for c in tapper.calls] == ["app_update:update"]
    assert device.version == 1340 and device.front == adb.GAME_PKG
    assert sum(c.startswith("am start") for c in device.commands) == 1
    assert not collector._updater.owns_screen() and collector.navigator.current_screen == "home" and toasts == []
    events = _read_events(log_path)
    assert events.count("app_update_started") == events.count("app_updated") == 1


def test_an_update_the_store_does_not_offer_falls_back_to_the_x(tmp_path, wire, monkeypatch):
    monkeypatch.setitem(app_updater._PHASE_SEC, "finding", 0.0)
    device = Device(page=_page(_UNINSTALL, _node("Open", rect=_UPDATE_RECT, clickable=True)))
    collector, tapper, toasts, log_path, sim = wire(tmp_path, device)
    _run(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert sim["screen"] == "home" and device.front == adb.GAME_PKG
    assert len(toasts) == 1 and "no Update button" in toasts[0]
    sim["screen"] = "update"  # the dialog is back after the next run: no second try yet
    _run(collector, 4)
    assert sum(c.startswith("am start") for c in device.commands) == 1


def test_an_install_that_never_finishes_brings_the_game_back(tmp_path, wire, monkeypatch):
    monkeypatch.setitem(app_updater._PHASE_SEC, "installing", 0.0)
    device = Device(installs=False)
    collector, tapper, toasts, _log, _sim = wire(tmp_path, device)
    _run(collector)
    assert [c["reason"] for c in tapper.calls] == ["app_update:update", "run_flow:update_available_close"]
    assert device.front == adb.GAME_PKG and len(toasts) == 1
    device.version, device.front = 1340, "launcher"  # the download lands later and Android closes the game
    _run(collector, 3)
    assert device.front == adb.GAME_PKG and not collector._updater.owns_screen()
    assert len(tapper.calls) == 2 and len(toasts) == 1


@pytest.mark.parametrize("home_button", ["RESUME BATTLE", ""])
def test_a_saved_run_behind_the_dialog_is_never_updated_over(tmp_path, wire, monkeypatch, home_button):
    device = Device()
    collector, tapper, _toasts, _log, _sim = wire(tmp_path, device)
    real = screens.identify

    def identify(frame):
        scr = real(frame)
        return screens.Screen(scr.name, {**scr.facts, "home_button": home_button}, scr.targets) if scr.name == "update_available" else scr

    monkeypatch.setattr(screens, "identify", identify)
    _run(collector, 6)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert not any(c.startswith("am start") for c in device.commands)


def test_a_game_on_a_second_display_is_not_updated(tmp_path, wire):
    device = Device()
    collector, _tapper, _toasts, _log, _sim = wire(tmp_path, device)
    collector._frames.input_display = 2
    _run(collector, 4)
    assert not any(c.startswith("am start") for c in device.commands)


def test_an_unconfirmed_update_tap_is_never_repeated(tmp_path, wire):
    device = Device()
    collector, tapper, _toasts, log_path, _sim = wire(tmp_path, device)
    landed = tapper._on_tap

    def on_tap(rec):
        landed(rec)
        raise TapRefused("no reply", sent=True)

    tapper._on_tap = on_tap
    _run(collector, 4)
    assert [c["reason"] for c in tapper.calls] == ["app_update:update"] and "app_updated" in _read_events(log_path)


def test_run_flow_off_only_closes_the_dialog(tmp_path, wire):
    device = Device()
    collector, tapper, _toasts, _log, _sim = wire(tmp_path, device, flow_on=False)
    _run(collector, 6)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert not any(c.startswith("am start") for c in device.commands)


def test_a_dialog_gone_from_the_fresh_frame_starts_nothing(tmp_path, wire, monkeypatch):
    device = Device()
    collector, _tapper, _toasts, _log, sim = wire(tmp_path, device)
    preview = screens.identify(None)
    sim["screen"] = "home"  # the preview still showed the dialog; the fresh frame does not
    reads = iter([preview])
    real = screens.identify
    monkeypatch.setattr(screens, "identify", lambda f: next(reads, None) or real(f))
    _tick_now(collector)
    assert not collector._updater.owns_screen() and not any(c.startswith("am start") for c in device.commands)


def test_a_touch_ends_the_update_with_no_further_input(tmp_path, wire):
    device = Device()
    collector, tapper, _toasts, log_path, _sim = wire(tmp_path, device)
    _tick_now(collector)
    assert collector._updater.owns_screen() and device.front == STORE_PKG
    collector._touch_watch.last_touch_at = app_updater.time.monotonic() + 1.0
    before = len(device.commands)
    _run(collector, 3)
    assert not collector._updater.owns_screen() and tapper.calls == []
    assert not any(c.startswith(("am start", "monkey")) for c in device.commands[before:])
    assert "app_update_cancelled" in _read_events(log_path)


def test_a_lost_reply_to_the_version_read_opens_nothing(monkeypatch, clock):
    def lost(*_a, **_kw):
        raise adb.AdbCommandUnconfirmed("no reply")

    monkeypatch.setattr(adb, "exec_out", lost)
    updater = AppUpdater(serial=lambda: "x", grab_frame=lambda: (SpyFrames().frame, None), tap=lambda *_a, **_kw: None,
                         log=lambda *_a, **_kw: None, notify=lambda *_a: None, halted=lambda: False)
    assert not _REAL_START(updater, lambda: True) and not updater.owns_screen()


def test_the_dialogs_play_store_button_is_still_no_target():
    target = screens.Target("close", screens.REF_UPDATE_AVAILABLE_BUTTON, "X", ("home",))
    assert not screens.validate_target("update_available", target)
