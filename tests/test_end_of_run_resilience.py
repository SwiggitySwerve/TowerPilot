"""Getting past GAME STATS when screen reading fails, and OCR that a merge cannot break (live 2026-12-03/04: a merge
left the running tray reading a newer OCR script, every read failed, and the bot sat on GAME STATS for 11.5 h)."""
from __future__ import annotations

import copy
import queue
import subprocess
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from towerpilot.ocr_engines.winrt import WinRtEngine
from towerpilot import adb, detectors, nav, ocr, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.profiles import ProfileStore
from towerpilot.routines.engine import BattleMenuRoutine
from towerpilot.runtime import stuck_watch
from towerpilot.telemetry import Telemetry

_GREEN, _PURPLE, _WHITE = (0, 255, 0), (230, 40, 180), (255, 255, 255)
_REAL_PROBE = ocr.probe  # taken at import, before conftest stubs it for each test


def _game_stats_frame(*, buttons=((83, 1664), (549, 1664)), top=True, extra_green=False) -> np.ndarray:
    """The GAME STATS dialog's layout drawn from its measured boxes (no game art): a white frame, MORE STATS (green)
    beside PERKS (purple), RETRY beside HOME (both green, outlined like the game's)."""
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    cv2.rectangle(frame, (49, 723), (1030, 1835), _WHITE, 6)
    if top:
        cv2.rectangle(frame, (191, 1289), (529, 1418), _GREEN, 8)
        cv2.rectangle(frame, (549, 1288), (889, 1420), _PURPLE, 8)
    for x, y in buttons:
        cv2.rectangle(frame, (x, y), (x + 447, y + 146), _GREEN, 8)
    if extra_green:
        cv2.rectangle(frame, (300, 1850), (700, 1960), _GREEN, 8)
    return frame


# --- pixel-only GAME STATS --------------------------------------------------------------------------------------


def test_game_stats_is_recognised_by_its_layout_alone():
    home, retry, dialog = detectors.game_stats_layout(_game_stats_frame())
    assert dialog[0] <= retry[0] and dialog[1] + dialog[3] >= home[1] + home[3]
    assert home[0] > retry[0] and abs(home[1] - 1664) <= 8 and abs(retry[0] - 83) <= 8
    small = cv2.resize(_game_stats_frame(), (540, 1280), interpolation=cv2.INTER_AREA)
    assert detectors.game_stats_layout(small) is not None


def _dissonant_frame():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    cv2.rectangle(frame, (49, 630), (1030, 1929), _WHITE, 6)
    cv2.rectangle(frame, (191, 1196), (529, 1325), _GREEN, 8)
    cv2.rectangle(frame, (549, 1195), (889, 1327), _PURPLE, 8)
    for x in (83, 549):
        cv2.rectangle(frame, (x, 1757), (x + 447, 1903), _GREEN, 8)
    return frame


@pytest.mark.parametrize("make_frame", [_game_stats_frame, _dissonant_frame])
@pytest.mark.parametrize("scale", [1.0, 0.5])
def test_stats_title_follows_the_dialog_and_buttons_are_read_inside_the_glow(make_frame, scale):
    frame = cv2.resize(make_frame(), None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    layout = detectors.game_stats_layout(frame)
    top = layout.dialog[1]
    frame[top + int(30 * scale):top + int(80 * scale), frame.shape[1] // 2] = _WHITE

    def read(crops):
        if len(crops) != 3:
            return [""] * len(crops)
        header, retry, home = crops
        title = np.count_nonzero(header[:, header.shape[1] // 2, 0]) >= int(50 * scale)
        return ["GAME STATS" if title else "STAT", "RETRY" if not retry.any() else "", "HOME" if not home.any() else "H0ME"]

    seen = screens.identify(frame, ocr_fn=read)
    assert seen.name == "game_stats"
    assert seen.targets["home"].rect == layout.home
    assert seen.targets["retry"].rect == layout.retry


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(_game_stats_frame(top=False), id="no MORE STATS / PERKS row"),
        pytest.param(_game_stats_frame(buttons=((83, 1664),)), id="one button"),
        pytest.param(_game_stats_frame(buttons=((83, 1664), (549, 1700))), id="buttons not on one row"),
        pytest.param(_game_stats_frame(extra_green=True), id="a third green button"),
        pytest.param(np.zeros((2560, 1080, 3), dtype=np.uint8), id="blank"),
        pytest.param("open_frame", id="white frame open on two sides"),
    ],
)
def test_anything_else_is_not_game_stats(frame):
    if isinstance(frame, str):  # Sol S6: only the top and left white edges, spanning the whole dialog (an L)
        frame = _game_stats_frame()
        frame[1826:1845, 40:1040] = 0  # erase the bottom edge
        frame[715:1845, 1024:1040] = 0  # and the right edge
    assert detectors.game_stats_layout(frame) is None


def test_the_battle_hud_is_never_game_stats(monkeypatch):
    monkeypatch.setattr(detectors, "side_menu_state", lambda _f: "closed")
    assert detectors.game_stats_layout(_game_stats_frame()) is None


# --- nav: HOME by layout once OCR has failed long enough ------------------------------------------------------------


@pytest.fixture
def ocr_down(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)

    def broken(_frame, **_kw):
        raise subprocess.SubprocessError("winocr-warm unexpected line: 'TP_OCR_READY'")

    monkeypatch.setattr(screens, "identify", broken)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])

    class Frames:
        frame = _game_stats_frame()
        last_frame = frame
        active_backend, last_error, input_display = "mumu", None, None
        last_frame_size = (1080, 2560)

        def latest_or_grab(self, max_age_sec=1.2):
            return self.frame.copy(), "mumu"

        def grab_adb(self):
            return self.frame.copy()

        def close(self):
            pass

    taps: list[dict] = []

    class Tapper:
        def tap(self, serial, x, y, *, cfg, input_display=None, reason="", frame_size=None, stop_event=None):
            taps.append({"x": int(x), "y": int(y), "reason": reason})
            return taps[-1]

    events = tmp_path / "events.jsonl"
    frames = Frames()
    collector = GemCollector(
        frames, cfg, tapper=Tapper(), flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=events),
    )
    collector.running = True
    return collector, frames, taps, cfg, events


def _tick(collector: GemCollector) -> None:
    collector.navigator.cooldown_until = collector.navigator.last_scan = 0.0
    collector.step_once()


def test_game_stats_goes_home_by_layout_once_ocr_has_failed_for_a_minute(ocr_down):
    collector, _frames, taps, _cfg, events = ocr_down
    _tick(collector)
    assert taps == []  # OCR only just failed: nothing tapped yet
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    _tick(collector)
    assert len(taps) == 1 and taps[0]["reason"] == "run_flow:end_stats_home"
    x, y, w, h = detectors.game_stats_layout(_game_stats_frame()).home  # the HOME the fixture frame shows
    assert x + 16 <= taps[0]["x"] <= x + w - 16 and y + 16 <= taps[0]["y"] <= y + h - 16  # Sol S12: the 16 px inset
    assert '"end_stats_pixel_fallback"' in events.read_text(encoding="utf-8")


@pytest.mark.parametrize("manual", [False, True])
def test_dissonant_record_allows_only_layout_home_after_ocr_failure(ocr_down, monkeypatch, manual):
    collector, frames, taps, cfg, _events = ocr_down
    frames.frame = _dissonant_frame()
    cfg["run_flow"]["auto_retry"] = True
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    rows = [(12, 270, "GAME STATS"), (938, 132, "Best Attack Dissonant Run!"),
            (1030, 153, "Wave 6070"), (1030, 522, "Boost x5.04"), (1170, 642, "H0ME")]
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [[], rows])
    if manual:
        collector.unstick()
    _tick(collector)
    assert not taps and collector.navigator._ocr_fail_since is not None
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    _tick(collector)
    assert [t["reason"] for t in taps] == ["run_flow:end_stats_home"]
    assert collector.navigator._expected_next == ("home",)


@pytest.mark.parametrize(("y", "label"), [
    (938, "Dissonant Run"), (1170, "Best Attack Dissonant Run!"),
    (938, "Best Attack Dissonant Run! BUY"), (938, "Best Attack Dissonant Run! 50 Gems"),
    (938, "Best Attack Dissonant Run! SPECIAL OFFER"),
])
def test_dissonant_control_or_unsafe_record_never_qualifies(ocr_down, monkeypatch, y, label):
    collector, frames, taps, _cfg, _events = ocr_down
    frames.frame = _dissonant_frame()
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    rows = [(12, 270, "GAME STATS"), (y, 132, label), (1030, 153, "Wave 6070"), (1030, 522, "Boost")]
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [[], rows])
    collector.unstick()
    collector.navigator._ocr_fail_since = -1e9
    _tick(collector)
    assert not taps and collector.navigator._ocr_fail_since is None


@pytest.mark.parametrize("extra", ["BUY", "50 Gems", "Dissonant Run", "CLAIM", "SPECIAL OFFER", "TOURNAMENT"])
def test_record_does_not_hide_a_refusal_elsewhere_in_the_dialog(extra):
    lines = [(938, 132, "Best Attack Dissonant Run!"), (1030, 153, "Wave 6070"), (1030, 522, "Boost"),
             (1170, 642, extra)]
    assert screens.stats_dialog_refused(lines, home_y=1111, sy=1.0)
    assert screens.is_refusal_text("Best Attack Dissonant Run!")


def test_the_layout_fallback_never_taps_retry_or_another_screen(ocr_down):
    collector, frames, taps, cfg, _events = ocr_down
    cfg["run_flow"] = {"auto_home": False, "auto_battle": False, "auto_retry": True, "auto_resume": False}
    _tick(collector)
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    _tick(collector)
    assert taps == []  # RETRY needs its text read
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    frames.frame = _game_stats_frame(top=False)
    _tick(collector)
    assert taps == []


def test_a_real_read_ends_the_outage_and_its_layout_fallback(ocr_down, monkeypatch):
    collector, frames, taps, _cfg, _events = ocr_down
    _tick(collector)
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    frames.frame = np.zeros((2560, 1080, 3), dtype=np.uint8)  # another screen, read (as unknown) by OCR
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    _tick(collector)
    assert collector.navigator._ocr_fail_since is None and taps == []


def test_nothing_read_on_game_stats_counts_as_an_ocr_failure(ocr_down, monkeypatch):
    """Sol S3: OCR that returns empty text on GAME STATS keeps the outage clock running, so HOME still comes."""
    collector, _frames, taps, _cfg, _events = ocr_down
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **_kw: [[] for _ in crops])
    _tick(collector)
    assert collector.navigator._ocr_fail_since is not None and taps == []
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    _tick(collector)
    assert len(taps) == 1 and taps[0]["reason"] == "run_flow:end_stats_home"


@pytest.mark.parametrize(
    ("seen", "dialog"),
    [
        (screens.Screen("unknown", {}, {}), "SPECIAL OFFER"),  # an offer read in the dialog
        (screens.Screen("unknown", {}, {}), "GAME STATS BUY 50 Gems"),  # a price read in the dialog
        (screens.Screen("unknown", {"tournament_offer": True}, {}), ""),
        (screens.Screen("unknown", {"promo": True}, {}), ""),  # the classifier read SPECIAL OFFER in the header
        (screens.Screen("unknown", {}, {}), "SUPERCHARGE"),  # Sol S3 (round 4): an offer word in the header read
        (screens.Screen("unknown", {}, {}), "Gems 50"),  # a gem price, prize-table word order
        (screens.Screen("unknown", {}, {}), "50 Gems"),
    ],
)
def test_an_explicit_refusal_on_game_stats_is_never_unread(ocr_down, monkeypatch, seen, dialog):
    """Sol S3 (rounds 2-3): a refusal from the classifier, or offer / price text read in the dialog, keeps it an
    unknown screen: no layout HOME."""
    collector, _frames, taps, _cfg, _events = ocr_down
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: seen)
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **_kw: [[], [(0, 0, dialog)]])
    collector.navigator._ocr_fail_since = -1e9  # even after a long outage
    for _ in range(3):
        _tick(collector)
    assert taps == [] and collector.navigator._ocr_fail_since is None


@pytest.mark.parametrize("header", ["SPECIAL OFFER", "SUPERCHARGE", "Gems 50", "50 Gems"])
def test_the_classifier_marks_an_offer_header_as_a_refusal(header):
    """Sol S3 (rounds 3-4): an offer read in the header is an explicit refusal, not an unread screen."""
    seen = screens.identify(np.zeros((2560, 1080, 3), dtype=np.uint8), ocr_fn=lambda crops: [header for _ in crops])
    assert seen.name == "unknown" and seen.facts.get("promo") is True and not seen.targets


def test_a_failed_refusal_read_is_never_a_go_ahead(ocr_down, monkeypatch):
    """Sol S3 (round 5): the classifier read something it could not place and the refusal read times out: no tap."""
    collector, _frames, taps, _cfg, _events = ocr_down

    def times_out(crops, **_kw):
        raise subprocess.TimeoutExpired("winocr-warm (read)", 3.0)

    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", times_out)
    collector.navigator._ocr_fail_since = -1e9  # even after a long outage
    for _ in range(3):
        _tick(collector)
    assert taps == [] and collector.navigator._ocr_fail_since == -1e9  # neither a go-ahead nor a reset


def test_a_claim_on_the_screen_behind_the_dialog_is_not_read_as_a_refusal(ocr_down, monkeypatch):
    """Sol S11: only the header and the dialog's own box are read; a CLAIM below the dialog is the screen behind."""
    collector, frames, taps, _cfg, _events = ocr_down
    dialog = detectors.game_stats_layout(frames.frame).dialog
    read: list[tuple[int, int]] = []

    def read_lines(crops, **_kw):
        read.extend(c.shape[:2] for c in crops)
        return [[] for _ in crops]

    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", read_lines)
    _tick(collector)
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    _tick(collector)
    assert [t["reason"] for t in taps] == ["run_flow:end_stats_home"]
    assert read and all(h <= dialog[3] for h, _w in read)  # no crop taller than the dialog: nothing below it is read


def test_game_stats_read_but_its_buttons_unread_still_goes_home(ocr_down, monkeypatch):
    """Sol S3 (round 3): the dialog's own text read, HOME / RETRY not: still GAME STATS, so HOME by layout."""
    collector, _frames, taps, _cfg, _events = ocr_down
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **_kw: [[], [(0, 0, "GAME STATS Wave 8115 Tier 10")]])
    _tick(collector)
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    _tick(collector)
    assert [t["reason"] for t in taps] == ["run_flow:end_stats_home"]


def test_game_stats_unread_by_ocr_saves_one_reference_frame_per_outage(ocr_down, monkeypatch):
    """Live 2026-12-08 23:03: GAME STATS by layout that OCR could not read, with no frame kept to say why. The first
    unread frame of each outage is saved; the rest of that outage saves nothing more."""
    collector, frames, _taps, _cfg, events = ocr_down
    saved: list[tuple[np.ndarray, str]] = []
    monkeypatch.setattr(
        nav.reference_frames, "save_reference_frame",
        lambda frame, kind, **_kw: saved.append((frame.copy(), kind)) or Path(f"{kind}.png"),
    )
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **_kw: [[] for _ in crops])
    for _ in range(3):
        _tick(collector)
    assert [kind for _f, kind in saved] == ["game_stats_unread"]
    assert np.array_equal(saved[0][0], frames.frame)
    assert '"game_stats_unread_frame_saved"' in events.read_text(encoding="utf-8")
    collector.navigator._read_screen(np.zeros((2560, 1080, 3), dtype=np.uint8), time.monotonic())  # a real read
    _tick(collector)
    assert len(saved) == 2  # a new outage saves its first frame again


def test_run_flow_off_ends_the_outage_so_the_next_saves_its_own_frame(ocr_down, monkeypatch):
    """Neon (PR #135): Run Flow off ends an outage (nothing is read while off); the next outage after it is turned back
    on saves its own first unread frame."""
    collector, _frames, _taps, cfg, _events = ocr_down
    saved: list[str] = []
    monkeypatch.setattr(
        nav.reference_frames, "save_reference_frame", lambda _frame, kind, **_kw: saved.append(kind) or Path(f"{kind}.png"),
    )
    monkeypatch.setattr(screens, "identify", lambda _f, **_kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **_kw: [[] for _ in crops])
    _tick(collector)
    assert saved == ["game_stats_unread"]
    flow = dict(cfg["run_flow"])
    cfg["run_flow"] = {key: False for key in flow}
    _tick(collector)
    cfg["run_flow"] = flow
    _tick(collector)
    assert saved == ["game_stats_unread", "game_stats_unread"]


def test_no_worker_launches_after_shutdown(monkeypatch):
    """Sol S9 (round 3)."""
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("launched")))
    monkeypatch.setattr(ocr, "_WARM", ocr.WarmOCR())
    ocr.shutdown()
    with pytest.raises(subprocess.SubprocessError, match="shut down"):
        ocr._WARM._start()


def test_a_foreground_refusal_never_settles_a_start_by_layout(ocr_down, monkeypatch):
    """Sol S2 (round 2): with another app over the game, no frame is used for the layout."""
    collector, _frames, taps, _cfg, _events = ocr_down
    collector.navigator._pending_start = ("farm-default", "farm-default")
    collector.navigator._ocr_fail_since = -1e9
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.other.app/Activity"])
    for _ in range(3):
        _tick(collector)
    assert collector.navigator._pending_start is not None and taps == []


def test_the_layout_tap_is_matched_on_a_frame_taken_after_the_failed_read(ocr_down, monkeypatch):
    """Sol S1: the screen changes while the tap's own OCR read fails; the tap frame no longer shows GAME STATS."""
    collector, frames, taps, _cfg, _events = ocr_down
    _tick(collector)
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    calls = []

    def broken_and_battle_resumes(_frame, **_kw):
        calls.append(1)
        if len(calls) >= 2:  # the read on the tap's first fresh frame: by its end the game shows something else
            frames.frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
        raise subprocess.SubprocessError("winocr-warm exited")

    monkeypatch.setattr(screens, "identify", broken_and_battle_resumes)
    _tick(collector)
    assert taps == [] and len(calls) >= 2


def test_an_unconfirmed_battle_start_settles_on_game_stats_by_layout(ocr_down):
    """Sol S2: a BATTLE tap whose dispatch was unconfirmed, then the run ended while OCR fails: HOME still comes."""
    collector, _frames, taps, _cfg, _events = ocr_down
    collector.navigator._pending_start = ("farm-default", "farm-default")
    _tick(collector)
    assert collector.navigator._pending_start is not None and taps == []
    collector.navigator._ocr_fail_since -= nav._PIXEL_STATS_AFTER_SEC
    for _ in range(3):
        _tick(collector)
    assert collector.navigator._pending_start is None
    # Only HOME (this test frame never leaves GAME STATS, so nav retries within its 3-attempt verify limit)
    assert taps and {t["reason"] for t in taps} == {"run_flow:end_stats_home"} and len(taps) <= 3


def test_alternating_errors_are_each_logged_once(ocr_down, monkeypatch):
    """Sol S8: A, B, A within the throttle logs A and B once each; a changing request id is the same error."""
    collector, _frames, _taps, _cfg, events = ocr_down
    errors = iter(["A", "winocr-warm unexpected line: 'TP_OCR_ERROR\t17'", "A", "winocr-warm unexpected line: 'TP_OCR_ERROR\t18'", "A"])

    def broken(_f, **_kw):
        raise subprocess.SubprocessError(next(errors))

    monkeypatch.setattr(screens, "identify", broken)
    for _ in range(5):
        _tick(collector)
    assert events.read_text(encoding="utf-8").count('"auto_restart_error"') == 2


def test_the_same_identify_error_is_not_logged_every_tick(ocr_down):
    collector, _frames, _taps, _cfg, events = ocr_down
    for _ in range(5):
        _tick(collector)
    assert events.read_text(encoding="utf-8").count('"auto_restart_error"') == 1


# --- routines and the popup escape leave GAME STATS to nav --------------------------------------------------------


def test_a_routine_sees_game_stats_over_its_overlay_and_taps_nothing():
    class Rt:
        def _read_header(self, _f):
            raise AssertionError("decided by layout before any OCR")

    assert "GAME STATS" in BattleMenuRoutine._frame_has_forbidden_overlay(Rt(), _game_stats_frame())


def test_every_routine_phase_gives_way_to_game_stats_at_its_verified_grab():
    """Sol S7: the work step, a reward wait and the return to game all take their frame here."""
    aborted: list[str] = []

    class Rt:
        _stop_event = threading.Event()

        @staticmethod
        def _grab():
            return _game_stats_frame(), None

        @staticmethod
        def _check_fg(_disp):
            return True, ""

        def _abort(self, reason):
            aborted.append(reason)
            return False

    assert BattleMenuRoutine._verified_grab_and_fg(Rt()) is None and "GAME STATS" in aborted[0]


# --- OCR: the worker script is this process's own copy; stray lines; health ----------------------------------------


def test_every_worker_runs_the_script_this_process_loaded(monkeypatch, tmp_path):
    engine = WinRtEngine()
    loaded = engine.source
    newer = tmp_path / "winocr.ps1"
    newer.write_text("Write-Output 'TP_OCR_READY'  # a newer protocol merged on disk", encoding="utf-8")
    monkeypatch.setattr(WinRtEngine, "script", newer)
    monkeypatch.setattr(ocr, "_engine", engine)
    argv: list[list[str]] = []

    def fake_popen(args, **_kw):
        argv.append(list(args))
        raise OSError("not starting PowerShell in a test")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(OSError):
        ocr.WarmOCR()._start()
    script = Path(argv[0][argv[0].index("-File") + 1])
    assert script != newer and script.read_bytes() == loaded
    with pytest.raises(OSError):
        ocr.WarmOCR()._start()
    assert Path(argv[1][argv[1].index("-File") + 1]) == script  # one copy per process, reused
    ocr.shutdown()
    assert not script.exists()


class _FakeProc:
    class stdin:  # noqa: N801
        @staticmethod
        def write(data):
            return len(data)

        @staticmethod
        def flush():
            pass

        @staticmethod
        def close():
            pass

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


def _running_worker(lines: list[str]) -> ocr.WarmOCR:
    worker = ocr.WarmOCR()
    q: queue.Queue = queue.Queue()
    for line in lines:
        q.put(line)
    worker._proc, worker._lines = _FakeProc(), q  # type: ignore[assignment]
    return worker


def test_a_stray_line_before_the_reply_is_skipped():
    worker = _running_worker(["TP_OCR_READY", "WARNING: something", "TP_OCR_BEGIN\t1", "TP_OCR_IMAGE\t0", "TP_OCR_DONE\t1"])
    assert worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 1.0) == ["TP_OCR_IMAGE\t0"]


def test_a_reply_for_another_request_still_fails():
    worker = _running_worker(["TP_OCR_DONE\t7"])
    with pytest.raises(subprocess.SubprocessError):
        worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 1.0)


def test_the_probe_needs_its_text_back_an_empty_reply_is_a_failed_read(monkeypatch):
    """Sol S4 (round 2): a valid but empty reply must not clear a failing record."""
    _fail_ocr(10)
    empty = ["TP_OCR_BEGIN\t1", "TP_OCR_IMAGE\t0", "TP_OCR_DONE\t1"]
    monkeypatch.setattr(ocr, "_WARM", _running_worker(empty))
    _REAL_PROBE()  # conftest stubs ocr.probe for every other test
    assert ocr.failing()  # a valid but empty reply is a failed read
    read = ["TP_OCR_BEGIN\t1", "TP_OCR_IMAGE\t0", "10\t10\tTOWER 4821", "TP_OCR_DONE\t1"]
    monkeypatch.setattr(ocr, "_WARM", _running_worker(read))
    _REAL_PROBE()
    assert not ocr.failing()


def test_a_reply_missing_its_rows_is_a_failed_read():
    """Sol S5: DONE alone is not a success; the batch must validate."""
    for _ in range(ocr.FAILING_AFTER):
        worker = _running_worker(["TP_OCR_BEGIN\t1", "TP_OCR_DONE\t1"])
        with pytest.raises(ocr.OCRReplyError):
            worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 1.0,
                             validate=lambda lines: ocr._parse_batch_rows(lines, 1))
    assert ocr.failing()


def test_ocr_health_counts_failed_reads_and_a_success_clears_it():
    for _ in range(ocr.FAILING_AFTER):
        with pytest.raises(subprocess.SubprocessError):
            _running_worker([None]).recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 1.0)
    h = ocr.health()
    assert ocr.failing() and h["fails"] == ocr.FAILING_AFTER and "exited" in h["last_error"]
    _running_worker(["TP_OCR_BEGIN\t1", "TP_OCR_DONE\t1"]).recognize([], time.monotonic() + 1.0)
    assert not ocr.failing() and ocr.health()["fail_since"] is None


def test_a_busy_lock_is_not_a_failed_read():
    worker = _running_worker([])
    worker._lock.acquire()
    try:
        with ocr.nonblocking_lock(), pytest.raises(subprocess.TimeoutExpired):
            worker.recognize([], time.monotonic() + 0.05)
    finally:
        worker._lock.release()
    assert ocr.health()["fails"] == 0


# --- escalation and holding routines while OCR fails ---------------------------------------------------------------


def _fail_ocr(seconds_ago: float) -> None:
    ocr._health.update(fails=ocr.FAILING_AFTER + 5, fail_since=time.time() - seconds_ago, last_error="boom")


def test_ocr_down_is_reported_after_two_minutes_then_again_every_half_hour(ocr_down, monkeypatch):
    collector, _frames, _taps, _cfg, events = ocr_down
    toasts: list[str] = []
    monkeypatch.setattr(collector, "_notify", lambda msg, *a, **kw: toasts.append(msg))
    _fail_ocr(60)
    collector._track_ocr_health()
    assert toasts == []
    _fail_ocr(stuck_watch.OCR_DOWN_SEC + 1)
    collector._track_ocr_health()
    collector._track_ocr_health()
    assert len(toasts) == 1 and "boom" in toasts[0]
    since, at = collector._ocr_down_notified
    collector._ocr_down_notified = (since, at - stuck_watch.RENOTIFY_SEC)
    collector._track_ocr_health()
    assert len(toasts) == 2
    _fail_ocr(stuck_watch.OCR_DOWN_SEC + 5)  # a new outage (another start): its own notice at once
    collector._track_ocr_health()
    assert len(toasts) == 3
    ocr._note_ok()
    collector._track_ocr_health()
    log = events.read_text(encoding="utf-8")
    assert log.count('"ocr_down"') == 3 and '"ocr_recovered"' in log


def test_while_ocr_fails_a_background_read_runs_once_a_minute(ocr_down, monkeypatch):
    """Sol S4: with nothing else reading the screen, a failing record can still clear."""
    collector, *_ = ocr_down
    probes: list[int] = []
    monkeypatch.setattr(ocr, "probe", lambda: probes.append(1))
    _fail_ocr(10)
    collector._track_ocr_health()
    collector._ocr_probe_thread.join(1.0)
    collector._track_ocr_health()
    assert probes == [1]
    collector._ocr_probe_at -= stuck_watch.OCR_PROBE_SEC
    collector._track_ocr_health()
    collector._ocr_probe_thread.join(1.0)
    assert probes == [1, 1]


def test_an_unchanged_stuck_screen_is_reported_again_while_run_flow_is_on(ocr_down, monkeypatch):
    collector, _frames, _taps, _cfg, events = ocr_down
    toasts: list[str] = []
    monkeypatch.setattr(collector, "_notify", lambda msg, *a, **kw: toasts.append(msg))
    collector.navigator.nav_state = "ocr error"
    key = collector._progress_key()
    collector._stuck_key, collector._stuck_since = key, 0.0
    collector._track_stuck(stuck_watch.SCREEN_STUCK_SEC + 1)
    assert len(toasts) == 1 and "OCR" in toasts[0]
    collector._track_stuck(stuck_watch.SCREEN_STUCK_SEC + 2)
    assert len(toasts) == 1
    collector._track_stuck(stuck_watch.SCREEN_STUCK_SEC + 1 + stuck_watch.RENOTIFY_SEC)
    assert len(toasts) == 2 and '"stuck_renotified"' in events.read_text(encoding="utf-8")


def test_no_auto_routine_or_claim_all_starts_while_ocr_is_failing(ocr_down, monkeypatch):
    collector, _frames, _taps, _cfg, _events = ocr_down
    started: list[str] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    monkeypatch.setattr(collector, "_auto_schedule", lambda: (("daily_quests", True, 3600.0),))
    collector._auto_routine_next_at["daily_quests"] = 0.0
    _fail_ocr(10)
    collector._start_due_auto_routine(100.0, entry="battle")
    collector._claim_queue = ["guild_rewards"]
    collector._step_claim_queue(100.0)
    assert started == [] and collector._claim_queue == ["guild_rewards"]
    ocr._note_ok()
    collector._start_due_auto_routine(100.0, entry="battle")
    assert started == ["daily_quests"]
