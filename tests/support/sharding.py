"""Split a collected test list over parallel CI jobs."""
from __future__ import annotations

from typing import Sequence, TypeVar

T = TypeVar("T")


def parse_shard(spec: str) -> tuple[int, int]:
    """``"k/n"`` -> (k, n), with 1 <= k <= n."""
    index_text, _, count_text = spec.partition("/")
    index, count = int(index_text), int(count_text)
    if not 1 <= index <= count:
        raise ValueError(f"shard {spec!r} must be k/n with 1 <= k <= n")
    return index, count


def shard_items(items: Sequence[T], index: int, count: int) -> tuple[list[T], list[T]]:
    """(kept, dropped): every count-th item from position index - 1, so neighbouring slow tests land on
    different shards and the n shards together run each item exactly once."""
    kept = [item for position, item in enumerate(items) if position % count == index - 1]
    dropped = [item for position, item in enumerate(items) if position % count != index - 1]
    return kept, dropped
