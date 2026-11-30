# Agent instructions

Project rules live in [CLAUDE.md](CLAUDE.md). Read it first — every hard rule applies to every agent.

- Skills live in `.claude/skills/<name>/SKILL.md` (indexed in `.claude/skills/trigger-map.md`). `verify-never-infer` is mandatory before stating any factual claim about code, data, or process state.
- Verification: `python -m py_compile app.py` plus every `.py` under `towerpilot/` recursively, then `python -m pytest -m "not ui"` from the repo root (and `python -m pytest -m ui` for dashboard changes). All tests run offline with no device required.
- Machine state (`config.yaml`, logs, screenshots) never enters git — see `.gitignore`.
