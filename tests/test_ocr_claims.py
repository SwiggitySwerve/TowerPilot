"""Rendered reward screens through PP-OCR and the free-claim guards."""
import pytest

from tests import test_ocr_engines as ocr
from towerpilot import screens
from towerpilot.routines import daily, event, guild, store

ppocr_reader = ocr.ppocr_reader


def _read(reader, *labels, glow=False):
    frame = ocr._screen(*labels)
    if glow:
        frame[320:420, 270:370] = (255, 0, 255)  # unlocked weekly chest above the 10
    lines = reader.read(frame)
    # A refusal must exercise the guard, even when the added text is a small price.
    assert sorted(text for _, _, text in lines) == sorted(text for text, _ in labels)
    return frame, lines


@pytest.mark.parametrize("priced", [False, True])
def test_store_gift(ppocr_reader, priced):
    labels = [("FREE", (271, 1600)), ("CLAIM", (255, 1708)), ("REWARDS", (232, 1765))]
    if priced:
        labels.append(("$4.99", (250, 1440)))
    frame, lines = _read(ppocr_reader, *labels)
    state, target = store.store_gift_tile(lines, frame.shape)
    if priced:
        assert (state, target) == ("foreign", None)
    else:
        assert state == "claimable" and target is not None
        assert screens.validate_target("store", target, frame.shape)


@pytest.mark.parametrize("prize, buy", [("15 GEMS", False), ("15 STONES", False), ("15 GEMS", True)])
def test_store_gem_reveal(ppocr_reader, prize, buy):
    labels = [("SKIP", (830, 385)), (prize, (400, 1450)), ("CLAIM", (460, 1980))]
    if buy:
        labels.append(("BUY", (700, 1700)))
    frame, lines = _read(ppocr_reader, *labels)
    target = store.store_reveal_target(lines, frame.shape)
    if prize == "15 GEMS" and not buy:
        assert target is not None and screens.validate_target("store_reveal", target, frame.shape)
    else:
        assert target is None


@pytest.mark.parametrize("price_y, allowed", [(850, True), (650, False)])
def test_free_relic_distance_from_price(ppocr_reader, price_y, allowed):
    frame, lines = _read(ppocr_reader, ("FREE", (50, 550)), ("RELICS", (50, 612)),
                         ("CLAIM", (420, 550)), ("$4.99", (750, price_y)))
    assert (event.free_relic_claim(lines, frame.shape) is not None) is allowed


@pytest.mark.parametrize("total, expected", [(250, [250]), (249, [])])
def test_guild_contribution_threshold(ppocr_reader, total, expected):
    frame, lines = _read(ppocr_reader, (f"Total Contribution: {total}", (100, 550)), ("250", (345, 780)))
    found = guild.detect_guild_claimables(frame, lines)
    assert found["total_contribution"] == total
    assert [threshold for threshold, _ in found["chest_claims"]] == expected


@pytest.mark.parametrize("completed, buy, expected", [(10, False, [10]), (9, False, []), (10, True, [])])
def test_weekly_chest_needs_progress_and_clean_row(ppocr_reader, completed, buy, expected):
    labels = [(f"Completed {completed}/35", (360, 250)), ("10", (300, 480))]
    if buy:
        labels.append(("BUY", (690, 480)))
    frame, lines = _read(ppocr_reader, *labels, glow=True)
    found = daily.detect_daily_missions_claimables(frame, lines)
    assert (found["completed"], found["goal"]) == (completed, 35)
    assert [milestone for milestone, _ in found["chest_claims"]] == expected
