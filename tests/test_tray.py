"""Offline unit tests for towerpilot.tray (no real tray, browser, or network)."""
from __future__ import annotations

import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from towerpilot import icon, tray

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="fakes an msvcrt error")


@pytest.fixture(autouse=True)
def _isolated_instance_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(tray, "LOCK_DIR", tmp_path)
    yield
    if tray._INSTANCE_LOCK is not None:
        tray._INSTANCE_LOCK.close()
        tray._INSTANCE_LOCK = None


class FakeCollector:
    def __init__(self, running: bool = False) -> None:
        self.running = running
        self.starts = 0
        self.stops = 0

    def start(self) -> bool:
        self.starts += 1
        if self.running:
            return False
        self.running = True
        return True

    def stop(self) -> bool:
        self.stops += 1
        if not self.running:
            return False
        self.running = False
        return True


class FakeFrames:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class FakeApp:
    def __init__(self, *, with_shutdown: bool = True) -> None:
        self.collector = FakeCollector()
        self.frames = FakeFrames()
        self.shutdown_calls = 0
        self.run_calls: list[dict[str, Any]] = []
        ext: dict[str, Any] = {
            "collector": self.collector,
            "frames": self.frames,
        }
        if with_shutdown:
            ext["shutdown"] = self._shutdown
        self.extensions = {"towerpilot": ext}

    def _shutdown(self) -> None:
        self.shutdown_calls += 1
        self.collector.stop()
        self.frames.close()

    def run(self, **kwargs: Any) -> None:
        self.run_calls.append(kwargs)


class FakeMenuItem:
    def __init__(
        self,
        text: str,
        action: Any,
        *,
        checked: Any = None,
        default: bool = False,
    ) -> None:
        self.text = text
        self.action = action
        self.checked = checked
        self.default = default


class FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items: Any) -> None:
        self.items = list(items)


class FakeIcon:
    def __init__(self, name: str, icon: Any, title: str, menu: FakeMenu) -> None:
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.stopped = 0
        self.menu_updates = 0
        self.ran = False

    def update_menu(self) -> None:
        self.menu_updates += 1

    def stop(self) -> None:
        self.stopped += 1

    def run(self) -> None:
        self.ran = True


def _install_fake_pystray(monkeypatch) -> types.ModuleType:
    mod = types.ModuleType("pystray")
    mod.MenuItem = FakeMenuItem  # type: ignore[attr-defined]
    mod.Menu = FakeMenu  # type: ignore[attr-defined]
    mod.Icon = FakeIcon  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pystray", mod)
    return mod


def test_icon_image_generates_in_memory_rgba(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(icon, "CUSTOM_ICON_PATH", tmp_path / "missing.png")
    img = tray.icon_image()
    assert isinstance(img, Image.Image)
    assert img.mode == "RGBA"
    assert img.size == (64, 64)
    # Drawn pixels exist (non-empty alpha channel)
    assert img.getbbox() is not None
    # Image-free rule: nothing written to disk
    assert list(tmp_path.iterdir()) == []

    small = tray.icon_image(size=32)
    assert small.mode == "RGBA"
    assert small.size == (32, 32)


def test_the_drawn_icon_is_a_white_tower_on_an_orange_tile(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(icon, "CUSTOM_ICON_PATH", tmp_path / "missing.png")
    img = tray.icon_image(64)
    tile = img.getpixel((6, 32))
    assert tile[0] > 200 and 90 < tile[1] < 160 and tile[2] < 80 and tile[3] == 255  # orange edge
    assert img.getpixel((32, 30)) == (255, 255, 255, 255)  # tower body
    assert img.getpixel((20, 13)) == (255, 255, 255, 255)  # a merlon
    assert img.getpixel((26, 13))[2] < 80  # the gap between merlons shows the tile


def test_a_local_icon_file_replaces_the_drawn_icon(tmp_path: Path, monkeypatch):
    custom = tmp_path / "tray_icon.png"
    Image.new("RGB", (256, 256), (10, 200, 30)).save(custom)
    monkeypatch.setattr(icon, "CUSTOM_ICON_PATH", custom)
    img = tray.icon_image(32)
    assert img.mode == "RGBA" and img.size == (32, 32)
    assert img.getpixel((16, 16)) == (10, 200, 30, 255)


def test_an_unreadable_icon_file_falls_back_to_the_drawn_icon(tmp_path: Path, monkeypatch):
    bad = tmp_path / "tray_icon.png"
    bad.write_bytes(b"not an image")
    monkeypatch.setattr(icon, "CUSTOM_ICON_PATH", bad)
    assert tray.icon_image(64).getpixel((32, 30)) == (255, 255, 255, 255)


def test_redirect_output_noop_when_interactive(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TOWER_PILOT_WINDOWLESS", raising=False)
    log_path = tmp_path / "logs" / "launcher.log"
    orig_out, orig_err = sys.stdout, sys.stderr

    stream = tray.redirect_output(force=False, log_path=log_path)
    assert stream is None
    assert sys.stdout is orig_out
    assert sys.stderr is orig_err
    assert not log_path.exists()


def test_redirect_output_windowless_env_writes_log(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TOWER_PILOT_WINDOWLESS", "1")
    log_path = tmp_path / "logs" / "launcher.log"
    orig_out, orig_err = sys.stdout, sys.stderr

    stream = tray.redirect_output(force=False, log_path=log_path)
    try:
        assert stream is not None
        assert sys.stdout is stream
        assert sys.stderr is stream
        print("hello tray log")
    finally:
        sys.stdout = orig_out
        sys.stderr = orig_err
        if stream is not None:
            stream.close()

    text = log_path.read_text(encoding="utf-8")
    assert "launcher start" in text
    assert "hello tray log" in text


def test_redirect_output_when_stdout_missing(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TOWER_PILOT_WINDOWLESS", raising=False)
    monkeypatch.setattr(sys, "stdout", None)
    log_path = tmp_path / "logs" / "launcher.log"

    stream = tray.redirect_output(force=False, log_path=log_path)
    try:
        assert stream is not None
        assert sys.stdout is stream
        assert sys.stderr is stream
    finally:
        if stream is not None:
            stream.close()

    assert log_path.exists()
    assert "launcher start" in log_path.read_text(encoding="utf-8")


def test_serving_probes_api_status(monkeypatch):
    seen_urls: list[str] = []

    class DummyResp:
        def __init__(self, status: int) -> None:
            self.status = status

        def __enter__(self) -> "DummyResp":
            return self

        def __exit__(self, *exc: Any) -> bool:
            return False

    def fake_urlopen(url: str, timeout: float = 1.0) -> DummyResp:
        seen_urls.append(url)
        return DummyResp(200)

    monkeypatch.setattr(tray.urllib.request, "urlopen", fake_urlopen)
    assert tray.serving(8620) is True
    # The lock-free health endpoint: /api/status waits on a hung first tick, which would hide the tray from its watchdog
    assert seen_urls == ["http://127.0.0.1:8620/api/health"]

    monkeypatch.setattr(
        tray.urllib.request,
        "urlopen",
        lambda url, timeout=1.0: DummyResp(503),
    )
    assert tray.serving(8620) is False

    def fail_urlopen(url: str, timeout: float = 1.0) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr(tray.urllib.request, "urlopen", fail_urlopen)
    assert tray.serving(8620) is False


def test_main_single_instance_opens_browser_and_exits(monkeypatch):
    opened: list[str] = []
    factory_called = False

    monkeypatch.setattr(tray, "redirect_output", lambda force=False: None)
    monkeypatch.setattr(tray, "serving", lambda port, host=tray.DEFAULT_HOST, timeout=1.0: True)
    monkeypatch.setattr(tray.webbrowser, "open", lambda url: opened.append(url) or True)

    def _boom() -> Any:
        nonlocal factory_called
        factory_called = True
        raise AssertionError("should not start second Flask instance")

    rc = tray.main(["--port", "8777"], app_factory=_boom)
    assert rc == 0
    assert opened == ["http://127.0.0.1:8777/"]
    assert factory_called is False


def test_main_single_instance_background_is_silent(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(tray, "redirect_output", lambda force=False: None)
    monkeypatch.setattr(tray, "serving", lambda port, host=tray.DEFAULT_HOST, timeout=1.0: True)
    monkeypatch.setattr(tray.webbrowser, "open", lambda url: opened.append(url) or True)

    rc = tray.main(["--port", "8777", "--background"], app_factory=lambda: (_ for _ in ()).throw(AssertionError()))
    assert rc == 0
    assert opened == []


def test_second_launch_during_first_startup_starts_no_second_collector(monkeypatch):
    # The scheduled task can fire while a restarted tray is still building its app, so the
    # HTTP probe sees nothing; on Windows the second bind on the port also succeeds.
    monkeypatch.setattr(tray, "redirect_output", lambda force=False: None)
    monkeypatch.setattr(tray, "serving", lambda port, host=tray.DEFAULT_HOST, timeout=1.0: False)
    monkeypatch.setattr(tray, "wait_until_ready", lambda port, **kw: True)
    second_apps: list[FakeApp] = []
    second_rc: list[int] = []

    def second_factory() -> FakeApp:
        second_apps.append(FakeApp())
        return second_apps[-1]

    def first_factory() -> FakeApp:
        second_rc.append(tray.main(["--port", "8655", "--background"], app_factory=second_factory, tray_runner=lambda a, **kw: 0))
        return FakeApp()

    rc = tray.main(["--port", "8655", "--background"], app_factory=first_factory, tray_runner=lambda a, **kw: 0)
    assert rc == 0
    assert second_rc == [0]
    assert second_apps == []


@windows_only
def test_instance_lock_io_error_is_not_mistaken_for_another_tray(monkeypatch):
    import errno
    import msvcrt

    def broken(fd: int, mode: int, nbytes: int) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(msvcrt, "locking", broken)
    with pytest.raises(OSError):
        tray.acquire_instance_lock(8655)


def test_tray_menu_callbacks_and_quit(monkeypatch):
    _install_fake_pystray(monkeypatch)
    opened: list[str] = []
    monkeypatch.setattr(tray.webbrowser, "open", lambda url: opened.append(url) or True)

    app = FakeApp(with_shutdown=True)
    icon = tray.build_icon(app, port=8620)

    assert icon.title == "Tower Pilot - http://127.0.0.1:8620/"
    assert isinstance(icon.icon, Image.Image)
    items = icon.menu.items
    assert len(items) == 4
    open_item, harvest_item, sep, quit_item = items
    assert open_item.text == "Open Dashboard"
    assert open_item.default is True
    assert harvest_item.text == "Gem Harvesting"
    assert sep is FakeMenu.SEPARATOR
    assert quit_item.text == "Quit"

    # Open Dashboard
    open_item.action(icon, open_item)
    assert opened == ["http://127.0.0.1:8620/"]

    # Gem Harvesting checkable toggle
    assert harvest_item.checked(harvest_item) is False
    harvest_item.action(icon, harvest_item)
    assert app.collector.running is True
    assert app.collector.starts == 1
    assert harvest_item.checked(harvest_item) is True
    assert icon.menu_updates == 1

    harvest_item.action(icon, harvest_item)
    assert app.collector.running is False
    assert app.collector.stops == 1
    assert harvest_item.checked(harvest_item) is False
    assert icon.menu_updates == 2

    # Quit stops icon and calls app shutdown
    quit_item.action(icon, quit_item)
    assert icon.stopped == 1
    assert app.shutdown_calls == 1


def test_shutdown_app_fallback_without_shutdown_hook(monkeypatch):
    ocr_calls = 0

    def fake_ocr_shutdown() -> None:
        nonlocal ocr_calls
        ocr_calls += 1

    from towerpilot import ocr

    monkeypatch.setattr(ocr, "shutdown", fake_ocr_shutdown)

    app = FakeApp(with_shutdown=False)
    app.collector.start()
    tray.shutdown_app(app)

    assert app.collector.running is False
    assert app.collector.stops == 1
    assert app.frames.closed == 1
    assert ocr_calls == 1


def test_run_tray_fallback_when_pystray_unavailable(monkeypatch):
    def broken_build(*args: Any, **kwargs: Any) -> Any:
        raise ImportError("no pystray")

    monkeypatch.setattr(tray, "build_icon", broken_build)
    app = FakeApp(with_shutdown=True)
    stopped = threading.Event()
    stopped.set()

    rc = tray.run_tray(app, port=8620, stopped=stopped)
    assert rc == 0
    assert app.shutdown_calls == 1


def test_main_starts_server_autostart_and_runs_tray(monkeypatch):
    app = FakeApp(with_shutdown=True)
    opened: list[str] = []
    tray_args: dict[str, Any] = {}

    monkeypatch.setattr(tray, "redirect_output", lambda force=False: None)
    monkeypatch.setattr(tray, "serving", lambda port, host=tray.DEFAULT_HOST, timeout=1.0: False)
    monkeypatch.setattr(tray, "wait_until_ready", lambda port, **kw: True)
    monkeypatch.setattr(tray.webbrowser, "open", lambda url: opened.append(url) or True)

    def fake_tray_runner(a: Any, *, port: int, host: str, stopped: threading.Event) -> int:
        tray_args["app"] = a
        tray_args["port"] = port
        tray_args["host"] = host
        return 0

    rc = tray.main(["--port", "8655", "--autostart"], app_factory=lambda: app, tray_runner=fake_tray_runner)
    assert rc == 0
    assert app.collector.running is True
    assert opened == ["http://127.0.0.1:8655/"]
    assert tray_args == {"app": app, "port": 8655, "host": "127.0.0.1"}


def test_main_startup_failure_shuts_down_and_returns_nonzero(monkeypatch):
    app = FakeApp(with_shutdown=True)
    failures: list[str] = []

    monkeypatch.setattr(tray, "redirect_output", lambda force=False: None)
    monkeypatch.setattr(tray, "serving", lambda port, host=tray.DEFAULT_HOST, timeout=1.0: False)
    monkeypatch.setattr(tray, "wait_until_ready", lambda port, **kw: False)
    monkeypatch.setattr(tray, "report_startup_failure", lambda msg: failures.append(msg))

    rc = tray.main(["--port", "8620"], app_factory=lambda: app)
    assert rc == 1
    assert app.shutdown_calls == 1
    assert len(failures) == 1


def test_main_resumes_persisted_running_state_without_autostart_flag(monkeypatch):
    app = FakeApp(with_shutdown=True)
    app.extensions["towerpilot"]["state"] = {"cfg": {"running": True}}

    monkeypatch.setattr(tray, "redirect_output", lambda force=False: None)
    monkeypatch.setattr(tray, "serving", lambda port, host=tray.DEFAULT_HOST, timeout=1.0: False)
    monkeypatch.setattr(tray, "wait_until_ready", lambda port, **kw: True)

    rc = tray.main(
        ["--port", "8655", "--background"],
        app_factory=lambda: app,
        tray_runner=lambda a, **kw: 0,
    )
    assert rc == 0
    assert app.collector.running is True


def test_toggle_harvesting_persists_via_update_harvest():
    app = FakeApp(with_shutdown=True)
    calls: list[dict[str, Any]] = []

    def updater(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        if payload.get("running"):
            app.collector.start()
        else:
            app.collector.stop()
        return {"running": app.collector.running}

    app.extensions["towerpilot"]["update_harvest"] = updater
    assert tray.toggle_harvesting(app) is True
    assert tray.toggle_harvesting(app) is False
    assert calls == [{"running": True}, {"running": False}]


def test_run_tray_leaves_a_farm_with_no_battle_to_the_collectors_stuck_watch(monkeypatch):
    """No generic "no live battle" notice from the tray: the collector's stuck watch names the state instead."""
    _install_fake_pystray(monkeypatch)
    notified: list[tuple[str, str]] = []

    app = FakeApp(with_shutdown=True)
    app.collector.running = True
    app.collector.battle_live = False

    monkeypatch.setattr(tray, "STALL_CHECK_SEC", 0.01)

    orig_build = tray.build_icon

    def fake_build(*args: Any, **kwargs: Any):
        icon = orig_build(*args, **kwargs)
        icon.notify = lambda msg, title="": notified.append((msg, title))
        done = threading.Event()

        def fake_run() -> None:
            done.wait(timeout=0.15)

        def fake_stop() -> None:
            icon.stopped += 1
            done.set()

        icon.run = fake_run
        icon.stop = fake_stop
        return icon

    monkeypatch.setattr(tray, "build_icon", fake_build)
    stopped = threading.Event()
    rc = tray.run_tray(app, port=8620, stopped=stopped)
    assert rc == 0
    assert notified == []


def test_run_tray_notifies_once_when_the_collector_is_stuck(monkeypatch):
    """A blocked tick (read from the lock-free heartbeat) gets its own notice, once, and no stale stall notice."""
    _install_fake_pystray(monkeypatch)
    notified: list[tuple[str, str]] = []
    logged: list[str] = []

    app = FakeApp(with_shutdown=True)
    app.collector.running = True
    app.collector.battle_live = False
    app.collector.heartbeat = lambda: {"stuck": "collector tick stuck for 75s"}
    app.collector.log = lambda msg, **kw: logged.append(kw.get("event", ""))

    monkeypatch.setattr(tray, "STALL_CHECK_SEC", 0.01)

    orig_build = tray.build_icon

    def fake_build(*args: Any, **kwargs: Any):
        icon = orig_build(*args, **kwargs)
        icon.notify = lambda msg, title="": notified.append((msg, title))
        done = threading.Event()
        icon.run = lambda: done.wait(timeout=0.15)

        def fake_stop() -> None:
            icon.stopped += 1
            done.set()

        icon.stop = fake_stop
        return icon

    monkeypatch.setattr(tray, "build_icon", fake_build)
    assert tray.run_tray(app, port=8620, stopped=threading.Event()) == 0
    assert len(notified) == 1
    assert "collector tick stuck for 75s" in notified[0][0]
    assert logged == ["collector_stuck"]


def _stuck_tray(
    monkeypatch, beats: list[dict[str, Any]], *, run_sec: float = 0.3, log: Any = None,
) -> tuple[list[str], list[tuple[int, str]]]:
    """run_tray with a heartbeat that plays `beats` (the last one repeats); returns logged events and relaunches."""
    _install_fake_pystray(monkeypatch)
    logged: list[str] = []
    relaunched: list[tuple[int, str]] = []
    app = FakeApp(with_shutdown=True)
    app.collector.running = True
    queue = list(beats)
    app.collector.heartbeat = lambda: queue.pop(0) if len(queue) > 1 else queue[0]
    app.collector.log = log or (lambda msg, **kw: logged.append(kw.get("event", "")))
    monkeypatch.setattr(tray, "STALL_CHECK_SEC", 0.01)
    monkeypatch.setattr(tray, "SELF_RESTART_AFTER_SEC", 0.05)
    monkeypatch.setattr(tray, "relaunch_self", lambda port, host=tray.DEFAULT_HOST: relaunched.append((port, host)))
    orig_build = tray.build_icon

    def fake_build(*args: Any, **kwargs: Any):
        icon = orig_build(*args, **kwargs)
        icon.notify = lambda msg, title="": None
        done = threading.Event()
        icon.run = lambda: done.wait(timeout=run_sec)
        icon.stop = lambda: done.set()
        return icon

    monkeypatch.setattr(tray, "build_icon", fake_build)
    assert tray.run_tray(app, port=8620, stopped=threading.Event()) == 0
    return logged, relaunched


def test_a_collector_hung_past_the_restart_delay_relaunches_the_tray_once(monkeypatch):
    logged, relaunched = _stuck_tray(monkeypatch, [{"stuck": "collector tick stuck for 75s"}])
    assert relaunched == [(8620, "127.0.0.1")]
    assert logged == ["collector_stuck", "tray_self_restart"]


def test_a_blocked_telemetry_log_never_holds_up_the_restart(monkeypatch):
    blocked = threading.Event()
    monkeypatch.setattr(tray, "WATCH_LOG_WAIT_SEC", 0.02)
    logged, relaunched = _stuck_tray(
        monkeypatch, [{"stuck": "collector tick stuck for 75s"}], log=lambda msg, **kw: blocked.wait(5),
    )
    blocked.set()
    assert relaunched == [(8620, "127.0.0.1")]


def test_a_collector_that_recovers_before_the_restart_delay_is_not_relaunched(monkeypatch):
    logged, relaunched = _stuck_tray(monkeypatch, [{"stuck": "collector tick stuck for 75s"}, {"stuck": None}])
    assert relaunched == []
    assert logged == ["collector_stuck"]


def test_relaunch_starts_a_tray_that_waits_for_the_lock_then_exits(monkeypatch):
    started: list[list[str]] = []
    exits: list[int] = []

    class Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        exits.append(code)
        raise Exited

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: started.append(args))
    monkeypatch.setattr(tray.os, "_exit", fake_exit)
    with pytest.raises(Exited):
        tray.relaunch_self(8620)
    assert exits == [3]
    args = started[0]
    assert args[1:5] == ["-u", "-m", "towerpilot.tray", "--background"]
    assert args[args.index("--port") + 1] == "8620"
    assert float(args[args.index("--wait-lock") + 1]) == tray.RELAUNCH_LOCK_WAIT_SEC


def test_the_replacement_tray_waits_for_the_old_one_to_release_the_lock():
    old = tray.acquire_instance_lock(8656)
    assert old is not None
    assert tray.acquire_instance_lock(8656) is None
    threading.Timer(0.3, old.close).start()
    new = tray.wait_for_instance_lock(8656, 5.0, poll=0.05)
    try:
        assert new is not None
    finally:
        if new is not None:
            new.close()


def test_waiting_for_the_lock_gives_up_at_its_deadline():
    old = tray.acquire_instance_lock(8657)
    try:
        assert tray.wait_for_instance_lock(8657, 0.2, poll=0.05) is None
    finally:
        old.close()


def test_a_blocked_stale_code_log_never_holds_up_the_restart(monkeypatch):
    from towerpilot import code_identity

    blocked = threading.Event()
    monkeypatch.setattr(tray, "WATCH_LOG_WAIT_SEC", 0.02)
    monkeypatch.setattr(code_identity, "status", lambda: {"stale": True, "running": "aaaa", "checkout": "bbbb"})
    logged, relaunched = _stuck_tray(
        monkeypatch, [{"stuck": "collector tick stuck for 75s"}], log=lambda msg, **kw: blocked.wait(5),
    )
    blocked.set()
    assert relaunched == [(8620, "127.0.0.1")]


def test_the_dashboard_serves_the_same_icon_for_its_header_and_tab(tmp_path: Path, monkeypatch):
    from io import BytesIO

    from tests.support.fakes import FakeFrames, battle_frame, make_app

    custom = tmp_path / "tray_icon.png"
    Image.new("RGB", (256, 256), (10, 200, 30)).save(custom)
    monkeypatch.setattr(icon, "CUSTOM_ICON_PATH", custom)
    app = make_app(tmp_path, FakeFrames(battle_frame()))
    try:
        client = app.test_client()
        res = client.get("/icon.png")
        assert res.status_code == 200 and res.mimetype == "image/png"
        assert Image.open(BytesIO(res.data)).convert("RGBA").getpixel((32, 32)) == (10, 200, 30, 255)
        assert b'rel="icon" type="image/png" href="/icon.png"' in client.get("/").data
        Image.new("RGB", (256, 256), (200, 10, 10)).save(custom)  # replaced while running
        replaced = Image.open(BytesIO(client.get("/icon.png").data)).convert("RGBA")
        assert replaced.getpixel((32, 32)) == (10, 200, 30, 255)  # the startup icon, same as the tray's
        _install_fake_pystray(monkeypatch)
        tray_icon = tray.build_icon(app, port=8620).icon
        assert tray_icon.convert("RGBA").getpixel((32, 32)) == (10, 200, 30, 255)  # the tray shows the same snapshot
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_a_tray_that_cannot_notify_leaves_the_message_in_the_log(monkeypatch, capsys):
    """pystray's X11 backend raises NotImplementedError from notify()."""
    sent = []

    class Icon(tray.ForegroundIcon):
        def notify(self, message, title=""):
            raise NotImplementedError

        def run(self):
            sent[0]("the run is held")

    collector = types.SimpleNamespace(set_notifier=lambda fn: sent.append(fn) if fn else None)
    app = types.SimpleNamespace(extensions={"towerpilot": {"collector": collector}})
    monkeypatch.setattr(tray, "build_icon", lambda *_a, **_kw: Icon())
    assert tray.run_tray(app, port=1, on_shutdown=lambda: None) == 0
    assert "the run is held" in capsys.readouterr().out
