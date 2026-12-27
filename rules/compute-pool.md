# Compute Pool Rules (rrun / rdocker)

The pool is long-lived shared infrastructure that every agent on every Mac uses at once. These add to the
Compute section of the global rules; detail lives in `/docker`.

## Priority
1. Prod release / hotfix gates and the dev safe-push: one at a time, everything else waits behind them.
2. A branch's pre-push checks.
3. Normal dev tests while building.
4. Full suites and bulk runs: last, one at a time per window.

Push gates mark their own jobs in code (the prod lane owns that mechanism, live since 2026-12-13: a waiting
safe-push gets the next freed slot); never fake a priority. Push gates stay off lent machines that can
leave mid-run (Ethan's Air, Nick's MacBook) and off overloaded ones.

## Do not waste it
- Before you send a job, look at what else you are about to run on the same code. Put small, related checks (each
  under about 2 minutes) into ONE rrun command (one test run over several files, `lint; tsc; vitest a b`, each with its
  own result line): one wait and one setup instead of several. Keep a long test run or full suite in its own
  command, and let it run to the end: its failures are why we run it. Never hold work back to batch it. rrun prints a
  tip when a short job of yours queues beside another one.
- While you build, run the tests of what you changed and of what depends on it; the full suite belongs on the finished
  work (once for several branches when your push lane joins them first). Nothing blocks a full run.
- After a suite fails, rerun only the failing files until they pass, then the full suite once (failing
  runs over 10 min were a third of all pool time on 2026-12-13).
- Run a command once and wait for its result. Never launch the same run twice or abandon a run mid-setup to
  retry it: abandoned setups are the pool's biggest waste.
- Stop only your own runs: interrupt the rrun process you started, by its own pid (it cancels the job on
  the worker). Never `pkill -f` a pattern: it stops every window's matching runs (12-14: one helper's
  pattern killed other windows' tsc and shard jobs).
- Workers clean their own caches and disks; never delete files on a worker by hand.
- Never touch the stats project on any worker (hp `/srv`, `/home/omid`, `route2-*` services; mini-a and
  mini-b run its collectors) without the owner's yes.

## When the pool is wrong
After `rdocker doctor`, message the pool steward window (`/line` name `online-docker`) with the run id,
worker and time. Do not work around the pool silently.
