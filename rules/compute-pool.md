# Compute Pool Rules (rrun / rdocker)

The pool is long-lived shared infrastructure: every agent on every Mac uses it at once. Read this once per
session before heavy `rrun` use. Detail lives in `/docker` (`commands/docker.md`).

## Priority
1. Prod release / hotfix gates and the dev safe-push: one at a time, everything else waits behind them.
2. A branch's pre-push checks.
3. Normal dev tests while building.
4. Full suites and bulk runs: last, and one at a time per window.

Push gates mark their own jobs in code (the prod lane owns that mechanism); never fake a priority. Until it
is live, lower tiers yield: do not start bulk runs while a push gate is waiting.

## Using it well
- Never pin a worker (`--host`) except for a measured comparison or a lane's written push rule; keep off a
  machine with `RRUN_NOT=<name>`.
- Run a command once and wait for its result. Do not launch the same run twice, and do not abandon a run
  mid-setup to retry it: abandoned setups are the pool's biggest waste.
- `fail` = fix your code. `infra` = the pool: rerun once; the same `infra` twice -> `rdocker status`, then
  tell the user. Never count an infra run as pass or fail.
- Push gates stay off lent machines that can leave mid-run (Ethan's Air, Nick's MacBook) and off overloaded
  ones.

## Cleanup
- Remove only containers you started, by exact name. A DB that must outlive 3 h quiet needs
  `--label rdocker.keep=1` + a named volume, or `--label rdocker.ttl=<time>`.
- Workers clean their own caches; never delete files on a worker by hand.
- Never touch the stats project anywhere (hp `/srv`, `/home/omid`, `route2-*` services; mini-a/mini-b run its
  collectors): ask the owner first, always.

## When something is wrong
`rdocker doctor`, then tell the user what it said. The pool steward window (`/line` name `online-docker`)
owns pool fixes: message it with the run id, worker and time instead of working around the pool.
