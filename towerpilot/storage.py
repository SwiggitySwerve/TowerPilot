"""Atomic file writes shared by the JSON/YAML stores.

Five stores each carried a copy of the same mkstemp + os.replace block.
config.save_config, profiles.ProfileStore, loadouts.AccountStore and
wiki._save_cache now call this module; the battle_menu history writer still
carries its own copy. The table records what each copy does so the
keyword arguments below reproduce every caller's exact bytes.

| Copy (prefix)                      | mkdir parents | fsync | cleanup on error | json kwargs                      | trailing newline |
|------------------------------------|---------------|-------|------------------|----------------------------------|------------------|
| config.save_config (.config_)      | yes (before)  | no    | yes (BaseException) | n/a, yaml.safe_dump text      | whatever yaml emits |
| profiles.ProfileStore (.profiles_) | yes (before)  | no    | yes              | ensure_ascii=False, indent=2     | no               |
| loadouts.AccountStore (.account_)  | yes (before)  | no    | yes              | ensure_ascii=False, indent=2     | no               |
| battle_menu history (.history_)    | yes (before)  | no    | yes              | indent=2, sort_keys=False, ensure_ascii default (True) | no |
| wiki._save_cache (.wiki_cache_)    | yes (before)  | no    | yes              | ensure_ascii=False, indent=2     | no               |

All five use suffix ".tmp", create the temp file in the target's own directory
(same volume, so os.replace is atomic on Windows), write in text mode with
utf-8, and remove the temp file then re-raise on any BaseException. The only
real differences are the prefix and the json.dumps keyword arguments, so
atomic_write_text takes the prefix and atomic_write_json forwards
**json_kwargs to json.dumps (pass ensure_ascii=False, indent=2 to match four of
the five; pass indent=2 alone for history). None of them fsync or append a
newline, and neither does this module. Parent directories are created here;
every caller already does that immediately before writing.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_text(path: str | Path, text: str, *, prefix: str, encoding: str = "utf-8") -> None:
    """Write text to path atomically via a temp file in the same directory."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(text)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: str | Path, obj: Any, *, prefix: str, **json_kwargs: Any) -> None:
    """Serialise obj with json.dumps(**json_kwargs) and write it atomically."""
    atomic_write_text(path, json.dumps(obj, **json_kwargs), prefix=prefix)
