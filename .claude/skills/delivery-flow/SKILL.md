---
name: delivery-flow
description: How a Tower Pilot feature or fix goes from idea to landed and live-checked - the backlog (tasks/), the queue (tasks/FOCUS.md), one branch and PR per task, definition of done, live checks, and the fork's relation to upstream TaBuPeH/TowerPilot. Load when picking up, filing, ordering or closing work, when asked "what's left", and before anything touching upstream.
---

# Delivery Flow

**Every unit of work is one task file, one branch, one pull request, and one live check. The task file is the only place its state lives.**

## The four places

| What | Where | Rule |
|---|---|---|
| A unit of work: problem, steps, files, context, done criteria | `tasks/[YYYY-MM-DD][Status] Title.task.md` | Format and lifecycle: [pending-tasks](../pending-tasks/SKILL.md). Tracked in git. |
| What is next, in order | `tasks/FOCUS.md` | Links to task files only; no task content is copied there. |
| Evidence for one task (logs, screenshots, review output) | `logs/evidence/<task-slug>/` | Git-ignored and local. The task file links the folder and pastes the finding that matters. |
| Branch and PR mechanics | [git-workflow](../git-workflow/SKILL.md) | `--merge` only; never push to `master`. |

Keep the first two consistent by hand: the filename status matches the header, every open task has a `FOCUS.md` row, and every row's link resolves.

---

## Lifecycle

```
idea / finding -> task file (Open) -> queued in FOCUS.md -> branch + PR (In Progress)
  -> review -> merged -> live check -> task Done (rename)
```

1. **File it.** A finding becomes a task file when [pending-tasks](../pending-tasks/SKILL.md)' rubric says file; otherwise fold it into the current PR. Search `tasks/` first and update an existing task over a near-duplicate.
2. **Queue it.** Add one row to the right `tasks/FOCUS.md` table: *Next* (code work, in order) or *Needs the person* (a live run, visual acceptance or a decision), and bump its `> **Updated:**` date.
3. **Start it.** Rename to `[In Progress]`, branch `feat|fix|test|docs|ci|chore/<slug>` off the current `master`, write the failing test first.
4. **Land it.** One PR to the fork's `master` per task; CI must be green. The PR description links the task file.
5. **Check it live.** Anything that reaches the collector or dashboard is deployed right after its merge, in this order so the tray never runs against newer files: wait until `/api/status` shows no routine, scan or Setup Test running (a live battle keeps running through a tray restart), stop the tray (and its `mumu_worker` and `winocr.ps1` children), fast-forward the live checkout to `master`, then relaunch the tray (the `\TowerPilot Dashboard` scheduled task). `/api/status` `code.stale` must read `false`; the tray also says once when the checkout moves under a running tray. Do branch work in a separate worktree, never in the live checkout. Ad and orbit successes keep their usual rate, or new work stops until the drop is explained.
6. **Close it.** Rename to `[Done]`, set `> **Status:** Done`, add the merge commit and the live-check result, and remove its `FOCUS.md` row (bumping `> **Updated:**`).

---

## Definition of done

1. One purpose, small diff (aim for a few thousand lines, well under 100,000 with fixtures; split regenerated fixtures into their own PR).
2. A test that fails before and passes after, or a stated reason none is possible.
3. Focused tests pass; the verification commands in [CLAUDE.md](../../../CLAUDE.md) pass (`py_compile`, `python -m pytest -m "not ui"`, and `python -m pytest -m ui` for dashboard changes) when shared code moves.
4. Moved recorded fixtures are regenerated through their writers, every moved value explained.
5. One independent review of the final diff; changes to the live collection path or safety rules get a second.
6. Merged with CI green, deployed as in step 5 above if runtime files changed, and checked on the live Dashboard.
7. A conventional-commit PR title, because it sets the version: on merge, `.github/workflows/version.yml` bumps `feat` to minor, `fix`/`perf`/`refactor`/`revert` to patch and `!` or `BREAKING CHANGE` to major, then commits `chore: version X` to master and tags `vX` (the owner, 2026-12-09). Other types bump nothing. Don't bump by hand; a PR that edits `VERSION` itself keeps the version it set. Pull master after a merge before the next branch.

At most two PRs in flight, and only when they touch different files.

---

## Upstream

The fork (`origin`, SwiggitySwerve) and the original (`upstream`, TaBuPeH) no longer share a layout. The fork's content as of 2026-10-29 was merged upstream via upstream PR #28 (into `develop`, merged 2026-12-06). On 2026-11-26 the fork rebuilt itself as `app.py` + `towerpilot/` + `tests/` (fork PR #52), while upstream kept `backend/` and `frontend/`. A merge between them conflicts on every file one side deleted.

The person decided on 2026-12-07 not to open a PR against upstream ("No upstream PR"). There is no routine intake or outbound sync. Touch upstream only when the person asks; a PR there targets `develop`, needs a maintainer approval and runs no CI.

---

## Working rules

- Never stop, restart or touch the emulator (MuMu) or adb; only the dashboard and collector are restarted, as in step 5 of the lifecycle (no routine, scan or Setup Test running). Hard rules: [CLAUDE.md](../../../CLAUDE.md).
- New tests use the offline fakes in `tests/support/fakes.py` and must not open adb (5037) or dashboard (8620) sockets; nothing enforces this.
- Do not edit a tree a long test run or a live process is using; work in a separate worktree when a runner launches from the checkout.

---

## Anti-Patterns

| Wrong | Right | Why |
|---|---|---|
| Remaining work written in a git-ignored `STATE.md`, `docs/` or evidence folder | A task file in `tasks/` that links the evidence folder | Ignored files are invisible to every other clone and session |
| Task details copied into `FOCUS.md` | One link per task in `FOCUS.md` | Two copies diverge on the first status change |
| Status changed in the header but not the filename | Rename the file and edit the header together | The filename is what `FOCUS.md` links and what a search finds |
| Merging or PRing against upstream as routine housekeeping | Leave upstream alone unless the person asks | The fork and upstream are separate codebases since the 2026-11-26 rewrite |

---

## See Also

- [pending-tasks](../pending-tasks/SKILL.md) - task file format, lifecycle and the file-or-fold rubric
- [git-workflow](../git-workflow/SKILL.md) - branch, commit and merge mechanics
- [finish-the-scope](../finish-the-scope/SKILL.md) - mid-task discoveries become task files, not pivots
