"""CI shards: together they run every test exactly once."""
from __future__ import annotations

import pytest

from tests.support.sharding import parse_shard, shard_items


@pytest.mark.parametrize("count", [1, 2, 4, 7])
def test_the_shards_run_every_item_exactly_once(count):
    items = [f"test_{n}" for n in range(23)]
    kept_lists = [shard_items(items, index, count)[0] for index in range(1, count + 1)]
    assert sorted(item for kept in kept_lists for item in kept) == sorted(items)
    assert max(map(len, kept_lists)) - min(map(len, kept_lists)) <= 1


def test_a_shard_drops_exactly_what_it_does_not_keep():
    items = list(range(10))
    kept, dropped = shard_items(items, 2, 3)
    assert kept == [1, 4, 7] and sorted(kept + dropped) == items


@pytest.mark.parametrize("spec", ["0/4", "5/4", "4", "a/b"])
def test_a_malformed_shard_is_refused(spec):
    with pytest.raises(ValueError):
        parse_shard(spec)
