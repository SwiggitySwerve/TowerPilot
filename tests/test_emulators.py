"""The emulator hooks and the find / check / use command, on scripted devices."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from towerpilot import adb, capture, config, emulators
from towerpilot.emulators import __main__ as cli
from towerpilot.emulators import mumu
from towerpilot.emulators.bluestacks import BlueStacks
from towerpilot.schema.config import VALID_BACKENDS

GAME = f"{adb.GAME_PKG}/com.unity3d.player.UnityPlayerActivity"


def _window(index: int, title: str, on_screen: bool, visible: bool) -> str:
    return (
        f"  Window #{index} Window{{{index:07x} u0 {title}}}:\n    mDisplayId=0 rootTaskId=1\n"
        f"    mForceSeamlesslyRotate=false seamlesslyRotate: pending=null    isOnScreen={str(on_screen).lower()}\n"
        f"    isVisible={str(visible).lower()}\n"
    )


def _stock_android(nav_bar_visible: bool) -> bytes:
    """`dumpsys window windows` as the Android Emulator (API 34) printed it on Linux, 2026-12-23."""
    return "".join([
        _window(0, "ScreenDecorOverlayBottom", True, True),
        _window(1, "ScreenDecorOverlay", True, True),
        _window(2, "NavigationBar0", True, nav_bar_visible),
        _window(3, "NotificationShade", False, False),
        _window(4, "StatusBar", True, nav_bar_visible),
        _window(5, GAME, True, True),
    ]).encode()


def test_a_hidden_navigation_bar_does_not_cover_the_game(monkeypatch):
    monkeypatch.setattr(adb, "shell", lambda *_a, **_kw: _stock_android(nav_bar_visible=False))
    assert adb.foreground_blocker(adb.visible_windows("emulator-5554")) is None


def test_a_navigation_bar_that_shows_still_blocks_taps(monkeypatch):
    monkeypatch.setattr(adb, "shell", lambda *_a, **_kw: _stock_android(nav_bar_visible=True))
    assert adb.foreground_blocker(adb.visible_windows("emulator-5554")) == "covered_by:NavigationBar0"


def test_plain_android_uses_the_default_display():
    reply = 'Display 4619827259835644672 (HWC display 0): port=0 pnpId=GGL displayName="EMU_display_0"\n'
    assert emulators.resolve_display(lambda _cmd: reply) == (None, None)


def test_a_mumu_secondary_display_is_still_found_and_an_unpaired_one_still_refused():
    replies = {
        "dumpsys SurfaceFlinger --display-id": 'Display 77 (HWC display 1): port=1 pnpId=NTE displayName="mumuscreen1"\n',
        "dumpsys display": "  mDisplayId=2\n  mPrimaryDisplayDevice=X(local:77)\n",
    }
    assert emulators.resolve_display(replies.__getitem__) == ("77", 2)
    assert emulators.resolve_display({**replies, "dumpsys display": ""}.__getitem__) == ("77", None)


def test_every_native_preview_is_a_stream_backend():
    assert VALID_BACKENDS == ("auto", "mumu", "adb")
    with pytest.raises(emulators.PreviewUnavailable):
        emulators.open_preview("adb", "emulator-5554")


def test_the_stream_falls_back_to_adb_without_a_native_preview(monkeypatch):
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    source = capture.FrameSource(config.validate_config({"adb": {"serial": "emulator-5554"}}))
    monkeypatch.setattr(source, "grab_adb", lambda: frame)
    assert source.read_frame()[1] == "adb"


def test_bluestacks_ports_come_from_its_config(monkeypatch, tmp_path: Path):
    conf = tmp_path / "BlueStacks_nxt" / "bluestacks.conf"
    conf.parent.mkdir()
    conf.write_text(
        'bst.instance.Tiramisu64.adb_port="5555"\nbst.instance.Tiramisu64.status.adb_port="5565"\n'
        'bst.instance.Tiramisu64_1.status.adb_port="5575"\n', encoding="utf-8")
    monkeypatch.setenv("ProgramData", str(tmp_path))
    assert BlueStacks().serials() == ["127.0.0.1:5565", "127.0.0.1:5575"]
    monkeypatch.setenv("ProgramData", str(tmp_path / "missing"))
    assert BlueStacks().serials() == []


def test_mumu_serials_name_only_each_vms_own_port(monkeypatch, tmp_path: Path):
    vm = tmp_path / "vms" / "MuMuPlayer-12.0-0"
    (vm / "configs").mkdir(parents=True)
    (vm / "configs" / "vm_config.json").write_text(
        json.dumps({"vm": {"nat": {"port_forward": {"adb": {"host_port": "16384"}}}}}), encoding="utf-8")
    (vm / f"{vm.name}.nemu").write_text(
        '<r><Forwarding name="ADB_PORT_OLD" proto="1" hostip="127.0.0.1" hostport="5555" guestport="5555"/></r>',
        encoding="utf-8")
    monkeypatch.setattr(mumu, "DEFAULT_DIRS", ())
    assert mumu.MuMu().serials() == []
    assert mumu.MuMu().serials(install_dir=str(tmp_path)) == ["127.0.0.1:16384"]  # a custom install folder
    assert mumu._vm_ports(vm) == {16384, 5555}


# --- python -m towerpilot.emulators -------------------------------------------------------------------------------


@pytest.fixture
def device(monkeypatch, tmp_path: Path):
    """A healthy Android Emulator; a test changes what it answers."""
    answers = {
        "getprop": b"[ro.build.version.sdk]: [34]\r\n[ro.hardware]: [ranchu]\r\n",
        "getevent -pl": b'add device 1: /dev/input/event2\n  name: "virtio"\n    ABS_MT_POSITION_X : value 0\n',
        "dumpsys window windows": _stock_android(nav_bar_visible=False),
        f"pm path {adb.GAME_PKG}": b"package:/data/app/base.apk\n",
        "size": (1080, 2560),
    }
    monkeypatch.setattr(adb, "exec_out", lambda _serial, command, timeout=0, **_kw: answers.get(command, b""))
    monkeypatch.setattr(adb, "start_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(adb, "get_state", lambda *_a, **_kw: "device")
    monkeypatch.setattr(adb, "devices", lambda: ["emulator-5554"])
    monkeypatch.setattr(capture.FrameSource, "grab_adb",
                        lambda self: np.zeros((answers["size"][1], answers["size"][0], 3), dtype=np.uint8))
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(config, "load_config", lambda path=tmp_path / "config.yaml", _load=config.load_config: _load(
        path, legacy_path=tmp_path / "none.yaml"))
    monkeypatch.setattr("towerpilot.tray.serving", lambda *_a, **_kw: False)
    monkeypatch.setattr(cli.ocr_engines, "select", lambda: type("E", (), {"id": "test"})())
    return answers


def test_list_names_the_emulator(device, capsys):
    assert cli.main(["list"]) == 0
    assert "emulator-5554" in (out := capsys.readouterr().out) and "Android Emulator" in out


def test_use_saves_a_checked_device_with_the_adb_stream(device, tmp_path: Path):
    assert cli.main(["use", "emulator-5554"]) == 0
    saved = config.load_config(tmp_path / "config.yaml")
    assert saved["adb"]["serial"] == "emulator-5554" and saved["stream"]["backend"] == "adb"


@pytest.mark.parametrize(("command", "answer", "said"), [
    ("getprop", b"[ro.build.version.sdk]: [28]\n", "the game needs API 32"),
    ("getevent -pl", b"add device 1: /dev/input/event0\n", "could not see you playing"),
    ("size", (1080, 1920), "set the emulator to 1080x2560"),
])
def test_use_refuses_a_device_tower_pilot_cannot_play_on(device, capsys, tmp_path: Path, command, answer, said):
    device[command] = answer
    assert cli.main(["use", "emulator-5554"]) == 1
    assert said in capsys.readouterr().out
    assert config.load_config(tmp_path / "config.yaml")["adb"]["serial"] != "emulator-5554"


def test_use_does_not_save_under_a_running_tower_pilot(device, capsys, monkeypatch, tmp_path: Path):
    monkeypatch.setattr("towerpilot.tray.serving", lambda *_a, **_kw: True)
    assert cli.main(["use", "emulator-5554"]) == 1
    assert "running" in capsys.readouterr().out


def test_a_missing_game_is_a_note_not_a_refusal(device, capsys):
    device[f"pm path {adb.GAME_PKG}"] = b""
    assert cli.main(["check", "emulator-5554"]) == 0
    assert "note The Tower: not installed" in capsys.readouterr().out
