"""Socket-only ADB client, game display lookup, and foreground window checks.

Every device command talks directly to the ADB server socket on 127.0.0.1:5037.
Never spawns the adb program per command (avoids console flashes and Windows socket
buffer exhaustion during long runs).
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from towerpilot import emulators, platforms

HOST = ("127.0.0.1", 5037)
DEFAULT_TIMEOUT = 15.0
GAME_PKG = "com.TechTreeGames.TheTower"

_OFFLINE_STALE_S = 30.0
_offline_since: dict[tuple[tuple[str, int], str], float] = {}
_START_LOCK = threading.Lock()
_RECOVER_LOCK = threading.Lock()  # one recovery at a time: the capture path and the startup check both recover
_START_BACKOFF_SEC = 30.0
_start_failed_until = 0.0


class AdbError(RuntimeError):
    """Error returned by the ADB server protocol."""


class AdbCommandUnconfirmed(AdbError):
    """The command's write to the local ADB server completed, then the exchange failed: the device may have run it."""


def _send(sock: socket.socket, payload: str) -> None:
    msg = payload.encode("utf-8")
    sock.sendall(b"%04x" % len(msg) + msg)


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    out = bytearray()
    while len(out) < count:
        chunk = sock.recv(count - len(out))
        if not chunk:
            raise AdbError(f"ADB connection closed after {len(out)}/{count} bytes")
        out.extend(chunk)
    return bytes(out)


def _status(sock: socket.socket, what: str) -> None:
    _check_status(sock, _recv_exact(sock, 4), what)


def _check_status(sock: socket.socket, resp: bytes, what: str) -> None:
    if resp == b"OKAY":
        return
    if resp == b"FAIL":
        size = int(_recv_exact(sock, 4), 16)
        reason = _recv_exact(sock, size).decode("utf-8", errors="replace")
        raise AdbError(f"{what}: {reason}")
    raise AdbError(f"{what}: unexpected status {resp!r}")


def _host_reply(payload: str, what: str, timeout: float = 10.0) -> str:
    with socket.create_connection(HOST, timeout=timeout) as sock:
        sock.settimeout(timeout)
        _send(sock, payload)
        _status(sock, what)
        size = int(_recv_exact(sock, 4), 16)
        return _recv_exact(sock, size).decode("utf-8", errors="replace")


def exec_out(
    serial: str, command: str, timeout: float = DEFAULT_TIMEOUT, *, on_output: Callable[[], None] | None = None
) -> bytes:
    """Run a binary-safe command on `serial` via the ADB server socket. `on_output` is called once, as the first output
    arrives.

    A failure once the command was written (no reply to it, or a failed output read) raises
    AdbCommandUnconfirmed: the command may have run on the device.
    """
    if not serial:
        raise ConnectionError("No ADB serial configured")
    with socket.create_connection(HOST, timeout=timeout) as sock:
        sock.settimeout(timeout)
        _send(sock, f"host:transport:{serial}")
        _status(sock, "transport")
        _send(sock, f"exec:{command}")
        try:
            resp = _recv_exact(sock, 4)
        except (OSError, AdbError) as exc:  # no reply: the command may have run (a FAIL reply below never ran)
            raise AdbCommandUnconfirmed(f"no reply after the command was sent: {exc}") from exc
        _check_status(sock, resp, "exec")
        _offline_since.pop((HOST, serial), None)
        chunks: list[bytes] = []
        try:
            while True:
                chunk = sock.recv(1 << 20)
                if not chunk:
                    break
                if on_output is not None and not chunks:
                    on_output()
                chunks.append(chunk)
        except OSError as exc:
            raise AdbCommandUnconfirmed(f"reading the output failed after the command was sent: {exc}") from exc
        return b"".join(chunks)


def stream_lines(
    serial: str, command: str, stop_event: threading.Event, *, timeout: float = DEFAULT_TIMEOUT, poll_sec: float = 1.0
) -> Iterator[str]:
    """Run a long-lived command on `serial` over the ADB server socket and yield its output line by line as it arrives,
    until it exits or `stop_event` is set (checked every `poll_sec` while the output is quiet). Closing the socket ends
    the command on the device."""
    if not serial:
        raise ConnectionError("No ADB serial configured")
    if stop_event.is_set():
        return
    with socket.create_connection(HOST, timeout=timeout) as sock:
        sock.settimeout(timeout)
        _send(sock, f"host:transport:{serial}")
        _status(sock, "transport")
        _send(sock, f"exec:{command}")
        _status(sock, "exec")
        _offline_since.pop((HOST, serial), None)
        sock.settimeout(poll_sec)
        pending = b""
        while not stop_event.is_set():
            try:
                chunk = sock.recv(1 << 16)
            except TimeoutError:
                continue
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                if stop_event.is_set():
                    return
                yield line.decode("utf-8", errors="replace").rstrip("\r")


def shell(serial: str, command: str, timeout: float = DEFAULT_TIMEOUT) -> bytes:
    """Run a shell command on `serial` over the ADB server socket."""
    return exec_out(serial, command, timeout=timeout)


def alive(serial: str, timeout: float = 4.0) -> bool:
    try:
        exec_out(serial, "true", timeout=timeout)
        return True
    except (OSError, AdbError):
        return False


def devices(timeout: float = 4.0) -> list[str]:
    reply = _host_reply("host:devices", "devices", timeout=timeout)
    return [line.split("\t")[0] for line in reply.splitlines() if line.endswith("\tdevice")]


def get_state(serial: str, timeout: float = 2.0, *, track: bool = True) -> str:
    """The transport state. `track=False` reads it without touching the offline timer recover() relies on."""
    if not serial:
        return "unconfigured"
    try:
        with socket.create_connection(HOST, timeout=timeout) as sock:
            sock.settimeout(timeout)
            _send(sock, f"host-serial:{serial}:get-state")
            _status(sock, "get-state")
            size = int(_recv_exact(sock, 4), 16)
            state = _recv_exact(sock, size).decode("utf-8", errors="replace").strip() or "unknown"
    except AdbError as exc:
        why = str(exc).lower()
        state = "unknown"
        for needle, mapped in (("not found", "missing"), ("offline", "offline"), ("unauthorized", "unauthorized")):
            if needle in why:
                state = mapped
                break
    except OSError:
        state = "no_server"

    if not track:
        return state
    key = (HOST, serial)
    if state == "offline":
        _offline_since.setdefault(key, time.monotonic())
    elif state in ("device", "missing", "no_server"):
        _offline_since.pop(key, None)
    return state


def reconnect(serial: str) -> bool:
    try:
        return "connected" in _host_reply(f"host:connect:{serial}", "connect").lower()
    except (OSError, AdbError):
        return False


def disconnect(serial: str) -> bool:
    try:
        _host_reply(f"host:disconnect:{serial}", "disconnect")
        return True
    except (OSError, AdbError):
        return False


def _server_refuses(timeout: float = 3.0) -> bool:
    """True when nothing listens on the ADB server port: the connect is refused or, on loopback, times out (Windows
    takes ~2 s to refuse a closed local port, longer than the probe; a live server accepts at once)."""
    try:
        socket.create_connection(HOST, timeout=timeout).close()
    except (ConnectionRefusedError, TimeoutError):
        return True
    except OSError:
        return False
    return False


def find_adb(adb_exe: str = "", install_dir: str = "") -> Path | None:
    """The adb program to start the server with: the configured one, an emulator's own, the Android SDK's, or PATH's."""
    host = platforms.current()
    candidates = [Path(adb_exe).expanduser()] if adb_exe else []
    candidates += emulators.adb_candidates(host.id, install_dir=install_dir, adb_exe=adb_exe)
    sdk_roots = [Path(root) for root in (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT")) if root]
    candidates += [root / "platform-tools" / host.adb_name for root in (*sdk_roots, *host.sdk_dirs())]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    on_path = shutil.which("adb")
    return Path(on_path) if on_path else None


def start_server(adb_exe: str = "", install_dir: str = "", timeout: float = 10.0) -> bool:
    """Serialized, backed-off hidden `adb start-server` when no daemon listens on 5037."""
    global _start_failed_until
    with _START_LOCK:
        now = time.monotonic()
        if now < _start_failed_until:
            return False
        if not _server_refuses(timeout=1.0):
            return True
        exe = find_adb(adb_exe, install_dir)
        if exe is None:
            _start_failed_until = time.monotonic() + _START_BACKOFF_SEC
            return False
        try:
            proc = subprocess.run(
                [str(exe), "start-server"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                **platforms.current().hidden_process_kwargs(),
            )
            ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if not ok:
            _start_failed_until = time.monotonic() + _START_BACKOFF_SEC
        else:
            _start_failed_until = 0.0
        return ok


def recover(
    serial: str,
    *,
    adb_exe: str = "",
    install_dir: str = "",
    attempts: int = 2,
    settle: float = 1.5,
    wait: bool = True,
) -> str:
    """Reconnect a dropped TCP emulator serial without killing the ADB server.

    Serialized: a caller that waited reads the transport only after the previous recovery finished, so it never
    disconnects a link another caller just restored. With `wait=False` a caller that finds a recovery in progress
    returns "recovering" at once (the capture path: its tick fails promptly and the next tick retries)."""
    if not _RECOVER_LOCK.acquire(blocking=wait):
        return "recovering"
    try:
        return _recover_locked(serial, adb_exe, install_dir, attempts, settle)
    finally:
        _RECOVER_LOCK.release()


def _recover_locked(serial: str, adb_exe: str, install_dir: str, attempts: int, settle: float) -> str:
    state = get_state(serial)
    if state == "no_server" and _server_refuses():
        if start_server(adb_exe, install_dir=install_dir):
            state = get_state(serial)
    if ":" not in serial:
        return state
    key = (HOST, serial)
    for _ in range(attempts):
        if state == "offline":
            now = time.monotonic()
            if now - _offline_since.get(key, now) >= _OFFLINE_STALE_S:
                disconnect(serial)
                _offline_since.pop(key, None)
        elif state != "missing":
            return state
        if reconnect(serial):
            deadline = time.monotonic() + settle
            state = get_state(serial)
            while state != "device" and time.monotonic() < deadline:
                time.sleep(0.2)
                state = get_state(serial)
        else:
            state = get_state(serial)
    return state


def resolve_game_display(serial: str, timeout: float = 8.0) -> tuple[str | None, int | None]:
    """(physical_display_id, logical_input_display) when the emulator draws apps on a secondary display, else
    (None, None): the default display."""

    def run(command: str) -> str:
        return shell(serial, command, timeout=timeout).decode("utf-8", errors="replace")

    return emulators.resolve_display(run)


# --- Foreground window evidence ------------------------------------------

_SYSTEM_DECOR_PREFIXES = ("StatusBar", "ScreenDecorOverlay", "DockedStackDivider")


def visible_windows(
    serial: str,
    timeout: float = 5.0,
    *,
    display_id: int | None = None,
) -> list[str]:
    """Return front-to-back visible window titles from `dumpsys window windows`.

    When `display_id` is given, only windows on that logical Android display are
    included; missing display metadata fails closed.
    """
    out = shell(serial, "dumpsys window windows", timeout=timeout).decode("utf-8", errors="replace")
    entries = list(re.finditer(r"Window #\d+ Window\{[0-9a-f]+ u\d+ ([^}]+)\}", out))
    visible: list[str] = []
    for idx, entry in enumerate(entries):
        title = entry.group(1)
        end = entries[idx + 1].start() if idx + 1 < len(entries) else len(out)
        block = out[entry.end():end]
        if display_id is not None:
            disp_match = re.search(r"\b(?:mDisplayId|displayId)=(\d+)\b", block)
            if disp_match is None:
                raise ValueError(f"window display id unavailable for {title}")
            if int(disp_match.group(1)) != display_id:
                continue
        # Stock Android keeps its navigation bar "on screen" in front of a full-screen app that hides it (Android
        # Emulator, API 34, 2026-12-23): isOnScreen=true, isVisible=false. One that shows covers the game's bottom row.
        if title.startswith("NavigationBar") and re.search(r"\bisVisible(?:\(\))?=false\b", block):
            continue
        flags = re.findall(r"\bis(?:OnScreen|Visible)(?:\(\))?=(true|false)\b", block)
        if not flags:
            raise ValueError(f"window visibility unavailable for {title}")
        if "true" in flags:
            visible.append(title)
    return visible


def foreground_blocker(wins: list[str], game_pkg: str = GAME_PKG) -> str | None:
    """Return None if `game_pkg` is unobstructed in front, else a short reason string."""
    if not wins:
        return "no_windows"
    if not any(w.startswith(game_pkg) for w in wins):
        return "game_not_on_screen"
    for win in wins:
        if win.startswith(game_pkg):
            return None
        if not win.startswith(_SYSTEM_DECOR_PREFIXES):
            return "covered_by:" + win.split("/")[0]
    return "game_not_on_screen"
