"""Find emulators, check one, and point Tower Pilot at it. Never taps.

    python -m towerpilot.emulators                 list the devices that answer
    python -m towerpilot.emulators check [SERIAL]  check one (default: the configured one)
    python -m towerpilot.emulators use SERIAL      check it, then save it to config.yaml
"""
from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from towerpilot import adb, capture, config, emulators, ocr_engines, platforms
from towerpilot.runtime.touch_watch import touch_devices

MIN_SDK = 32  # the game's own minSdkVersion (v30.0.2, read from the installed package 2026-12-23)
LAYOUT = (1080, 2560)  # the screen every region and detector is calibrated for

_PROP_RE = re.compile(r"^\[([^\]]+)\]: \[(.*)\]$", re.MULTILINE)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


def read_props(serial: str) -> dict[str, str]:
    return dict(_PROP_RE.findall(adb.exec_out(serial, "getprop", timeout=8.0).decode("utf-8", errors="replace").replace("\r", "")))


def label(serial: str, props: dict[str, str], install_dir: str = "") -> str:
    here = emulators.for_platform(platforms.current().id)
    for emulator in here:
        if emulator.owns(props) or serial in emulator.serials(install_dir=install_dir):
            return emulator.label
    return props.get("ro.product.model") or "Android device"


def find_devices(install_dir: str = "") -> list[str]:
    """Serials that answer now: what adb lists, after offering it the addresses the emulators here say they use."""
    for emulator in emulators.for_platform(platforms.current().id):
        for serial in emulator.serials(install_dir=install_dir):
            if adb.get_state(serial, track=False) != "device":
                adb.reconnect(serial)
    return adb.devices()


def _attempt(name: str, probe: Callable[[], tuple[bool, str]], *, required: bool = True) -> Check:
    try:
        ok, detail = probe()
    except Exception as exc:  # noqa: BLE001 - a check that cannot run has failed, and says why
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    return Check(name, ok, detail, required)


def check_device(serial: str) -> list[Check]:
    def android() -> tuple[bool, str]:
        sdk = int(read_props(serial).get("ro.build.version.sdk", "0"))
        return sdk >= MIN_SDK, f"API {sdk}" + ("" if sdk >= MIN_SDK else f"; the game needs API {MIN_SDK} (Android 12L) or newer")

    def screen() -> tuple[bool, str]:
        cfg = config.validate_config({"adb": {"serial": serial}, "stream": {"backend": "adb"}})
        height, width = capture.FrameSource(cfg).grab_adb().shape[:2]
        ok = (width, height) == LAYOUT
        return ok, f"{width}x{height}" + ("" if ok else f"; set the emulator to {LAYOUT[0]}x{LAYOUT[1]} portrait")

    def touches() -> tuple[bool, str]:
        found = touch_devices(adb.exec_out(serial, "getevent -pl", timeout=10.0).decode("utf-8", errors="replace"))
        if found:
            return True, f"{len(found)} touchscreen device(s)"
        return False, "no touchscreen device: Tower Pilot could not see you playing and would tap over you"

    def windows() -> tuple[bool, str]:
        _physical, logical = adb.resolve_game_display(serial)
        shown = adb.visible_windows(serial, display_id=logical)
        return bool(shown), f"{len(shown)} visible" if shown else "no visible window could be read"

    def game() -> tuple[bool, str]:
        found = adb.exec_out(serial, f"pm path {adb.GAME_PKG}", timeout=8.0).startswith(b"package:")
        return found, "installed" if found else "not installed: get The Tower from the Play Store in the emulator"

    def text() -> tuple[bool, str]:
        return True, ocr_engines.select().id

    return [
        _attempt("Android version", android),
        _attempt("Screen", screen),
        _attempt("Your touches", touches),
        _attempt("Window list", windows),
        _attempt("Text recognition", text),
        _attempt("The Tower", game, required=False),
    ]


def save_device(serial: str, path: Path | None = None) -> None:
    """Point config.yaml at `serial`. The native preview is only asked for on an emulator that has one: another
    emulator's port can equal one MuMu also forwards."""
    path = path or config.CONFIG_PATH
    cfg = config.load_config(path)
    install_dir = cfg["stream"]["mumu_install_dir"]
    native = any(emulator.has_preview and serial in emulator.serials(install_dir=install_dir)
                 for emulator in emulators.for_platform(platforms.current().id))
    cfg["adb"]["serial"] = serial
    cfg["stream"]["backend"] = "auto" if native else "adb"
    config.save_config(cfg, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m towerpilot.emulators", description="Find and check emulators")
    parser.add_argument("action", nargs="?", choices=("list", "check", "use"), default="list")
    parser.add_argument("serial", nargs="?", default="")
    args = parser.parse_args(argv)
    if args.action == "use" and not args.serial:
        parser.error("use needs a serial from the list")

    cfg = config.load_config()
    install_dir = cfg["stream"]["mumu_install_dir"]
    if not adb.start_server(cfg["adb"]["exe"], install_dir=install_dir):
        print("No adb server runs and no adb program was found. Install the Android SDK platform-tools, or set adb.exe "
              "in config.yaml.")
        return 1

    if args.action == "list":
        found = find_devices(install_dir)
        for serial in found:
            mark = "*" if serial == cfg["adb"]["serial"] else " "
            print(f"{mark} {serial:<24} {label(serial, read_props(serial), install_dir)}")
        print("* = configured" if found else "No device answers. Start the emulator and turn on ADB in its settings.")
        return 0 if found else 1

    serial = args.serial or cfg["adb"]["serial"]
    if adb.get_state(serial, track=False) != "device":
        adb.reconnect(serial)
    checks = check_device(serial)
    for check in checks:
        print(f"{'ok  ' if check.ok else 'FAIL' if check.required else 'note'} {check.name}: {check.detail}")
    ready = all(check.ok for check in checks if check.required)
    if args.action == "check" or not ready:
        if args.action == "use":
            print("Not saved: fix the failed checks first.")
        return 0 if ready else 1

    from towerpilot import tray

    if tray.serving(tray.parse_args([]).port):
        print("Not saved: Tower Pilot is running and would overwrite it. Quit it, then run this again.")
        return 1
    save_device(serial)
    print(f"Saved {serial} to config.yaml.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
