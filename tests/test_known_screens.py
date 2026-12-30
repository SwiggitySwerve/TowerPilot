"""The one list of known screens: what each part of Tower Pilot may do with a screen, pinned as literals."""
import itertools

import pytest

from towerpilot import known_screens as ks
from towerpilot import screens
from towerpilot.enums import ScreenName

OVERLAYS = {"event", "guild", "daily", "history", "store", "battle_cards", "battle_modules"}
STRAY = {"coin_bonuses", "uw_info", "tournament_heat_info"}


def test_every_screen_name_is_listed():
    unlisted = {ScreenName.BATTLE, ScreenName.UNKNOWN, ScreenName.TOURNAMENT_MODAL}  # nothing to leave, or not known
    assert {str(n) for n in ScreenName} - {str(n) for n in unlisted} <= set(ks.KNOWN_SCREENS)
    assert set(screens.RAIL_OVERLAY_HEADERS) | set(screens.BATTLE_OVERLAY_HEADERS) == OVERLAYS
    assert OVERLAYS | set(screens.BATTLE_INFO_POPUPS) <= set(ks.KNOWN_SCREENS)
    assert all(s.label and s.way_out for s in ks.KNOWN_SCREENS.values())


def test_the_derived_sets():
    """A change here changes what taps or carries on by itself: make it on purpose."""
    assert ks.OFF_BATTLE_SCREENS == {"home", "cards", "modules"}
    assert ks.RESUME_SCREENS == {
        "home", "game_stats", "tournament_stats", "update_available", "event_boost_offer", "holiday_calendar",
        "welcome_back", "free_ticket",
    }
    assert ks.PRIZE_RESUME_SCREENS == {"tournament_board", "tournament_prize"}
    assert ks.NAV_SCREENS == {
        "home", "cards", "modules", "game_stats", "tournament_stats", "tournament_board", "tournament_ticket",
        "tournament_join", "tournament_heat", "tournament_prize", "event_boost_offer", "update_available",
        "holiday_calendar", "calendar_reveal", "welcome_back", "free_ticket",
    }


@pytest.mark.parametrize(
    "left, unstick, from_home, allowed",
    [
        (None, False, False, STRAY),
        ("event", False, False, STRAY | {"relic_box", "reveal", "event"}),
        ("event", False, True, {"relic_box", "reveal", "event"}),
        ("guild", False, False, STRAY | {"reveal", "guild"}),
        ("guild", False, True, {"reveal", "guild"}),
        ("battle_cards", False, False, STRAY | {"reveal", "battle_cards"}),
        ("guild", True, True, STRAY | {"relic_box", "reveal"} | OVERLAYS),
        (None, True, False, STRAY | {"relic_box", "reveal"} | OVERLAYS),
    ],
)
def test_who_may_leave_what(left, unstick, from_home, allowed):
    assert {n for n in ks.KNOWN_SCREENS if ks.may_escape(n, left=left, unstick=unstick, from_home=from_home)} == allowed


def test_the_escape_never_leaves_a_screen_that_is_navs_or_the_running_routines():
    for name in ks.NAV_SCREENS | {"store_reveal"}:
        for left, unstick, from_home in itertools.product((None, "event", name), (False, True), (False, True)):
            assert not ks.may_escape(name, left=left, unstick=unstick, from_home=from_home), name
