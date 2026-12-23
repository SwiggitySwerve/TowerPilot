"""MuMu Player 12 on Windows: where it is installed, its secondary game display, and its native renderer preview."""
from __future__ import annotations

import json
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from towerpilot import platforms
from towerpilot.emulators.base import CaptureError, Emulator, PreviewStream, PreviewUnavailable, Shell
from towerpilot.emulators.mumu_worker import find_mumu_dll, validate_dimensions

_START_TIMEOUT = 8.0
_MAX_MESSAGE = 16 * 1024
DEFAULT_DIRS = (
    Path(r"C:\Program Files\Netease\MuMuPlayer"),
    Path(r"C:\Program Files\Netease\MuMuPlayerGlobal-12.0"),
    Path(r"C:\Program Files\Netease\MuMu Player 12"),
)


def install_roots(install_dir: str = "", adb_exe: str = "") -> list[Path]:
    """Return ordered unique candidate MuMu installation directories."""
    roots: list[Path] = []
    if install_dir:
        roots.append(Path(install_dir).expanduser().resolve())
    if adb_exe:
        adb_path = Path(adb_exe).expanduser().resolve()
        if adb_path.name.lower() == "adb.exe" and adb_path.parent.name.lower() in {"nx_main", "shell"}:
            roots.append(adb_path.parent.parent)
    for candidate in DEFAULT_DIRS:
        if candidate.is_dir():
            roots.append(candidate)
    seen: set[Path] = set()
    unique: list[Path] = []
    for root in roots:
        if root not in seen:
            seen.add(root)
            unique.append(root)
    return unique


def _port(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("invalid port")
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError("invalid port")
    return port


def _main_ports(vm_dir: Path) -> set[int]:
    """The VM's own ADB port (16384, 16416, ...)."""
    cfg = vm_dir / "configs" / "vm_config.json"
    if not cfg.is_file():
        return set()
    data = json.loads(cfg.read_text(encoding="utf-8-sig"))
    return {_port(data["vm"]["nat"]["port_forward"]["adb"]["host_port"])}


def _vm_ports(vm_dir: Path) -> set[int]:
    """Every port that reaches the VM, with the ones it also forwards for older tools (5555, 7555)."""
    ports = _main_ports(vm_dir)
    nemu = vm_dir / f"{vm_dir.name}.nemu"
    if nemu.is_file():
        root = ET.parse(nemu).getroot()
        for node in root.iter():
            if node.tag.rsplit("}", 1)[-1] != "Forwarding":
                continue
            if node.get("name") not in {"ADB_PORT", "ADB_PORT_EX", "ADB_PORT_OLD"}:
                continue
            if node.get("hostip") not in {"127.0.0.1", "localhost"}:
                continue
            if node.get("guestport") != "5555" or node.get("proto") != "1":
                continue
            ports.add(_port(node.get("hostport")))
    return ports


def discover_mumu_target(
    serial: str,
    *,
    adb_exe: str = "",
    install_dir: str = "",
    index: int = -1,
) -> tuple[str, int]:
    """Resolve (install_dir, vm_index) matching `serial`'s loopback ADB port."""
    match = re.fullmatch(r"(?:127\.0\.0\.1|localhost):([0-9]+)", serial.strip())
    if match is None:
        raise PreviewUnavailable("MuMu native stream requires a loopback TCP serial")
    requested_port = _port(match[1])
    roots = install_roots(install_dir, adb_exe)
    if not roots:
        raise PreviewUnavailable("MuMu installation directory not found")

    last_error = "No matching MuMu installation found"
    for root in roots:
        try:
            find_mumu_dll(root)
            vms_dir = root / "vms"
            if not vms_dir.is_dir():
                raise ValueError(f"vms directory missing in {root}")
            matches: list[int] = []
            for vm in sorted(vms_dir.iterdir()):
                m = re.fullmatch(r"MuMuPlayer(?:Global)?-[0-9]+(?:\.[0-9]+)*-([0-9]+)", vm.name)
                if m is None or not vm.is_dir():
                    continue
                if requested_port in _vm_ports(vm):
                    matches.append(int(m[1]))
            if len(matches) != 1:
                raise ValueError(f"cannot uniquely match port {requested_port} under {root}")
            if index >= 0 and index != matches[0]:
                raise ValueError(f"configured mumu_index {index} != matched index {matches[0]}")
            return str(root), matches[0]
        except Exception as exc:
            last_error = str(exc)
    raise PreviewUnavailable(last_error)


def _recv_into(sock: socket.socket, buf: memoryview, deadline: float) -> None:
    offset = 0
    while offset < len(buf):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("MuMu helper deadline exceeded")
        sock.settimeout(remaining)
        n = sock.recv_into(buf[offset:])
        if n == 0:
            raise CaptureError("MuMu helper closed its connection")
        offset += n


def _recv_message(sock: socket.socket, deadline: float) -> dict[str, Any]:
    header = bytearray(4)
    _recv_into(sock, memoryview(header), deadline)
    size = struct.unpack("!I", header)[0]
    if size > _MAX_MESSAGE:
        raise CaptureError("MuMu helper returned oversized message")
    payload = bytearray(size)
    _recv_into(sock, memoryview(payload), deadline)
    msg = json.loads(payload)
    if not isinstance(msg, dict):
        raise CaptureError("MuMu helper returned invalid JSON message")
    return msg


def _terminate_tree(proc: subprocess.Popen) -> None:
    """Cleanly stop helper process and any venv child python processes."""
    try:
        parent = psutil.Process(proc.pid)
        family = parent.children(recursive=True) + [parent]
        for child in family:
            try:
                child.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(family, timeout=0.5)
        for child in alive:
            try:
                child.kill()
            except psutil.Error:
                pass
    except psutil.Error:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=0.5)
    except (OSError, subprocess.TimeoutExpired):
        pass


class MuMuStream:
    """On-demand BGR frames from an isolated MuMu renderer helper process."""

    backend = "mumu"

    def __init__(self, install_dir: str, index: int, package: str) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        deadline = time.monotonic() + _START_TIMEOUT
        token = secrets.token_hex(24)
        repo_root = str(Path(__file__).resolve().parents[2])
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                cmd = [
                    sys.executable,
                    "-m",
                    "towerpilot.emulators.mumu_worker",
                    str(listener.getsockname()[1]),
                    token,
                    install_dir,
                    str(index),
                    package,
                ]
                self._proc = subprocess.Popen(
                    cmd,
                    cwd=repo_root,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **platforms.current().hidden_process_kwargs(),
                )
                listener.settimeout(max(0.1, deadline - time.monotonic()))
                self._sock, _ = listener.accept()
                self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                hello = _recv_message(self._sock, deadline)
                if hello.get("token") != token:
                    raise PreviewUnavailable("MuMu helper auth failed")
                if "error" in hello:
                    raise PreviewUnavailable(f"MuMu helper init failed: {hello['error']}")
                self.width, self.height = validate_dimensions(hello.get("width"), hello.get("height"))
        except Exception as exc:
            self.close()
            if isinstance(exc, PreviewUnavailable):
                raise
            raise PreviewUnavailable(f"MuMu helper failed to start: {exc}") from exc

    def read(self, timeout: float = 2.0) -> np.ndarray:
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            raise CaptureError("MuMu stream busy")
        try:
            sock = self._sock
            if self._closed or sock is None:
                raise CaptureError("MuMu stream closed")
            sock.settimeout(max(0.1, deadline - time.monotonic()))
            sock.sendall(b"F")
            status = bytearray(1)
            _recv_into(sock, memoryview(status), deadline)
            if status == b"E":
                err = _recv_message(sock, deadline).get("error", "unknown")
                raise CaptureError(f"MuMu capture error: {err}")
            if status != b"F":
                raise CaptureError("MuMu helper returned bad frame header")
            frame = np.empty((self.height, self.width, 3), dtype=np.uint8)
            _recv_into(sock, memoryview(frame).cast("B"), deadline)
            return frame
        except Exception:
            self.close()
            raise
        finally:
            self._lock.release()

    def close(self) -> None:
        self._closed = True
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        proc, self._proc = self._proc, None
        if proc is not None:
            _terminate_tree(proc)


def parse_screens(surfaceflinger_text: str) -> list[tuple[str, int, str]]:
    """Return (physical_id, port, display_name) for each mumuscreen."""
    return [
        (did, int(port), name)
        for did, port, name in re.findall(
            r'Display (\d+) .*?port=(\d+).*?displayName="(mumuscreen\d+)"',
            surfaceflinger_text,
        )
    ]


def secondary_display(screens: list[tuple[str, int, str]]) -> str | None:
    for did, port, _name in screens:
        if port != 0:
            return did
    return None


def logical_display(dumpsys_display_text: str, physical_id: str) -> int | None:
    match = re.search(
        r"mDisplayId=(\d+)\s*\n\s*mPrimaryDisplayDevice=[^\n(]*\(local:" + re.escape(physical_id) + r"\)",
        dumpsys_display_text,
    )
    return int(match.group(1)) if match else None


class MuMu(Emulator):
    id = "mumu"
    label = "MuMu"
    platforms = ("win32",)
    has_preview = True

    def adb_candidates(self, *, install_dir: str = "", adb_exe: str = "") -> list[Path]:
        return [root / sub / "adb.exe" for root in install_roots(install_dir, adb_exe) for sub in ("nx_main", "shell")]

    def serials(self, *, install_dir: str = "") -> list[str]:
        ports: set[int] = set()
        for root in install_roots(install_dir):
            for vm in (root / "vms").glob("MuMuPlayer*"):
                try:
                    ports |= _main_ports(vm)
                except (OSError, ValueError, KeyError, TypeError, ET.ParseError):
                    continue  # a half-written or foreign VM folder names no port
        return [f"127.0.0.1:{port}" for port in sorted(ports)]

    def resolve_display(self, shell: Shell) -> tuple[str | None, int | None]:
        physical = secondary_display(parse_screens(shell("dumpsys SurfaceFlinger --display-id")))
        if physical is None:
            return None, None
        return physical, logical_display(shell("dumpsys display"), physical)

    def open_preview(self, serial: str, *, adb_exe: str, install_dir: str, index: int, package: str) -> PreviewStream:
        found_dir, found_index = discover_mumu_target(serial, adb_exe=adb_exe, install_dir=install_dir, index=index)
        return MuMuStream(found_dir, found_index, package)
