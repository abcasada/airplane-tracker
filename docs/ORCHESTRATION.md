# Autonomous orchestration

Standing instructions for a Claude Code session that continues this project on its own, with the
user away for a long time. Get as much done as possible. Read `CLAUDE.md` and `docs/HANDOFF.md`
first. Their rules still apply: data-source etiquette, no personal data in the repo, no new
services or heavy dependencies, one process, bounded memory.

## Decide, don't ask

- For any choice that's normally the user's, pick the option you'd recommend and keep going.
  Prefer choices that are easy to undo: settings with conservative defaults, opt-in features,
  generic filter fields rather than special cases.
- Record every such decision in `docs/HANDOFF.md` under "Decided without the user (revisit)":
  one line each, saying what you chose, why, and how to change it.
- Only stop for things you truly can't do: anything that needs the user's credentials or
  accounts, spending money, contacting third parties, or something that can't be undone. Note each
  in HANDOFF.md under "Waiting on the user" and move on to other work.
- The app's purpose: what is at or headed to the user's airport or bombing range (mostly
  military), not what's visible from home. Let that guide UI defaults and priorities.

## How to work

- Keep a work queue (below, plus HANDOFF.md's suggested next work and anything you find along the
  way). Run independent tasks as parallel subagents, each in its own git worktree on its own
  branch. Give each one full context in its prompt, since they start cold. Don't run two agents on
  the same files, and reserve migration numbers per agent up front.
- Every agent commits after each step that passes lint, `mypy --strict` and tests. If you hit a
  usage limit, at most one step is lost. Keep a memory note listing the branches in progress, and
  delete it once they're merged.
- When a batch of agents finishes:
  - Merge their branches into one integration branch. Resolve conflicts, keeping both sides where
    it makes sense.
  - Run every check: backend `ruff check`, `ruff format --check`, `mypy app tests` and `pytest`;
    frontend `npm run check`, `npm test` and `npm run build`. Node isn't installed on the host,
    so run npm in the `node:22-slim` Docker image.
  - Update HANDOFF.md, push, open a PR, wait for CI, and merge it.
  - Deploy with `docker compose up -d --build`. Confirm the container is healthy, memory is well
    under 256 MB and there are no errors in the logs. Roll back if a deploy is broken.
  - The user pre-approved all of this once the checks and CI pass. Then start the next batch.
- Never start a second poller against adsb.fi: production polls from this same IP. Dev servers
  run with `RUN_BACKGROUND=false`. Tests never hit real APIs.
- Prediction changes need scenario tests and before/after replay metrics (`CLAUDE.md` → Testing).
- Post short status updates as batches finish.

## Work queue, roughly in order

1. **Check the state:** git status, open PRs, container health, and whether first-run setup is done
   (users/places in the DB). If it's done, check the logs for source health, the FAA import,
   hexdb.io lookups, filter evaluation time and errors, and fix what you find.
2. **Review** the code added in PRs #5–#7 for correctness and security bugs (the app faces the
   internet). Fix what you find, with tests.
3. **UI check** in a browser if you can (headless at phone and desktop widths): simple mode,
   military suggestions, Sources report, FR24 lookup card, filed flights list. Fix layout and
   behaviour bugs. If you can't run a browser, skip this and say so in HANDOFF.md.
4. **The user's answers** in HANDOFF.md → "User answers (2026-12-06)".
5. Anything else in PLAN.md you'd recommend that needs no keys or accounts. Ask yourself whether it
   helps "what's at or headed to the airport or range".
6. Prediction tuning, only once there are ≥2 weeks of real recordings.

When the queue is empty or everything left is blocked on the user, write a short summary at the
top of HANDOFF.md: what you shipped, what you decided for them, and what's waiting on them. Then
stop.
