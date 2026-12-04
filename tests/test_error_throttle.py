"""ErrorLogThrottle: a repeating error is logged once per window, with how often it repeated."""
from __future__ import annotations

from towerpilot.error_throttle import ErrorLogThrottle


def test_each_error_is_throttled_on_its_own_and_digits_do_not_make_a_new_one():
    t = ErrorLogThrottle(300.0)
    assert t.admit("timed out after 1.9 s", 0.0) == ""
    assert t.admit("exited during startup", 1.0) == ""
    for now in range(2, 12):
        assert t.admit(f"timed out after {now}.0 s", float(now)) is None
        assert t.admit("exited during startup", float(now)) is None
    assert t.admit("timed out after 2.0 s", 300.0) == " (repeated 10x since last logged)"
    assert t.admit("timed out after 2.0 s", 301.0) is None


def test_clear_forgets_and_old_errors_make_room():
    t = ErrorLogThrottle(300.0, keys=2)
    for i, err in enumerate(("a", "b", "c")):
        assert t.admit(err, float(i)) == ""
    assert t.admit("a", 3.0) == ""  # forgotten: only two errors are remembered
    t.clear()
    assert t.admit("c", 4.0) == ""
