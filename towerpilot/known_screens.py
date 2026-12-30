"""Every game screen Tower Pilot can name, each with its one safe way out and who may use it.

The popup escape (a screen a routine left open), the person's Unstick, the hands-off hold and the status page derive their
sets of screens from this list. It only names screens: a new one also needs its recogniser, its tap rule in
`screens.validate_target` and, when nav leaves it, its step in nav.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Leaver(StrEnum):
    """Who may tap the way out, and when."""

    NAV = "nav"  # Run Flow, by its own rules for that screen
    ROUTINE = "routine"  # only the routine that opened it, while it runs
    # The popup escape (runtime/popup_escape.py):
    STRAY = "stray"  # over the battle, whoever opened it, or on Unstick; not after a routine started from Home
    EVENT_BOX = "event_box"  # over an Event screen a routine left open, or on Unstick
    OVER_OVERLAY = "over_overlay"  # over any screen a routine left open, or on Unstick
    OVERLAY = "overlay"  # only the very screen a routine left open, or whichever is up on Unstick


class Resume(StrEnum):
    """Whether Tower Pilot carries on from this screen once the person has stopped touching the game."""

    NO = "no"
    YES = "yes"
    PRIZE = "prize"  # only while the result of nav's own prize CLAIM is still unread


@dataclass(frozen=True)
class KnownScreen:
    name: str
    label: str  # what a notice calls it
    way_out: str  # the one control that leaves it
    leaver: Leaver
    resume: Resume = Resume.NO
    off_battle: bool = False  # one of the game's own tabs outside a run


_NAV, _YES = Leaver.NAV, Resume.YES
_RETURN = "Tap To Return To Game"

KNOWN_SCREENS: dict[str, KnownScreen] = {s.name: s for s in (
    # Outside a run
    KnownScreen("home", "Home", "BATTLE", _NAV, _YES, off_battle=True),
    KnownScreen("cards", "the Cards tab", "the Home tab", _NAV, off_battle=True),
    KnownScreen("modules", "the Modules tab", "the Home tab", _NAV, off_battle=True),
    # A run's end
    KnownScreen("game_stats", "GAME STATS", "HOME or RETRY", _NAV, _YES),
    KnownScreen("tournament_stats", "TOURNAMENT STATS", "OK", _NAV, _YES),
    # The Tournament: nav leaves only what its own run end or entry opened; one the person opened is theirs
    KnownScreen("tournament_board", "the Tournament leaderboard", _RETURN, _NAV, Resume.PRIZE),
    KnownScreen("tournament_prize", "the Tournament prize", "its free CLAIM", _NAV, Resume.PRIZE),
    KnownScreen("tournament_ticket", "the free ticket reveal", "CLAIM", _NAV),
    KnownScreen("tournament_join", "the Tournament join screen", _RETURN, _NAV),
    KnownScreen("tournament_heat", "the TOURNAMENT HEAT entry dialog", "BATTLE, in nav's own entry", _NAV),
    # Dialogs over Home
    KnownScreen("event_boost_offer", "the EVENT BOOST offer", "its X", _NAV, _YES),
    KnownScreen("update_available", "the UPDATE AVAILABLE dialog", "its X", _NAV, _YES),
    KnownScreen("holiday_calendar", "the Holiday Login Calendar", "its free CLAIM, then its X", _NAV, _YES),
    KnownScreen("calendar_reveal", "the calendar reward", "CLAIM, OK or SKIP", _NAV),
    KnownScreen("welcome_back", "the WELCOME BACK dialog", "Resume", _NAV, _YES),
    KnownScreen("free_ticket", "the Free Ticket dialog", "CLAIM", _NAV, _YES),
    # Popups over the battle
    KnownScreen("coin_bonuses", "the All Coins Bonuses popup", "empty battlefield", Leaver.STRAY),
    KnownScreen("uw_info", "an Ultimate Weapon's info popup", "empty battlefield", Leaver.STRAY),
    KnownScreen("tournament_heat_info", "the TOURNAMENT HEAT box", "its X", Leaver.STRAY),
    # Opened by a routine, from the battle or from Home, and what a claim opens over them
    KnownScreen("relic_box", "an Event relic's info box", "OK", Leaver.EVENT_BOX),
    KnownScreen("reveal", "a reward reveal", "OK or SKIP", Leaver.OVER_OVERLAY),
    KnownScreen("event", "the Event screen", _RETURN, Leaver.OVERLAY),
    KnownScreen("guild", "the Guild screen", _RETURN, Leaver.OVERLAY),
    KnownScreen("daily", "the Daily Missions screen", _RETURN, Leaver.OVERLAY),
    KnownScreen("history", "the Battle History screen", _RETURN, Leaver.OVERLAY),
    KnownScreen("store", "the Store", f"{_RETURN}; from Home, the Battle tab", Leaver.OVERLAY),
    KnownScreen("battle_cards", "the Cards screen", _RETURN, Leaver.OVERLAY),
    KnownScreen("battle_modules", "the Modules screen", _RETURN, Leaver.OVERLAY),
    KnownScreen("store_reveal", "the Store gift reveal", "CLAIM", Leaver.ROUTINE),
)}


def _names(keep) -> frozenset[str]:
    return frozenset(s.name for s in KNOWN_SCREENS.values() if keep(s))


OFF_BATTLE_SCREENS = _names(lambda s: s.off_battle)
NAV_SCREENS = _names(lambda s: s.leaver is Leaver.NAV)  # what screens.identify and nav name: never a popup over the battle
RESUME_SCREENS = _names(lambda s: s.resume is Resume.YES)
PRIZE_RESUME_SCREENS = _names(lambda s: s.resume is Resume.PRIZE)


def may_escape(name: str, *, left: str | None, unstick: bool, from_home: bool) -> bool:
    """The popup escape may leave this screen: `left` is the screen a routine left open, `unstick` the person's leave to
    close whichever is up, `from_home` that the routine had opened its screen from Home."""
    leaver = KNOWN_SCREENS[name].leaver
    if leaver is Leaver.STRAY:
        return unstick or not from_home
    if leaver is Leaver.EVENT_BOX:
        return unstick or left == "event"
    if leaver is Leaver.OVER_OVERLAY:
        return unstick or left is not None
    return leaver is Leaver.OVERLAY and (unstick or left == name)
