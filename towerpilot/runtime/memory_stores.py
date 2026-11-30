"""In-memory stores used when GemCollector is constructed without explicit stores."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from towerpilot.battle_menu import BattleHistoryStore
from towerpilot.loadouts import AccountStore
from towerpilot.profiles import ProfileStore


class _MemoryProfileStore(ProfileStore):
    """In-memory ProfileStore used when GemCollector is constructed without an explicit store."""

    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        super().__init__(path=Path("__memory_profiles__.json"))
        self._mem_data: dict[str, Any] | None = None
        self.seed_from_config(cfg)

    def _read_unlocked(self) -> dict[str, Any]:
        return copy.deepcopy(self._mem_data) if self._mem_data is not None else self._empty()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._mem_data = copy.deepcopy(data)

    def seed_from_config(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._mem_data is not None and self._mem_data.get("profiles"):
                return copy.deepcopy(self._mem_data)
            return super().seed_from_config(cfg)


class _MemoryAccountStore(AccountStore):
    """In-memory AccountStore used when GemCollector is constructed without an explicit store."""

    def __init__(self) -> None:
        super().__init__(path=Path("__memory_account__.json"))
        self._mem_data: dict[str, Any] | None = None

    def _read_unlocked(self) -> dict[str, Any]:
        return copy.deepcopy(self._mem_data) if self._mem_data is not None else self._empty()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._mem_data = copy.deepcopy(data)


class _MemoryBattleHistoryStore(BattleHistoryStore):
    """In-memory BattleHistoryStore used when GemCollector is constructed without an explicit store."""

    def __init__(self) -> None:
        super().__init__(path=Path("__memory_history__.json"))
        self._mem_data: dict[str, Any] | None = None

    def _read_unlocked(self) -> dict[str, Any]:
        return copy.deepcopy(self._mem_data) if self._mem_data is not None else self._empty()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._mem_data = copy.deepcopy(data)
