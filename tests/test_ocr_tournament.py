"""Synthetic tournament frames through PP-OCR and the menu tap allowlist."""
import cv2
import numpy as np
import pytest

from tests import test_ocr_engines as ocr
from towerpilot import screens

ppocr_reader = ocr.ppocr_reader


def _identify(reader, *labels, dialog=False, evidence=""):
    """Check the changed text reached the guard so an OCR miss cannot pass a refusal test."""
    frame = np.full((2560, 1080, 3), (60, 40, 30), np.uint8)
    if dialog:
        cv2.rectangle(frame, (117, 862), (961, 1696), (255, 255, 255), 3)
    for x, y, text, *scale in labels:
        cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale[0] if scale else 1.4,
                    (255, 255, 255), 3, cv2.LINE_AA)

    reads = []

    def read(crops):
        batch = [" ".join(text for _, _, text in reader.read(crop)) for crop in crops]
        reads.extend(batch)
        return batch

    screen = screens.identify(frame, ocr_fn=read)
    assert not evidence or any(evidence in text for text in reads), reads
    return screen


_BOARD = [(60, 155, "TOURNAMENT"), (230, 2465, "Tap To Return To Game")]


@pytest.mark.parametrize("rank", [12, 13])
def test_finished_prize(ppocr_reader, rank):
    screen = _identify(ppocr_reader, *_BOARD, (180, 500, f"You finished rank {rank}"),
                       (60, 1905, "Your prize for", 1.1), (60, 1970, "reaching rank 12", 1.1),
                       (60, 2040, "in the tournament", 1.1), (440, 1905, "Rank Gems Stones", 1.0),
                       (810, 1905, "11-15 230 40", 1.0), (440, 2190, "CLAIM"),
                       (180, 2340, "Tournament ID: ABCDEFGH"), evidence=f"You finished rank {rank}")
    assert screen.name == "tournament_prize"
    assert set(screen.targets) == ({"claim"} if rank == 12 else set())
    if rank == 12:
        assert screen.facts["tournament_id"] == "ABCDEFGH"


@pytest.mark.parametrize("extra", ["", "BUY"])
def test_free_ticket_dialog(ppocr_reader, extra):
    screen = _identify(ppocr_reader, (60, 155, "BATTLE"), (320, 980, "Free Ticket"),
                       (180, 1110, "A new tournament is open,", 1.3),
                       (180, 1200, "take a free ticket to compete", 1.3),
                       (260, 1290, "for great prizes"), (440, 1420, extra), (440, 1570, "CLAIM"), dialog=True, evidence=extra)
    assert set(screen.targets) == (set() if extra else {"claim"})
    if not extra:
        assert screen.name == "free_ticket"


@pytest.mark.parametrize("count, extra", [(1, ""), (2, ""), (1, "BUY")])
def test_ticket_reveal(ppocr_reader, count, extra):
    screen = _identify(ppocr_reader, (830, 390, "SKIP"), (390, 1480, f"{count} TICKET"),
                       (420, 1680, extra), (420, 1980, "CLAIM"),
                       evidence=extra or f"{count} TICKET")
    if count == 1 and not extra:
        assert screen.name == "tournament_ticket" and set(screen.targets) == {"claim"}
    else:
        assert not screen.targets


@pytest.mark.parametrize("timer", ["15h 3m", ""])
def test_pre_join(ppocr_reader, timer):
    screen = _identify(ppocr_reader, *_BOARD, (230, 300, "THE TOURNAMENT"), (160, 580, "Join a tournament"),
                       (340, 1260, "First Prize"), (340, 1360, "Gems 425"), (340, 1460, "Stones 180"),
                       (300, 1560, "View All Prizes"), (420, 2210, "BATTLE"), (180, 2340, f"Time left to join: {timer}"))
    assert screen.name == "tournament_join"
    assert set(screen.targets) == ({"battle", "return"} if timer else {"return"})
    assert screen.facts["join_left_sec"] == (15 * 3600 + 3 * 60 if timer else None)


@pytest.mark.parametrize("extra", ["", "$4.99"])
def test_heat(ppocr_reader, extra):
    screen = _identify(ppocr_reader, (240, 530, "TOURNAMENT HEAT"), (180, 800, "Heat"),
                       (600, 800, "Overheat"), (420, 1500, extra), (420, 2120, "BATTLE"), evidence=extra)
    assert set(screen.targets) == (set() if extra else {"battle"})
    if extra:
        assert screen.facts["tournament_offer"]
    else:
        assert screen.name == "tournament_heat"
