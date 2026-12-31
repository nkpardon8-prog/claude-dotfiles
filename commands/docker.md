---
description: Remote Docker on the fleet's always-on Docker host (the `home` machine in scripts/rdocker/fleet.json), still called "the mini" throughout (rdocker). Plain `docker` / `docker compose` on this laptop already run on the mini over Tailscale, with published TCP ports mirrored to laptop localhost, and a janitor cleans up after agents — so use docker normally. Heavy DB test jobs (`npm run test:db` and similar) run code + DB together on the mini via `rrun <cmd>`, usually rewritten automatically by a hook. Invoke this BEFORE starting test databases or other containers (it has the database playbook: ports, readiness, lifetime labels, keeping data), when docker errors / hangs / "cannot connect" / refuses with "cannot tell where … lives" or "not a throwaway container", when a container port on localhost is unreachable, to check where a container runs, to switch remote/local mode, or to set up / repair the mini Docker host.
---

# /docker — Docker on the fleet's Docker host, transparently

**Arguments:** `$ARGUMENTS` (optional: `status`, `doctor`, `clean`, `use <mode>`, `where <name>`, or plain English).

**Naming:** the Docker server is the fleet's Docker host: the machine with the `home` role in
`scripts/rdocker/fleet.json` (the source of truth for which machine that is). This file and `rdocker`
output still call it "the mini", and "the laptop" means the Mac you are on. Every Mac is a client.

**The host is `trialvm` since 2026-12-30** (hp is down; what ran on hp is still on hp's disk). It started empty and is also
a pool worker. That machine takes logins through Tailscale's own ssh, which forwards only sockets in the user's own
folders, so a user unit there (`server/rd-docker-relay.service`, `.py`) offers Docker on `/run/user/1001/rd-docker.sock`
and each client Mac's `~/.config/rdocker/config.json` has that path as `remote_socket`. To move the host: the `home` role
in fleet.json, `IS_HOME=1` in the machine's `/etc/rdocker/tune.conf` (else its cleaner prunes agents' stopped containers),
`live-restore` in its `/etc/docker/daemon.json`, then on every client Mac `ssh_hostname`, `host_ip` and `remote_socket`
(`/var/run/docker.sock` on a machine with ordinary sshd) and `rdocker sync-fleet`.

**Running ON the Docker server (the fleet's Docker host)?** (`~/.local/bin/docker` missing.) Then docker is
its own local engine and nothing here routes it: no shim, no port mirrors, no `rrun`, no `rdocker`
command. Use docker normally. The Macs' janitor still sweeps this engine, so a DB that must survive
3 h of quiet needs `--label rdocker.keep=1` + a named volume (or `rdocker.ttl=...`), as below.

## The mental model

The laptop (16 GB) offloads container CPU+RAM to the always-on **Docker host** (ssh alias `macmini-docker`, a name kept from when it was a Mac; the current host is the `home`
machine in `scripts/rdocker/fleet.json`; earlier Mac hosts are now clients with Colima stopped). It is the ONLY Docker engine; images run natively as linux/amd64, so an arm64-only image will not run. Normally agent/test-runner
CPU stays on the laptop and only the containers move. **Heavy test jobs** (test runner + its DB) move
whole: `rrun <cmd>` runs the command itself on the mini next to its DB, usually without asking (a hook
rewrites known heavy commands) — see "Heavy test jobs on the mini" below.

- `docker` on PATH is a **shim** (`~/.local/bin/docker` → `scripts/rdocker/docker-shim`). Each call is
  routed: normal work → **mini**; laptop-only needs → **laptop Docker Desktop** (started on demand and
  used only once `docker info` answers; quit after 15 idle min = no running laptop container, no live
  shim using it, no laptop-routed command for 15 min — laptop containers are fallback-pinned first so
  later commands still find them). Every rdocker notice goes to **stderr** (`rdocker: ...`), never stdout.
- One SSH ControlMaster carries the mini's Docker socket **and** every port mirror. Each TCP port a mini
  container publishes appears on the laptop's `127.0.0.1` and `[::1]` **at the same number**.
  `docker run -d`, `start`, `compose up` return only after the mirror is live.
- A launchd agent (`com.rdocker.forwarder`) follows `docker events`, re-checks health every 15 s,
  self-heals the tunnel / Tailscale / the mini engine, and runs the **janitor** every 10 min (as a
  detached, flock-guarded `rdocker janitor-run` / `kick` job, so a hung job never stalls it). It
  re-execs itself when the code on disk changes, but only if the new code imports cleanly.
- Tailscale carries only traffic to the user's own devices (no exit node), so the laptop's normal
  internet is unchanged. Nothing to switch on: Tailscale launches at login, and the forwarder restarts
  it if it is ever stopped.

**Use `docker` exactly as normal.** Never add `--context`, set `DOCKER_HOST`/`DOCKER_CONTEXT`, or swap
`localhost` for the mini's hostname — each deliberately bypasses routing.

**One laptop only.** Install rdocker on exactly one laptop: a second install would janitor and mirror
the first one's containers on the same mini.

**SDK callers bypass the shim.** dockerode, docker-py, testcontainers and anything that talks to a Docker
socket or calls docker by absolute path (not via PATH) get no routing: they use whatever the global
docker context points at (the daemon keeps it on `mini` while the mini is healthy). The daemon still
mirrors their published ports, but only after the fact (event-driven, not before the call returns).

## Database playbook (for agents)

> **Label every DB you need to outlive a pause.** The mini janitor **stops any running container with
> no traffic and no open connection for 3 h** (then removes it 24 h after it stops). A dev/test DB you
> come back to tomorrow, or one that sits quiet while you wait on a user, will be gone unless it carries
> a lifetime label:
> - `--label rdocker.keep=1` **plus a named volume** (label the volume too) — never idle-stopped, never
>   removed by the janitor; for data you care about.
> - `--label rdocker.ttl=<30m|6h|2d>` — lives exactly that long (the idle rule does not apply), then is
>   removed even if running; for throwaways that must survive a quiet spell.
>
> No label = the 3 h idle stop applies. See step 4. A janitor-stopped container is **started again
> automatically** the next time you `exec`/`cp`/`attach`/`top`/`port`/`logs -f` it (one stderr line
> `rdocker: restarted <name> (the janitor stopped it after 3 h idle)`) — but it is removed 24 h after the
> stop, so label anything you need longer. A `--rm` container is **deleted** by its idle stop and cannot
> be restarted.
>
> **On the laptop too:** a throwaway container the shim puts on laptop Docker Desktop (fallback, slow
> mini, `RDOCKER_MODE=local`, bind mount, `--network host`) gets `rdocker.placed=laptop-throwaway` and
> the laptop janitor applies the same idle/24 h/ttl rules to it. To keep a laptop DB, give it
> `--label rdocker.keep=1` **and a named volume** (that also makes it non-throwaway, so it is never
> stamped), or `rdocker pin` it.

1. **Publish on loopback, let Docker pick the port, read it back:**
   `docker run -d --name <proj>-<purpose>-<rand> -e POSTGRES_PASSWORD=postgres -p 127.0.0.1::5432 postgres:17`
   then `docker port <name> 5432` → connect to `127.0.0.1:<port>` / `localhost:<port>`. Fixed ports
   (`-p 127.0.0.1:55433:5432`) also work if that port is free **on the laptop**; localhost-only safety
   guards keep passing. Port details: see "Ports" below.
2. **Wait for readiness, don't sleep:** `until docker exec <name> pg_isready -h 127.0.0.1 -U postgres -q; do sleep 1; done`
   (MySQL: `mysqladmin ping`; Redis: `redis-cli ping`). The port answers before the DB accepts queries.
3. **Seed / migrate by streaming, not bind-mounting:** `docker exec -i <name> psql -U postgres -v ON_ERROR_STOP=1 < migration.sql`
   or `docker cp file.sql <name>:/tmp/ && docker exec <name> psql -f /tmp/file.sql`.
   A bind mount (`-v ./init.sql:/docker-entrypoint-initdb.d/...`) forces the container onto the *laptop*.
4. **Say how long it should live** (the janitor enforces it):
   - throwaway test DB → `--rm` and/or `--label rdocker.ttl=2h` (`30m`, `6h`, `1d`) — removed when
     the TTL passes, even if still running; never idle-stopped before that.
   - keep across days (dev/preview DB with data you care about) → `--label rdocker.keep=1` **and a
     named volume** `-v <proj>-pgdata:/var/lib/postgresql/data`. Label the volume too:
     `docker volume create --label rdocker.keep=1 <proj>-pgdata`.
   - no label → normal lifecycle below: **stopped after 3 h quiet**, removed 24 h later.
   Throwaway shape also matters when the mini is down: only throwaway containers fall back to the laptop.
5. **Clean up what you start:** `docker rm -f -v <name>` (the `-v` drops its anonymous volume). Then the
   mirror disappears within seconds.
6. **Speed:** each query pays the laptop↔mini round-trip (~1-5 ms at home; ~75 ms measured away from
   home, 50 sequential queries = 3.6 s). Prefer one `exec -i ... < file` over many small round-trips.
   A **query-heavy test suite** or a chatty write-heavy backend (row-by-row ORM writes, statement/lease
   timeouts) should not talk to a mini DB across that link: run the whole job on the mini with
   `rrun <cmd>` (next section; the known `test:db` commands are routed there automatically). Don't
   reach for `RDOCKER_MODE=local` for those.
7. **Repo policy + run-local Postgres lane (`rr_pg_lanes` in rd_common; today one repo: DAVID, top-level
   package.json name `david`).** For EVERY rrun command of such a repo, whatever it runs:
   - no env file reaches a worker's checkout: `.env*` (except `*.example` / `*.sample` / `*.template`) is left out
     of the overlay, and the push itself (rrun's and the warmer's) is refused, exit 65 needs-human, when one is in
     the index, in the commit pushed or in a base commit pushed with it; the worker re-checks its whole mirror
     before installing. Known limit: older commits reachable from those are not scanned, so a secret once
     committed can sit as a git blob in our own worker's bare repo; it is never checked out or sourced.
   - no `*DATABASE_URL*`, `PG*`, `TWILIO_*`, `RETELL_*`, `OPENROUTER_*` or `SEED_ALLOW_REMOTE` variable you pass is
     forwarded (names noted, never values), and a command whose argv sets one (`NAME=value`, also via `env`) is
     refused, 65. A repo's own committed scripts are its code: they are not inspected.
   - every command gets a fresh Postgres unless it is a proven tsc form above (unknown = Postgres). Before the
     command starts: `postgres:16-alpine` on the worker (`rr-pg-<run id>`, tmpfs data, published on 127.0.0.1
     only), `DATABASE_URL=postgres://david:${password}@127.0.0.1:<port>/postgres` (the lane's throwaway password is `david`), `pnpm db:migrate`, `pnpm
     db:provision` (output to a log; only a redacted tail if it fails: exit 79, class fail), then
     `DATABASE_URL_APP` must read exactly `postgres://david_app_login:${pw}@127.0.0.1:<that port>/postgres` or the
     run is refused (65). `MESSAGING_TRANSPORT=CALL_TRANSPORT=echo`. The container is removed by its id at the end,
     pass or fail. The app password is generated per run, exists only inside that container (loopback, tmpfs)
     and dies with it, so test output is relayed as is. Type the normal command (`pnpm --filter @david/hammer
     exec vitest run src/x.test.ts`); `rrun --where` shows `run-local postgres:16-alpine`.
8. Other engines (MySQL, Redis, Mongo, MinIO, ClamAV, ...) behave the same. `docker build`
   (incl. `--platform linux/amd64`) runs on the mini.

## Heavy test jobs on the mini (`rrun`)

`rrun [-e NAME[=VALUE]]... [--] <command> [args...]` (same as `rdocker run ...`) runs the command **on the
mini**, in a mirror of the current git worktree, so the test runner and its DB sit on the same machine
(measured: a 15-test DB file went from 673 s split across the link to ~12 s). Output streams back, the
exit code is the command's own unless rrun itself decided the result (see **Exit codes and result
classes** below: the line `rrun: <class> (...)` right after the output always says which), Ctrl-C works
(1st: interrupt the remote command; 2nd: kill it; 3rd: drop the connection).

**Heavy dev work runs on the compute pool automatically - just type the normal command.** A
`PreToolUse` hook (`scripts/hooks/rrun-route.py`) rewrites every heavy one-shot dev command an agent
types into `rrun <cmd>`, and rrun picks the best worker in the pool (the worker machines listed in
`fleet.json`) and falls back by itself. The hook covers the common commands
listed below; for any other heavy command, prefix `rrun` yourself (`rrun <cmd>`). Do not look for
another way to get compute. `rrun --where <cmd>` shows which worker it would pick and why.

**Do not pick the worker.** Unpinned, the pool places each job where it should finish soonest, re-plans while
it waits and moves it when another worker frees up or its line is over twice as fast (the job keeps its place by age). A pin throws all of that away: the job can only wait for
that one worker, even while others sit idle.
- **Keep off a worker:** `rrun --not NAME[,NAME]` or `RRUN_NOT=NAME[,NAME]` (name or ssh alias; works as a
  prefix on a hook-rewritten command too: `RRUN_NOT=hp npm test`). It affects only the command that carries
  it - nothing is stored, no other window changes - and the pool still picks, waits and moves among the rest.
  A name no fleet machine has, a list that leaves no worker, or one naming the `--host` worker exits 2. It
  keeps pool workers out, and a cached result (either tier) made on a worker it names is not replayed: the
  run goes to the rest. A run that never reaches the pool (another cached result, a local run or fallback on
  this machine) is as without it, and such a run starts no background warm. `--jobs` / `--bench` ignore it.
- **Pin (`rrun --host NAME`, `RRUN_HOST`)** only when the result must come from that machine (a lane's push
  rule, a measured comparison), for that command; never carry a pin into a handoff or a helper's prompt as a
  standing rule. A pinned job that has to wait says so.

- **Automatic (what is rewritten):** one-shot type-checks, tests, lint and DB jobs, in a git repo:
  - `npx [--prefix X] tsc` with `--noEmit`, or with `-p`/`-b` configs that all set `"noEmit": true`
    (an emitting `tsc` stays here: its output would land on the worker);
  - `npx vitest run ...` (any files), `npx jest ...`, `npx eslint ...`, and the same through
    `./node_modules/.bin/<tool>` or an absolute `/.../node_modules/.bin/<tool>` inside the worktree
    (rewritten relative to the cwd, e.g. `rrun ./node_modules/.bin/tsc ...`: the laptop path does not
    exist on the worker). Only for a `node_modules` rrun installs there (the nearest npm lockfile dir
    at or above the cwd, or from the repo root a first-level package with its own npm lockfile); any
    other path (`/usr/local/bin/vitest`, another repo, a dir with no lockfile) stays here;
  - dentall's two big generators (3-4 GB): the demo generator (`npm [--prefix client] run gen:demo-endpoints`,
    `node [client/]scripts/gen-demo-endpoints.mjs`; rrun installs `server/`'s packages for it) and
    `node scripts/route-matrix-extract.mjs`. Their checks go as typed. Their exact writing forms (no argument;
    `--write-baseline`) go as `rrun --outputs <every file they write> ...` (`GENERATORS` in the hook), so the files
    come back; any other writing form stays here. Inside your own script or an `rrun bash -c '...'` nothing is
    added: name the files yourself;
  - `npm test` / `npm t` / `npm run test*` / `typecheck*` / `type-check*` / `lint*`, when package.json
    defines the script and its body does not watch, serve, fix or write files;
  - `npm run build` in a package dir `rr_outputs` maps (rrun copies the output back; a shell line that also runs
    tests or checks goes to the pool too, its build output stays there without `--outputs`), and everything in
    `rr_route_patterns`: `npm [--prefix X] run test:db[:rls]`, `release:rehearse:migrations`,
    `node .../test-with-db.mjs`, `check:db-all`, `node .../run-guard-tier.mjs`,
    `check:server-test-typecheck`, `tsc ... --noEmit`, a whole `vitest run` / `jest` suite, `eslint .`,
    `node --max-old-space-size=NNNN`, and **by category** every `check*` / `lint*` / `typecheck` /
    `verify*` and `test:*` npm script (not e2e / playwright / browser / watch ones, nor a bare `:ui` segment
    like `check:ui`; `check:ui-*` names such as `check:ui-mirror-coverage` are checks and count).
  - **pnpm** (2026-11-13; every pnpm repo, not only DAVID: workers install a pnpm lockfile with `pnpm install
    --frozen-lockfile` through corepack). ONLY these exact shapes, judged on the shell-decoded words, with
    nothing before them and no quoting: `pnpm [-r|--recursive] typecheck`, `pnpm typecheck` (in a package),
    `pnpm --filter|-F <pkg> test|typecheck`, `pnpm --filter <pkg> exec vitest run [args]`, and in a package
    dir `pnpm exec vitest run [args]` / `npx vitest run [args]` / `vitest run [args]` (rewritten `rrun pnpm exec
    vitest run ...`). [args] = test file paths, `-t` / `--testNamePattern <name>`, `--reporter=<x>`. A script
    form reads only the target package's script, which must be exactly `vitest run [files]` or `tsc --noEmit
    [-p X] [--pretty false]`, with no pre/post script. Anything else (root scripts, `pnpm lint`, `-u`,
    `--`, an assignment, a wrapper) runs here; prefix `rrun` yourself if you want it on the pool.
  - Prefixes and plumbing are kept: `cd x && npx tsc --noEmit` -> `cd x && rrun npx tsc --noEmit`;
    `FOO=1 npx vitest run a` -> `FOO=1 rrun -e FOO npx vitest run a` (values stay an env prefix, never in
    rrun's argv; `RRUN_*`/`RDOCKER_*` only configure this side; `RDOCKER_MODE=local` is dropped); pipes
    and redirects after the command (`| tail -20`, `> log 2>&1`) still run here on the streamed output;
    each heavy segment of a `&&` / `;` chain is rewritten on its own; `timeout N` / `time` / `nice` /
    `caffeinate` stay outside rrun; `bash -c '<script>'` (single-quoted) has its script routed by the
    same rules.
  - **Since 2026-11-13** (the gaps in `tmp/research/2026-11-13-local-compute-leaks.md`, dentall first;
    hardened after review the same day: every rule below fails closed):
    - `node [--max-old-space-size=N] <file.mjs> [args]` when a `check*` / `lint*` / `typecheck*` /
      `verify*` / `test*` script in this repo's package.json runs exactly that file, with a body that is
      ONLY `node [that flag] <file>` (dentall's `node scripts/check-update-record.mjs`, a selftest a
      check script names). Never with an `UPDATE_*=` prefix on the command. A file no package.json
      script names (a one-off selftest the guard tier runs) stays here, except the paths in `NODE_ALLOW`
      (the two generators above).
    - Script names: the name veto (watch / dev / serve / e2e / ui / fix / update / snap / coverage /
      cov / debug / inspect / install ...) applies to EVERY script. Exempt only an exact list of
      dentall checkers (`CHECKER_ALLOW` in the hook: `check:update-record`, `check:rls-coverage`,
      `check:tenant-context-coverage`, `check:ci-entrypoints`, `check:patient-link-origins` ...) whose
      body is exactly `node [--max-old-space-size=N] scripts/check-<x>.mjs`. A checker-category body (`check*` / `verify*` /
      `lint*` / `typecheck*`) may not use `--inspect*`, `c8`, `nyc`, `--coverage`, `--update`, `-u`,
      `--watch` or set ANY `VAR=` first (so `check:update-record:strict` stays here). A script whose
      name or body says build, or that runs (`npm|pnpm|yarn|bun [flags] run|run-script [flags] <x>`,
      every flag on both sides skipped, 3 levels) one that does, only ever meets the build rule
      (`rr_outputs`), never a checker path. A runner call in a body that cannot be followed fully
      (`npm exec`, `npx <not tsc|vitest|jest|eslint>`, `npx tsc -b`, a missing script, a runner behind
      `cross-env` / `timeout`) counts as a build too (fail closed). ANY script body (test scripts
      included) with `-u`, `--update`, an `UPDATE_*=` or `*SNAPSHOT*=` assignment, or a word naming
      this Mac stays here.
    - A `$(...)` / backtick, in an argument or an earlier segment (`f=$(git ls-files | grep x) &&
      npx vitest run $f`), ONLY when it is exactly `git diff --name-only [refs/paths]`, `git ls-files
      [patterns]` or `find <relative dirs> [-name|-path|-type X]...`, piped only into `grep [-v|-E|-F]
      <pattern>`, `head [-n N]`, `tail [-n N]`, `sort [-u]` or `uniq`. Never with `$`, a backtick, `~`,
      `..` (so `origin/dev...HEAD` stays here: use `origin/dev HEAD`), an absolute path (quoted too),
      sed / awk / cat / xargs / echo: it expands here before rrun, and a laptop path does not exist on
      the worker.
    - A heredoc line that carries the run: `cat > x.test.ts <<'E' && npx vitest run x.test.ts` (body after).
    - An earlier `export A=b` / `export A` and `source f` / `. f` are forwarded: `export A=b && npx
      vitest run a` -> `export A=b && rrun -e A npx vitest run a`. A sourced file is read now and may hold
      only comments and `[export ]NAME=value` lines with plain or quoted, `$`-free values; its exported
      names (all of them after `set -a`) get `-e`. A file named `.env*`, or one exporting a name that
      matches TOKEN / SECRET / KEY / PASSWORD / PASS / AUTH / CREDENTIAL / DATABASE_URL / PG*, stays
      here (secrets are never copied to a worker). Never forwarded, in a prefix, export or file:
      `PATH`, `HOME`, `TMPDIR`, `NODE_OPTIONS`, `NODE_PATH`, `DYLD_*`, `LD_*`, shell-special names (the
      command stays here); `RRUN*` / `RDOCKER_*` configure this side.
- **Never rewritten (they run here, as typed):** watch / interactive runs (bare `vitest`, `--watch*`,
  `-w`, `jest --watch`, `tsc -w`, `--ui`); dev servers (`npm run dev`, `npm start`, `vite`,
  `vite preview`, `next dev`, scripts named `dev` / `start` / `serve` / `preview` / `watch`); installs
  (`npm install` / `ci` / `add`); browser / e2e scripts (`e2e`, `playwright`, `browser`, `:ui`);
  runs that write files you then read here (`--coverage`, `--fix`, `-u` / `--update`, `--outputFile`,
  `eslint -o`, `--outDir`, an emitting `tsc`, `lint:fix` / `format` / `coverage` scripts); builds rrun
  would not copy back (`vite build`, `pnpm build`, `npm run build:*`, an unmapped package dir);
  `yarn` / `bun` and yarn / bun projects; any pnpm command that is not one of the exact shapes above; bare
  `tsc` / `vitest` / `eslint` / `jest` in an npm project (a worker's PATH has no `node_modules/.bin`; use `npx`);
  `ssh ...`, `docker ...`, a heavy command INSIDE a heredoc body, a substitution that is not one of the
  relative-output shapes above (or sits in the head, an env prefix, or inside double quotes), a command
  fed by a pipe, an unknown cwd (`cd $D`) or no git repo; an earlier segment that sets shell state the
  hook cannot forward (`declare`, `set -o allexport`, `setopt allexport`, an `export` inside `if`, a
  sourced file with commands or `$(...)`, or one an earlier segment may write, a bare `FOO=1;` to an
  exported name); an assignment value beyond `[A-Za-z0-9_./:@%+,=-]`; **any word naming this Mac**
  (`localhost`, all of `127.0.0.0/8` incl. `127.1` / `127.0.1`, `0.0.0.0`, `0` as a host (`http://0:3000`,
  `0:3000`, `--host 0`, `HOST=0`), `::1` / `[::1]`, `host.docker.internal`, any case, anywhere in the command:
  arguments, prefixes, `export` values, substitutions; also in a sourced file or an npm script body: a
  DB on a mirrored laptop port or a local dev server, which a worker cannot reach); `--inspect`
  anywhere; a command over 8 KB (left alone before any parsing); whitespace other than space/tab. When the hook is unsure it leaves the whole command alone, and it never breaks a
  command: any internal error passes it through unchanged.
- **Small checks run on the agent's own Mac** (`rd_small.py`): a check whose measured p90 is at most `rr_small_s`
  (60 s) and under `rr_small_mb` (1024 MB) in `small_checks.json` (from the workers' runs.log, at least 5 runs, read-only
  checks of the listed repo only). `rrun` still starts it, prints its result line (`on local`) and logs `small_mb`. It goes to the pool
  instead (route.log `small_skip=<why>`) when this Mac is short of memory, writing to swap now or its processor is
  full and stays so for 3 minutes (it waits that long for the Mac to calm down), when 4 already run here and none ends within 20 s, when `node` or a package it needs is missing, or when 2 of its last 5 runs here went over the memory limit or twice the time (7 days).
  One over 10 s or 400 MB has stricter limits: two at a time, started only with 15 GB of storage and 40 % of memory free and
  at most 3 GB of swap in use; every 3 s it is looked at again and stopped (the pool starts it over, `small_skip=stopped:...`) when
  storage falls under 12 GB, swap passes 4 GB, memory gets short or it uses twice its limit.
  `RRUN_STRICT=1` or a pin always means the pool; `"rr_small": 0` in config.json turns it off on a Mac;
  `rrun --where <cmd>` says which it is.
- **Opt out:** `RRUN=0 <cmd>` (the hook skips it, and `rrun` itself then runs locally). The hook also
  skips commands containing `real-od/`, `doctor-drive` or `--approve=browser`.
  **When `RRUN=0` is right, and when it is not** (2026-11-13: agents typed it 606 times in 3 days,
  238 on heavy commands; most cases needed no opt-out):
  - Right: the run must reach something only this Mac has (a DB or server on a `localhost` port, the
    owner's Chrome, real-od), it writes files you then read here (`prisma generate` into the local
    `node_modules`, a deliberately swapped local `node_modules`), or the owner said so. A localhost
    value in the command itself is already kept here by the hook; you need no `RRUN=0` for that.
  - Not needed: one or two test files (they route fine, and a repeat is a cache hit); a run "while
    another rrun is running" (up to 3 runs per worktree run at once: worktree lanes, below); a rerun "to
    see the full error" (rrun streams the same output and exit code); a mutation / red-first loop (the
    edited file travels with the run).
  - After an rrun failure: read its last line. `rrun: fail` is the command's own result: fix the code,
    do not switch to `RRUN=0`. `rrun: infra` / `needs-human` (exit 72-78): rerun once, then `rdocker
    doctor`; a pnpm repo failing with exit 127 and `pnpm: not found` was a worker setup gap (none
    seen since 2026-11-13 09:31): report it rather than opting out.
  - Do not write `RRUN=0` into subagent briefs or sourced env files as a default: name the exact case.
- **npm shim (catches scripts):** only a TOP-LEVEL npm (parent is a shell) is routed - npm spawned by a
  node runner / git hook / another npm script stays local (the parent job is the routed unit; 150 tiny
  `check:x` round trips cost more than they save). `rdocker install` also links `~/.local/bin/npm` (first on PATH) to
  `scripts/rdocker/npm-shim`: `npm [flags] run test:db|test:db:rls|release:rehearse:migrations|check:db-all|check:server-test-typecheck ...`,
  and a whole `npm test` / `npm run test` (no file args after `--`; with files it stays local) from
  ANYWHERE - a script, `bash -c "..."`, a subagent, a Makefile - becomes `rrun npm ...`, even with
  `RDOCKER_MODE=local` set. Every other npm call execs the real npm untouched. Skipped for `RRUN=0`, the
  hook's skip markers, on the mini, and inside rrun's own laptop fallback (it sets `RRUN=0`).
- **Wrappers:** `heavy-slot.sh <cmd>` (a laptop-only queue) is dropped - the job runs on the mini, which
  has its own slots. `timeout N` / `time` / `nice` / `caffeinate` stay outside: `timeout 600 rrun npm ...`.
  A `bash -c '<script>'` (single-quoted, only output redirects after it) has its script routed by the
  same rules, `RDOCKER_MODE=local` inside it included; a double-quoted script is left alone.
- **Safety net:** if a heavy npm script starts a container without going through `rrun`, the shim puts
  that container on the laptop (fast, instead of the slow split) and prints one hint to use `rrun`.
- **Hook decision log (2026-11-13):** `~/.local/state/rdocker/hook.log` (under `RDOCKER_HOME` when set),
  one JSON line per heavy-looking Bash command the hook sees: `t`, `sid` (the session id), `d` =
  `routed` / `local` (judged, kept here) / `skipped` (a gate before judging), `why` (a short code:
  `ok`; `marker:RRUN=0`, `already-rrun`, `remote`, `worker`, `no-rrun`; `not-heavy`, `node-script`,
  `script-veto`, `script-body`, `build`, `update-env`, `env-deny`, `state-secret`, `inspect`,
  `too-long`, `watch`, `veto-flag`, `tsc-emits`, `subst`, `subst-head`, `state`,
  `local-url`, `env-value`, `pipe-target`, `unsure-quoting`, `unsure-segment`, `head`, `no-git`,
  `cwd-unknown`, `lockfile`, `pnpm-shape`, `error:<Type>`; Codex's `--codex` hook adds
  `codex-read-only`, `codex-no-network`, `codex-state-read-only`, `codex-no-context`,
  `codex-no-transcript`, `codex-<other sandbox type>`...), `cwd` and the command (URL userinfo,
  every `NAME=value` value, auth tokens and secret headers, `--password` / `--api-key` / `--token`
  values and `curl -u user:pw` redacted; only the first line of a command with a heredoc; cut at 300
  chars). 0600, rotated to `hook.log.1`
  past 5 MB; a failed write never changes or blocks the command. `jq -r .why hook.log | sort | uniq -c`
  answers "why did this stay local".
- **Codex agents (2026-11-14):** Codex runs every command inside its sandbox (`CODEX_SANDBOX=seatbelt`),
  and the sandbox decides what rrun can do. Read-only sessions, and workspace-write sessions without
  network, block ssh and make `~/.local/state/rdocker` read-only.
  - **Inside any Codex sandbox, rrun never breaks a command** (`rd_run.sandbox_block`). With no
    network or no writable state dir it runs the command here at once:
    `rrun: cannot use the pool here (this Codex sandbox has no network) - running on the laptop instead`.
    Until 2026-11-14 it died with a `PermissionError` traceback (exit 1) and never ran the command.
    Two exceptions end 75 instead: a db job, and `RRUN_STRICT=1`. Inside the sandbox ssh never creates
    a ControlMaster, because `~/.ssh` is read-only there (`ControlMaster=no`: it uses a live `rr-%C`
    master, or connects directly). The npm shim's top-level check needs `ps`, which the sandbox denies
    (exit 126), so under Codex npm always runs locally.
  - **A Codex agent's job never waits for the pool** (`rd_run.codex_quick`). It goes to a worker only
    when one is free now. Otherwise it runs here at once: no slot queue, no wait for an unreachable
    pool, and no 73. A heavy `tsc` also runs here instead of ending 75. A db job keeps every rule.
    Measured with every worker down: before, 624 s and then exit 75 (never ran); now, 5 s and a local
    run.
  - **Automatic routing for Codex is BUILT BUT OFF.** It is installed by `scripts/codex-rrun-setup.py`
    from `install-codex.sh`, and that call is not live. It would do three things:
    - add one `$CODEX_HOME/hooks.json` PreToolUse entry, `rrun-route.py --codex` (10 s timeout);
    - add a marked `config.toml` block: `[sandbox_workspace_write] network_access = true`,
      `writable_roots = ["~/.local/state/rdocker"]` (absolute), plus `[hooks.state."<key>"]
      trusted_hash`, Codex's own hash read through `app-server hooks/list`;
    - route only when the session transcript's `turn_context` for THIS turn says workspace-write
      with network and the state dir writable. Read-only and no-network sessions are untouched.
    Codex 0.160 applies a hook's `updatedInput` only next to `permissionDecision: "allow"`. That
    approves the rewrite only: the new command still goes through Codex's own review and sandbox
    (tested). Codex cannot limit network to the worker IPs: its domain proxy is experimental, blocks
    Tailscale's 100.x as private, and ssh does not use it. So it would open all outbound network for
    workspace-write sessions.
    **Why it is off:** a typical check is slower on the pool than here. Real `tsc --noEmit`, one
    project: 23 s locally on this Mac (Nick's mini: a 24.5 s local median) against 66.6 s on hp
    (hp's mean over 148 runs: 156 s). A tiny project took 0.5 s locally and about 2 s through rrun
    (0.25 s on a cache hit).
  - **Stage copies never rewrite the real ssh blocks** (`rd_pool.installed_here`). Only the rdocker
    that `~/.local/bin/rrun` resolves into may self-heal `~/.ssh/config.d/rdocker`. On 2026-11-14 a
    scratch copy with a test `fleet.json` replaced every worker's Host block twice; real rruns
    restored it within 8-17 s.
- **Logs:** laptop `~/.local/state/rdocker/route.log` (one line per decision, rrun lines with rc and
  seconds; rotated at 10 MB, ~1 week) and `daemon.log`; mini `~/rr/log/runs.log` (one line per run: time,
  repo, worktree, sha, outcome, prepare/command seconds, argv head with env values redacted; then, since
  2026-11-11, a TAB and `run=<uuid> owner=<session:...|pid:...> cls=<class> wait_s=<s before the slot:
  client waits + slot wait> exit_reason=pass|fail|cap|stalled|lost|busy|refused|abandoned-setup|moved|warm
  setup=warm|clone|cold pred_s=<s> client=<sha> pv=<pool version> node=<node major the job ran, - if unknown>
  lock_s=<s> slot_s=<s> spred_s=<s> cpu_s=<s> away_s=<s> peak_mb=<MB> wgate=<gate> placed=<forced|routed|->`; `stalled` is reserved. `away_s` = a detached
  run's seconds without a client (every heartbeat gap past `rr_hb_timeout`, e.g. the laptop asleep; `-`
  for a run with no detached keeper). The two waits inside `wait_s`, apart (2026-11-13):
  `lock_s` = the client's wait for a worktree lane on its Mac (`-` from an older client), `slot_s` = the
  worker's own slot wait. `spred_s` (2026-11-21) = the client's setup estimate for that worker before
  its overrun correction, sent only when it expected a cold setup (`-` otherwise and from an older
  client); the probe compares a cold `prepare_s` with it. `cpu_s` (2026-11-25, measured only - nothing
  acts on it yet): the command's CPU seconds (user + system of its reaped processes, POSIX times() around
  its own supervise in the runner or the detached run's keeper; no subprocess; the prepare is not in it),
  a LOWER bound: orphans, `setsid` children and Docker containers are not counted; `-` when not measured.
  `peak_mb` (measured only - nothing acts on it yet): the command's largest single process (getrusage
  RUSAGE_CHILDREN `ru_maxrss`, read with a raw syscall by the process that supervised the command - the
  runner or the detached run's keeper; darwin and linux x86_64 only), never a sum of processes. `-` when the
  decoded CPU disagrees with times() by more than 0.5 s and 5 % (a wrong syscall number or struct layout),
  on another platform, after the command used Docker or a pg lane (that memory is outside the process
  tree), and on an attached run whose prepare peaked higher (its npm children are already in the max).
  `wgate` = what the slot wait last waited on: `full` (every open slot held), `spare` (spare slots exist but
  the worker has no room: load or free memory), `gap` (the spare growth gap), `heavy` (no heavy slot),
  `mem` (`need_gb` not free), `cap` (`slots.cap` or the learned `conc_max` binds); `-` = it never waited.
  `placed` = who chose the worker: `forced` (`rrun --host W` / `RRUN_HOST`; every retry, re-plan, move and
  hedge of that rrun stays on W, and it never shards), `routed` (the pool), `-` from an older client; the
  route.log rrun line carries the same `placed=`. `rd-measure.py --worker-value` leaves forced runs out of
  its verdict. The runner refuses any other value (exit 65).
  **Truthful outcomes:** `lost rc=N` = a started command whose client never came back (no reattach);
  `abandoned-setup` = the client left during the prepare or slot wait; `moved` = it left to re-plan
  elsewhere; `warm` = a background prepare (`rdocker warm`). Rows before 2026-11-11 wrote a bare `lost`
  (or `interrupted`) for the pre-start cases: every reader (the scheduler, rd-doctor, the steward)
  counts those as abandoned, never against the worker. Times carry their offset: workers keep
  different time zones, so compare parsed times, never raw strings.
  The new fields come after argv because every existing parser anchors each field to the next one; the
  dashboard reporter shows them at the end of its argv column. 0600, rotated at 5 MB). Each `route.log`
  rrun line ends with a TAB and the client's stage timings (see Timing below). **One `route.log` line
  per rrun (2026-11-13):** its final outcome only - an attempt that moved on (another worker, a re-run,
  this machine) no longer writes its own line, so summing stages never counts a run twice. Its target
  is the worker, `none` (never ran: 72 / 73 / 75 / 77), `local` (ran here by design: a light job after
  the pool stayed busy, an unpushable repo) or **`fallback-local`** (ran here because the pool failed,
  below). The runner writes runs.log once per run id (a helper fork that caught the runner's signal
  used to write a duplicate row, seen on hp as 15 doubled `abandoned-setup` rows).
- **Measured use, recorded only (no admission acts on it):** `share/rd-fitlog.py` samples a worker every 15 s
  into `~/rr/log/fit.jsonl` (each running job's memory and CPU, containers included on Linux) and publishes
  `~/rr/state/fit.json`: use now per run, and a size per repo + command (`--shard` values joined; highest memory
  of its last 20 runs x 1.2, p75 cores, from 3 runs on; 14 days unused = dropped; only runs whose command started, `slots/<i>.started`,
  so a setup that failed never makes a size too low; memory is the whole job's, cores the command's). At each admission, and at most
  every 15 s of a slot wait, the runner writes to `~/rr/log/fit-shadow.jsonl` what those sizes would have said:
  `event` admitted / waiting, `wgate`, `fit` = blockers (`cpu` / `memory` / `disk`; `[]` = it fits) or `"no-data"`
  (no usable `fit.json` of the last 90 s), `known`, `mb`, `cores` (0600, rotated at 5 MB). `rd_fit.py`
  `shadow_summary(shadow_events(lines), rd_fitlog.rows_of(lines))` compares it with today's rules.
  To settle before anything enforces it: `fit.json` is writable by the same user the tested code runs as, so a job
  could forge room (or none) for the next ones.
- **Git state on the mini:** `git rev-parse HEAD` is the laptop's HEAD SHA; the checkout is detached
  (`--abbrev-ref HEAD` prints `HEAD`, not the branch); the working tree equals the laptop's (dirty files
  included), but the index is plain HEAD, so staged changes show as unstaged. Clean laptop -> clean mini.
- **What is copied:** git `HEAD` (pushed to `~/rr/git/<repo>.git` on the mini; the first push carries
  history, later ones almost nothing) **plus** every tracked file changed vs `HEAD` (staged or not),
  untracked non-ignored files, and deleted tracked files (removed on the mini). Of the gitignored files,
  **only test env files** go: `rr_env_allow` = `.env`, `.env.test*`, `.env.local`, looked up **only** in
  the repo root, the command's cwd and the deps (lockfile / `--prefix`) dirs - not at any other depth; one
  that resolves outside the worktree (e.g. a symlink to `~/secrets/.env`) is skipped with a
  `rrun: not copying ...` notice. Written 0600 and **deleted when the run ends** (leftovers of a killed run are deleted at the start of the next). Nothing else ignored travels:
  `node_modules` is installed on the mini, only in the nearest lockfile dir at or above the cwd plus any
  `--prefix` dir (not the repo root unless the command runs there; a command run AT the repo root also
  gets every first-level subproject that has a lockfile and is installed on the laptop - its scripts
  may load `server/` packages without naming them), and kept between runs: `npm ci` when
  the lockfile / `package.json` / `.npmrc` / node version changes (when `npm ci`
  refuses, it is retried with `--legacy-peer-deps`; a lockfile really out of sync with `package.json` gets
  `npm install`, and the committed lockfile is put back); on a schema change (`*.prisma` in
  `./prisma` or the dir its postinstall's `--schema` names) the package's own postinstall reruns if it
  runs `prisma generate`, else `npx prisma generate`; no schema found -> nothing to generate.
  Folders are set up from the root down (a folder before the folders inside it): a subfolder's
  `prisma generate --schema ../prisma/...` needs the root's packages already there, or Prisma installs
  `@prisma/client` into the root and rewrites its package.json and lockfile (seen on dentall 2026-12-24).
  So when a folder's postinstall generates from a schema in a parent folder, that parent's packages
  (the nearest package.json + lockfile above the schema) are set up too, even if the job did not list it.
  **Local packages** (`file:` / `link:` dependencies that are directories inside the repo, found in
  that dir's `package.json` and, transitively, in theirs, plus any `node_modules` entry, top level or
  `@scope/*`, that is a symlink resolving inside the repo, as npm workspaces link them) are linked, not
  installed, so their build output (an ignored `dist/`) lives outside `node_modules` and outside the
  lockfile. rrun hashes each one's source (tracked + untracked-not-ignored files, so dirty edits count;
  ignored files and `node_modules` do not) plus which of its declared entries (`types` / `typings` /
  `main` / `exports` targets) are missing, and, when that changed without an `npm ci` (or
  `node_modules` came from the shared store), reruns what `npm ci` would: each local package's own
  `preinstall` / `install` / `postinstall` / `prepare`, dependencies first, then the depending
  package's (`rrun: local package source changed or unbuilt (...) - rebuilding`). An entry the build
  itself never makes is remembered, not rebuilt every run. A failed rebuild is exit 78; the command
  never runs on a stale or missing build. Before 2026-11-07 it did (dentall `server` ->
  `@summit/staff-signin-core`: `... is not a function`); a 2026-11-09 auto-sync silently dropped that
  fix until 2026-11-15 (TS2307 on a worker with a store-cloned `node_modules`).
- **Env:** laptop vars matching `rr_env_pass` (`CI`, `DEBUG`, `TEST_DB_*`, `VITEST_*`, `RR_NODE`) pass
  through; add more with `-e NAME=VALUE`, or `-e NAME` to forward that variable's value from rrun's own
  environment (keeps it out of argv; unset → skipped with a notice). Values travel on stdin, never in `ps`. The remote command sees
  `RRUN_REMOTE=1`, and its `docker` talks to the mini engine directly.
- **Containers it starts** with `docker run` / `docker create` (and networks / volumes from `docker
  network|volume create`) carry `rdocker.rrun=<random per-run token>` (the command has it as
  `$RRUN_DOCKER_LABEL`): removed when the run passes or is interrupted, **kept on failure** for
  inspection (`rrun: the run failed; its containers stay ...`; `docker ps` / `logs` reach them; the 3 h
  idle rule reaps them). A container the job labels `rdocker.keep` is never removed by run cleanup.
  **Compose is not available inside `rrun` pool jobs:** `docker compose ...` there exits 1 with
  `rrun: docker compose is not available in rrun pool jobs (use docker run; see /docker)`. A compose
  project is the one handle that can reach another run's stack, and no argv check held up under review.
  Start test databases with `docker run` (this playbook). Compose on your own Mac is unaffected.
- **Docker scope on the shared worker engine (2026-11-11):** a job may only `rm` / `remove` / `stop` /
  `kill` / `restart` containers and `rm` / `remove` networks and volumes it created itself (its label). Every target is checked with `docker inspect` and only the object's
  immutable id (full 64 hex) is passed on. Another run's object is **refused by name and the command exits 1**:
  ``rrun: refused `docker rm -f pg-other`: container pg-other is not this run's ...`` (its own targets
  in the same command still go). A target that does not exist is dropped (silently with `-f`, like
  docker); an inspect that fails for any other reason refuses the whole command; a command with no
  targets at all goes to docker as it is (its own usage error). `docker container|network|volume prune` is refused
  unless scoped with `--filter label=$RRUN_DOCKER_LABEL`; `docker system prune` is always refused. This
  is what ended "my test DB vanished mid-run": another run's harness cleanup can no longer reach it, so
  `TEST_DB_KEEP_CONTAINERS=1` is no longer needed for that. A harness whose cleanup lists every matching
  container (`docker ps -aq --filter name=...`) now gets exit 1 for the others' - scope it with
  `--filter label=$RRUN_DOCKER_LABEL`.
- **Copies of a repo share its store on a worker.** A clone that borrows its objects (`git clone --shared` / `--reference`, or a
  clone of such a clone: `.git/objects/info/alternates`) uses the slug of the repo at the end of that chain, so a push
  sends only what is new (about 2 s) and its packages are shared too. Each copy still has its own checkout there. It
  sends that repo's `origin/dev`, not its own. A clone with all its own objects is a repo of its own: its first push
  to each worker sends the whole history (2-5 min).
- **origin/dev on a worker** (also main, master) is one copy per repo, shared by every Mac's runs there. A run
  sends its own clone's commit as `refs/rrbase/<12 hex>/<branch>` and the worker takes it over only when that
  moves the shared copy forward (or the branch was rewritten), so a clone that has not fetched never moves it
  back. A check can therefore see a newer dev than your clone has: `git fetch` first, or name the exact commit
  where the check allows it (`UPDATE_RECORD_BASE_REF=<sha>`).
  Never move `origin/dev` inside a job (`git update-ref`): every run of the repo on that worker sees it. To check
  against a candidate, do it in a copy made in the job (`git clone -q --shared . "$T"`). The next run puts a moved
  one back (`refs/rrbase-told/<branch>` holds what the clients last sent).
- **How many at once:** up to **8 runs per laptop worktree** at once (fleet.json top-level `wt_lanes`,
  1-8; 2026-12-13: raised from 3 after half of 506 lane waits in 7 days happened with the pool under 40% busy).
  Each concurrent run of a worktree is a **lane**: its own lock (`rrun-<wt12>[.<k>].lock` in the state
  dir), its own worker mirror and push ref (`<repo>-<12 hex>` / `refs/rrun/<12 hex>`, lane 0 = the
  worktree's own), so runs never share a checkout. A run that writes into the worktree - a build that
  copies outputs back (`--outputs`), a local fallback - holds the worktree's **gate** (`rrun-<wt12>.gate`)
  exclusive and runs alone; every pool run holds it shared. A run's mode is chosen once and never changes
  (a local fallback gives the pool run's hold back only after it is over, then takes the gate exclusive).
  Pushes to one worker go one at a time from each Mac (they share the base-branch refs); a push that
  cannot get its turn within `rr_push_timeout_s` fails that attempt like an unreachable worker. When
  every lane is busy (or a writer runs) the run polls and says why, how many run and how long it has
  waited: `rrun: waiting for this worktree: this worktree runs at most 3 rrun jobs at once (fleet.json
  wt_lanes); 3 running; waited 1 min (<argv> on hp, running 2 min, owner X, its cap ends it within 28
  min; ...); gives up after 30 min (exit 72)`. There is no queue: the first to poll a freed lane takes it,
  and a writer can wait behind a stream of runs until its wait ends (exit 72). On a worker: always `rr_slots_base` (2;
  in a pool the worker's **learned base**, below) runs, and up to `rr_slots` (6) while the mini has room (free memory % >= `rr_spare_min_free_pct` 25
  and 1-min load per CPU <= `rr_spare_max_load` 1.5, re-checked every 5 s). **Oldest first:** a run that finds
  a free slot while older runs wait on that worker leaves it for 1.5 to 4 s, longer the more are ahead, and
  takes it if it is still free: an older run that cannot use the slot (heavy slot, memory) never blocks it.
  The two oldest waiters look every 1 s, the others every 5 s; a dev push still goes before all of them. A run's
  place in a worker's line dates from when it first asked the pool for a slot, on any worker (header
  `queued_s`, since 2026-12-25): one a Mover brought there, or one another worker refused or had no slot
  for, goes before the runs that asked after it instead of to the back (before that, three windows each lost
  about an hour to a second full wait). The dashboard's mean wait of a worker's line counts that earlier wait too. **Spare slots grow one at a
  time (2026-11-25):** load1 lags a burst by about a minute, so runs arriving together all saw room
  (nickmbp ran 8 jobs at load 31.8 on 18 threads). A spare slot is taken under the worker-wide flock
  `~/rr/slots/.spare_lock`; `~/rr/slots/.spare_last` holds the busy count (held slot locks) after the
  last spare GROWTH, its mtime when. Within `rr_spare_gap_s` (60; 0 = off) of it a spare slot may only
  be refilled up to that count (a refill never re-stamps, so steady turnover never moves the gap);
  growing past it waits for the gap to end. After the gap the stamp's refill credit has expired too:
  the next spare admission is a growth and stamps afresh (otherwise a stamp at the full count would
  turn the gap off for good). A missing, unreadable, non-regular (a FIFO never blocks: read non-blocking)
  or future-dated stamp = no gap. Base slots never take the lock, so once a spare slot is taken the runner
  counts again and gives it back when a base admission meanwhile made the refill a growth (a growth stamps
  that real count). The probe reports `spare_age_s` / `spare_busy`, read with the slot occupancy under a
  shared, never-waited-for hold of that lock (busy = a spare admission right now = `0` / `0`, base slots
  only), and placement applies the same rule (below). The runner never waits on that lock unbounded either:
  it retries it for up to 2 s (never past the queue deadline), else no spare slot that pass. Every slots/ and
  wait/ file the runner reads, and every file the probe reads, is read non-blocking, never through a symlink,
  regular files only, bounded (a planted FIFO is just unreadable). A further run **queues on
  the worker the scheduler picked** (the earliest predicted finish, below) and says so: `rrun: queued on
  hp: about 2 min (2 ahead); 4 of 4 slots busy; held longest by <repo> (<owner>) for 120s; waits here up
  to 60 min, moving if another worker becomes clearly faster`, then a short `rrun: still queued on
  hp: about 1 min (next in line); waited 1 min` every `rr_status_every_s` (60 s). **No bounce
  (2026-11-13):** the job waits there for all of `rr_wait_min` (360: giving up loses the place in line, so it must outlast the line of a full pool) → exit 73; before, a runner answered
  busy after 120 s and the job hopped to another worker (68 bounces a day, 15,025 s, one DB test 367 s
  between hp and the laptop). While it waits, rrun re-plans `rr_move_first_s` (3 s) after the runner's
  first WAIT, then every `rr_move_poll_s` (15 s; four times less often with 3 or more runs ahead of it, because the checks
  themselves load the workers) (2026-11-25: a job that lost the race to a slot the
  probe showed free - concurrent clients read the same snapshot - waited 15 s before any re-plan;
  2026-11-24 had 409 min of such waits); when another worker's predicted finish beats the finish here
  (the queue from its own place in line, then setup + run; with no queue estimate here: the typical
  hold x `rr_queue_overrun_x` per run up to and including this one, never 0; kept out for lack of free memory
  (`gate=mem`): at least as long again as it has waited there, because smaller jobs take each gap) by `rr_move_gain_ratio`
  (25 %) of it + `rr_move_min_gain_s` (30 s), it moves to the earliest-finishing worker that clears
  that bar **and has a slot open now** (free, or overloaded with a slot open; a push job may also pick a full
  worker, since it takes the next freed slot there). Since 2026-12-24 a full worker is never a move target: the
  job would rejoin the back of its line (that day 3,447 moves, the next attempt ended busy 1,415 times) (`rrun: moving to w2: it finishes in about 4 min, this queue on hp in about 9 min (2 ahead); move
  1 of 2`; runs.log `moved`) - at most `rr_move_max` (2) times. From one Mac no more runs are on their way to a
  worker than it has open slots (`MoveTicket`; push jobs exempt): a worker that just reopened reads as empty until
  the first uploads are done; each move must clear the bar, so no ping-pong. A worker the job already left
  is never a move target again: one a move took it away from, or one that refused it (`not taking jobs`: a lent
  Mac's memory guard can refuse a job already in its line, and the job then rejoins the back of the first line). **The runner
  arbitrates a move against its slot:** the client writes `MOVE` and keeps the link open; read during
  the slot wait, the runner ends the run at once (`MOVED <s>`, exit 73, runs.log `moved`); if it had
  already taken its slot, it ignores the MOVE, `SLOT` reaches the client first and the attempt goes on
  (no move, never abandoned after SLOT - the give-up hand-off to this machine follows the same rule).
  `SLOT <s>` goes out only on a real admission; a wait that runs out says `BUSY <s>` alone (its wait still
  counts as `slot_s`, and a move or hand-off already asked for stands). runs.log `moved` is written only
  when the runner answered `MOVED`: a MOVE read after the slot, then a dropped link, is `abandoned-setup`.
  The moved attempt's wait goes to route.log `mvwait_s`. A worker that refuses (share off,
  no Docker) is skipped, never waited for. A run waiting for a **worktree lane** says so the same way, naming the runs that hold
  them (command, worker, how long, owner, and when its cap ends it), and waits at most the job's own cap
  (`rr_wt_wait_min` overrides) → exit **72**. The lock file is never deleted.
- **Hung and silent jobs (2026-11-11).** The command's stdout/stderr are pipes the runner relays, never
  the ssh session itself. When the command's **main process exits**, whatever it left behind (a DB,
  a vitest worker, a dev server) gets `rr_exit_grace_s` (10 s) to finish, then the job's process group
  is TERMed, KILLed 10 s later and checked empty before the slot is freed; rrun returns the main
  process's exit code and releases its worktree lane. A leftover that left the group can hold only the
  runner's pipe, which it stops reading. If ssh still stays open 45 s after the exit code arrived,
  rrun closes it itself. `git push` to a worker is capped at `rr_push_timeout_s` (300 s; then that
  worker counts as unreachable and the job moves on).
  **Silence never kills, it only tells:** after `rr_silent_min` (1) minute without output rrun prints
  `rrun: no output for 1 min (worker hp, running 25 min; last test file src/a.db.test.ts, named 1 min
  ago)` on stderr, then every 5 min more (`RRUN_SILENT_MIN=<min>`, 0 = off). The last test file is the
  last `*.test.*` / `*.spec.*` path the output named (vitest / jest per-file lines), so a hang after a
  file says where it is. A slot wait prints one full line, then one short line a minute
  (`rrun: still waiting for a slot on hp (3 min so far; next in line; expected wait ~2 min)`).
  **Hard cap per job class:** light / normal 30 min, heavy 60, db 90, build 60 (`rr_timeout_min`);
  `RRUN_TIMEOUT=<minutes>` sets another cap for one run, `RRUN_TIMEOUT=0` none. Without an explicit
  `RRUN_TIMEOUT`, a run the scheduler predicts to take longer gets 2x that prediction on the chosen worker
  (`rr_timeout_pred_x`, at most `rr_timeout_max_min` 240; never lowered), announced as `rrun: this job is
  predicted to take ~N min on hp, longer than its 30 min normal cap: its cap is M min for this run`
  (2026-11-14: 20 of 41 exit-124 runs had a prediction above their cap). Every `test:db:<x>`
  script (`test:db:migrated`, `test:db:rls`, ...) is a db job. So is a command that runs the docker CLI
  itself, or a `bash x.sh` whose script does (`docker ps`, `docker run`, `docker compose` ...; a comment or a
  message that only mentions docker does not count): only the db class is placed on a worker with Docker
  (2026-12-25: a dev push stopped because its smoke script was classed normal and went to airm2, which has none). At the cap the worker TERMs the
  command's process group (KILL 10 s later, then checks it is empty), frees the slot, logs `outcome=timeout rc=124` in `runs.log`, and
  rrun exits **124** (like `timeout(1)`) with `rrun: infra (exit 124 ...; hit its 30 min wall-clock cap
  on hp ...)`. A command's own `timeout` that exits 124 is reported `fail`, never `infra`: the class
  line tells them apart. Never re-run, never cached. (If the worker never reports it, rrun closes the
  session itself 90 s past the cap, also exit 124.)
- **Who owns a job.** Every job carries its caller: `session:<CLAUDE_CODE_SESSION_ID>` (else
  `pid:<parent pid>`), the window's `/line` caption (`~/.claude/session-status/<id>.txt`, one file
  read) and this machine's name. On the worker it is in `~/rr/slots/<i>.own` (beside `<i>.who`, which
  keeps its 4 fields), the runner's process title (`rrun-runner owner=session:... window=... from=...`)
  and the command's env (`RRUN_OWNER`). **`rrun --jobs`** lists every running job on every worker
  (worker, start, running, owner, from, command); **`rrun --mine`** only yours. `rdocker status` has an
  `rrun job` row per run of this machine (worker, start, owner, pid, command). **Never kill a job that
  is not yours**: check the owner first.
- **Used compute vs jobs:** `rdocker usage [hours]` lists, per machine, jobs held of slots open, real CPU,
  memory, disk wait and runs waiting now, then slot time held next to the CPU the jobs used, and names what
  holds it back (`JOB LIMIT` = slots full while the CPU has room, `DISK`, `MEMORY`, `FULL`). `max_slots` is only
  a ceiling: past the base slots a worker takes one more job only while 25 % of its memory is free and its load
  is at most 1.5 per core (`spare_room`), so raise a ceiling when a machine keeps showing `JOB LIMIT`.
- **Exactly once:** the mini prepares everything (checkout, overlay, `npm ci`, slot), then reports READY
  and waits; the command starts **only** when the laptop answers GO. Mini lost before GO was sent (push
  fails, or the link drops during prepare) → one immediate retry if the mini answers; if it does not
  answer, rrun **waits up to `rr_reconnect_wait_min` (10) for it to come back** and retries there (up
  to 3 tries; `RRUN_RECONNECT_WAIT=<s>` overrides) - only then, or for a repo it cannot send at all
  (not a git repo, no commit yet), it runs **on the laptop**
  with `RDOCKER_MODE=local` and a `rrun: ... - running on the laptop instead` notice - unless rrun was
  already stopped (Ctrl-C, or a tool timeout's TERM, also while waiting for the mini): then it exits
  128+signal and runs nowhere. In a pool (2+ workers) heavy and DB jobs never run on this machine
  (exit 75 instead); light jobs (lint and checks with no test run in the same command; not the big checks, see "Memory per job") run here only when every worker stayed busy `rr_local_after_s`; a
  normal job runs here only when every worker is unreachable. `RRUN_STRICT=1`
  refuses any local run: with every worker unreachable it exits 75, and with workers only busy a light
  job waits in line like any other instead of taking the `rr_local_after_s` local turn. A local run is the plain command (`exec`): its exit code is the
  command's own and no class line follows it. A shallow clone, or history the mini's `git fsck` rejects, also runs on
  the laptop, with the reason in the notice (`cannot send this repo to the Mac mini: ...`).
- **Link lost once GO was sent → rrun reattaches (2026-11-11).** The started command does not depend
  on the ssh session: on the worker it runs detached (its own session), its output spooled to
  `~/rr/spool/<run-id>.out/.err` and its exit code to `<run-id>.rc` (run id: a uuid4 from the client).
  When the link drops, rrun prints `rrun: lost the link to <worker> mid-run; reconnecting (try 1, for up
  to 44 min more) - the command keeps running there`, connects again with a **fresh ssh of its own**
  (never the shared `rr-%C` master, whose death took every session down at once) and keeps trying **for
  as long as the worker keeps the run**: `rr_detach_grace_s` (45 min) less 60 s after the loss, or after
  the last try that reached the worker (its heartbeats restart the worker's grace; 10 such restarts at
  most), waiting `rr_reattach_backoff_s` 0 / 5 / 10 / 20 / 30 / 60 s before each try, then every 60 s; a
  try whose worker says nothing within 30 s is dropped. Then `rrun: reconnected to <worker>; the output
  goes on from where it broke off` - the rest of the output (no byte twice) and the command's **real
  exit code**. A worker that answers ends the wait at once (its result, never-started, or result lost).
  ssh's own words on the shared stderr pipe (`Timeout, server ... not responding.`, `ssh: connect to
  host ... Operation timed out`) are shown but never counted as the command's output: counted, they put
  the resume point past the worker's spool, and the worker refused with `its output spool is shorter
  than what was already received` (exit 76 for runs it went on to finish). If GO never arrived there, the runner's own signed
  record says so and it counts as lost *before* the start (safe to run elsewhere). If the worker has
  no proof either way (its spool is gone), rrun says `the run's result is lost there ...; it may have
  run, so it is not re-run automatically` - exit **76**, never a re-run. A Ctrl-C / TERM during the
  reconnect ends it (128+signal), never a re-run, and first sends one **kill attach** (a fresh ssh,
  15 s at most): `rrun: cancelled it on <worker>` once the worker confirmed it, else `could not cancel
  it on <worker> (<why>); it ends there by itself within 45 min`. The same happens for a stop that
  could not reach the worker because the link was already down (second Ctrl-C, a hedge's loser).
  **This Mac asleep** (lid closed): the monotonic clock stops, the wall clock does not, so rrun sees the
  sleep on its next tick after wake, prints `rrun: this Mac was asleep N min; reconnecting to <worker>`
  and drops that ssh at once (a dead TCP link could hang for minutes); after GO it reattaches as above,
  before GO a sleep longer than `rr_hb_timeout` re-plans the job (its setup repeats). Only when every reconnect fails do the old rules
  apply: exit **76** (`lost hp mid-run and could not reconnect; it may have run there ...`), or one
  re-run on another worker for a job that is safe to repeat (tsc, lint, vitest/jest, builds, DB jobs in
  a pool). The worker side: before GO a lost laptop means nothing runs (`rr_hb_timeout`, 60 s; a link that only stalled brings the runner's 129 / 130 / 143 back, and rrun places the job again); once
  the command runs it lives on **45 min** without any client (`rr_detach_grace_s` 2700, never past its
  own cap), or only **180 s** (`rr_detach_hb_s`) once rrun had sent it an INT (Ctrl-C, a tool's TERM),
  then it is cancelled (process group TERM, KILL 10 s later; `outcome=lost rc=N`). runs.log `away_s` =
  the seconds such a run spent without a client. A deliberate stop (second Ctrl-C, a hedge's loser, a
  kill attach) is sent as an explicit KILL and cancels at once (`outcome=interrupted rc=N`). A finished
  run's result (`.rc`, or `.norun` when it never started) is kept until its client could still come
  back: its mtime is set to the last heartbeat + `rr_detach_grace_s` + 10 min, and every sweeper keeps
  a run's files until 10 min past it. Other spool files go 1 h after their last change once no run
  holds them (a running job touches its own every 5 min; files of a kind the sweeper does not know go
  by the same rule), swept when a detached run ends and by rd-tune's prune pass (every
  worker; a Mac runs it as `rd` from `rd-worker-mac`); clean by hand only a run whose files are all older
  than 1 h, with no `.rc` / `.norun` dated less than 10 min ago (a held one is future-dated). While such a run still
  works in the worktree's mirror on the worker, the next run of that worktree there waits for it (up
  to its slot wait, `rrun-runner: an earlier run of this worktree still runs here ...`), then answers
  busy and rrun re-plans. Mirrors of these runners live in `~/rr/w2/` (older runners: `~/rr/w/`, which
  they keep using), so an old client's run can never check out under a new detached one; the janitor
  and rd-tune prune both.
- **Current code everywhere (version guarantee, layer 2: a backstop; agents are never blocked).** Every
  job's runner raises the worker's `~/rr/pool_version` to its client's `POOL_VERSION` (rd_common; bumped
  only for a change every client must adopt), under a flock on `~/rr/pool_version.lock` so it never goes
  down, and reports it as its first status, before any prepare (`PV ?` when it cannot tell). A newer
  or unknown worker version never blocks or restarts a job: it runs, and rrun ends with one line:
  `rrun: this Mac's pool code is behind (vN < vM); it updates itself within 2 min` (or `a worker could
  not report its pool version; ran anyway`). Updating is layer 1's job: the 2-min dotfiles autopull.
  Version 2 = learned concurrency: an older client still sends the constant base and no `conc_max`
  (its runner admits by the older rule) until it updates.
- **On the mini:** `~/rr` is 0700, excluded from Time Machine (`tmutil addexclusion`, once) and from
  Spotlight (`.metadata_never_index`).
- **Timing:** every job's `route.log` line ends with a tab and its client-side start timings:
  `lock_s cache_s plan_s push_s overlay_s slot_s remote_s` (lock = the wait for a worktree lane; slot =
  the workers' slot waits, summed over attempts and shards; remote = the worker's prepare + slot) and `start_s`
  (command start, from rrun's own start: the time-to-start SLO), plus `retry_s` (2026-11-13: the time
  spent in earlier attempts that did not start - a slot wait it moved away from, a lost link - so
  `push_s` is the push alone; before, the next attempt's push_s absorbed it: 120-367 s "pushes"),
  `pred_s` (the placement's predicted command seconds), `qpred_s` (2026-11-23: the placement's predicted
  slot wait, summed over attempts and shards like `slot_s` - compare the two), `mvwait_s` (2026-11-25: the
  slot wait of attempts that moved away - a move or the give-up hand-off - from the runner's `MOVED`),
  `miss_x` (only when the run took over
  `rr_miss_x` x that), `client` (the dotfiles commit) and `placed` (`forced` for `rrun --host` /
  `RRUN_HOST`, else `routed`; the runs.log field of the same name). lock / slot / retry are inside `start_s`. `RRUN_TIMING=1` also prints the stages
  on stderr.
  `rdocker status` has an `rrun` row (last run, runs in flight) and an `rrun job` row per run in flight.
- **Which code a run tests:** the worktree as it was when you started the run: one snapshot (the commit plus what was
  uncommitted), used for every move, retry, shard and the result cache. You can edit and commit while it waits; a
  run sent later than that says `this worktree changed since the run was started` and still tests the snapshot, so
  start a new run for the newer code.
- **Result cache (on the agent Mac, `~/.local/state/rdocker/cache/`, about 200 MB, least recently used out).**
  When the code rrun would ship AND the command match a recent run, rrun replays that run's output and
  exits with its code instead of running it again, with one stderr line: `rrun: cached result (same code +
  command, 3m ago on hp); RRUN_CACHE=0 to run again`. Passes are kept 24 h, failures 20 min (flakes).
  **`RRUN_CACHE=0` always runs** (and saves the fresh result); `rrun --where <cmd>` has a `cache:` line
  (hit / miss / not cached and why). The key (format version `rd_cache.KEY_VERSION`, 2) is a hash of
  exactly what the worker gets that can decide the result: the HEAD commit, every uncommitted / untracked /
  env file rrun sends (path, exec bit, bytes), the deleted files, the env passed (`rr_env_pass` + `-e`,
  values included), the deps dirs and the runner script, plus the argv, the cwd and the job class. Ignored
  files that never travel do not count. The base branches pushed (origin/dev, main, master, as commits)
  count only for a command that can read them (`rd_cache.reads_base`): a git-ref flag in the argv or the
  npm script it runs (vitest `--changed`, jest `--changedSince` / `--onlyChanged` / `-o` / `--lastCommit`),
  or a vitest / jest config it may load (in the run dir or a parent, a `--config` file, and what those
  import, as shipped) that mentions changed / lastCommit / projects / workspace, a workspace config, a
  root-moving flag, or anything it cannot read. tsc, eslint and plain vitest / jest skip them, so a fetch
  that moves origin/dev no longer invalidates their results (until 2026-11-24 it did, about every 85 min:
  0 pool hits in 2,176 lookups). Limit: a config imported as a bare package name is not followed. Each attempt re-hashes what it really sent; if a file changed in between, nothing is saved.
  Cached: one-shot tsc / vue-tsc / eslint (no `--fix`) / `vitest run` / jest (no watch), directly, via
  npx or `node [--max-old-space-size=N] <their bin>`, and `npm test` / `npm run test|typecheck|lint[:x]`
  whose script (pre/post included, read from the package.json rrun ships) is only those tools joined by
  `&&`. **Never cached:** DB jobs, a DB-looking variable in the env sent or in a shipped env file, a
  script that sets env vars or runs anything else, builds, `--host` runs (they run, then save), local
  runs, a run that called `docker` on the worker, an interrupted or hedged run, a sharded run with a lost
  or local shard, a missing-test-DB run, and exit codes 65/69/70/72/73/75/76/77/78/124 or from a signal. A sharded run is one entry (keyed on
  the unsharded command), saved after every shard ended. Hits show as target `cache` in `route.log`.
- **Pool cache: the same results, shared by every agent Mac (`~rd/rr/rcache/` on the home worker).**
  This Mac's cache is checked first, then the pool's. The pool lookup rides on the placement probe rrun
  already sends to hp, so a miss costs no extra round trip, and a valid hit (signed, current node major)
  is replayed as soon as hp answers, without waiting for the other workers' probes (those probe ssh
  processes are killed and reaped first: none outlives the run). A hit replays the output and exit code with
  the usual class line (`rrun: pass (exit 0 from the pool cache, 0s)`) and one line naming who made it:
  `rrun: cached result from the pool cache (same code + command, 3m ago on nickmbp by <agent>); RRUN_CACHE=0
  to run again`. A pool hit is never copied into this Mac's cache (that cache has no node check), so each
  repeat asks hp again. Same key, same rules and same lifetimes (pass 24 h, failure 20 min) as above.
  Node rule: fleet.json's top-level `"pool_node_major"` (e.g. `25`) declares which node the pool runs. A
  run shares its result only when its runner really ran that major (`node -v`, reported by the runner); a
  result is replayed only when its signed node tag equals it. No `pool_node_major` = no pool cache; an
  unknown runtime = nothing shared; a worker on another major never shares. **When node is upgraded on
  the workers, bump `pool_node_major` in fleet.json** (until then the upgraded workers share nothing).
  rd-steward flags a worker whose last-day runs.log `node=` differs from it (`node-mismatch`).
  Entries over 1 MB are not shared.
  **Signed entries.** Every pool entry carries an HMAC made on the agent Mac with
  `~/.config/rdocker/pool-cache.key` (0600). That secret exists only on agent Macs: never on a worker, never
  in git. It binds the cache key, all metadata (exit code, node, time, who) and the exact output, so a job
  running on hp cannot forge a verdict. Unsigned or wrong entries are misses. **No key file = this Mac uses
  its own cache only.** `rdocker pool-cache-key init` creates the key if missing;
  `rdocker pool-cache-key show-fingerprint` prints a hash of it (never the key). Every agent Mac must hold
  the same key: copy it over ssh, then compare fingerprints.
  **Identical runs at the same time run once.** The first run takes a lease on hp. A second identical run
  (another Mac or agent) prints `rrun: identical run in flight by <agent> on <mac>; waiting for its result`,
  polls hp every few seconds (a status line each minute) and replays the result when it lands. It runs
  the job itself when the lease ends without a result: the first run ended with nothing to share (for
  example an infra exit or it used docker), its owner was killed (no lease refresh for 90 s), or the lease
  expired (the job's cap + 10 min). A waiter also never waits longer than its OWN job's cap (one deadline,
  whoever holds the lease meanwhile); then it runs the job itself. Ctrl-C on a waiter just exits (130). After printing its result the
  owner uploads in one detached ssh and never waits for it; a failed upload only loses the share.
  `RRUN_CACHE=0` skips both tiers (no lookup, no wait, no upload; this Mac's tier still saves). If the home
  worker is unreachable, only this Mac's tier is used. `rrun --where` adds a `pool cache (hp):` line (hit / in flight /
  miss / did not answer). `route.log`: hits show as target `pcache`, and every pool-eligible run has
  `pcache=hit|miss|inflight|waited-hit|waited-miss` (+ `pwait_s`). rd-tune prunes the store every 30 min:
  expired entries and dead leases, then least recently used over 512 MB (`RCACHE_MAX_MB`). Config:
  `rr_pool_cache` (false = off), `rr_pool_cache_stale_s` 90, `rr_pool_cache_refresh_s` 30,
  `rr_pool_cache_poll_s` 5. Entries are data: printed, never run.
  **On the CPU too (2026-12-24):** every ordinary job runs at nice 4 (all it starts inherits it), a push job at the runner's own niceness, so on a crowded worker the push gets the CPU first while nothing stops or sits idle (rr_runner.pl `yield_to_push`).

### Browser tests (Playwright)

- `rrun npx playwright test ...` goes to a browser machine by itself: the laptop (fleet.json `browser_hosts`: all engines) or
  Nick's MacBook Pro (`browser_also_hosts`: Chromium and Firefox). Do not pin a worker or set `RRUN_NOT` for them. A script file that only searches for or
  prints the words "playwright test" is no browser job.
- On both, a waiting browser job takes the next free slot before other jobs, while browser jobs hold less than half of
  that machine's slots (`rr_runner.pl` `browser_first`). With none waiting, nothing changes; running jobs never stop.
- Line order: the oldest job first, except on fleet.json `short_first_hosts` (on trial since 2026-12-26): there a job's
  expected seconds less 0.3 s per second waited, lowest first, a long job counting as 30 min at most (`rr_runner.pl`
  `wait_key`). The expected seconds are runs.log `guess=<s>/<base>` (`rd_pool.history_guess`), logged beside `pred_s`.
- The MacBook works as a full worker. While an agent has a `laptop-browser` open there it runs one heavy job less
  (`heavy_beside_browsers`); the place comes back when the browser closes (`stop`, or 20 idle minutes).
- WebKit runs only on the laptop. On the MacBook it hangs at launch (measured 2026-12-26: Chromium and Firefox opened a page in
  under 3 s, WebKit timed out), because the worker account is never signed in at the screen. The pool reads the command, its
  scripts and its Playwright config for WebKit, Safari, iPhone or iPad; `--project=<a Chromium project>` lets a phone run use both machines.
  Scripts are read too: files the command names, a script named as an argument
  beside one of those, what they import by relative path, and scripts packed as base64,
  also a pack inside a pack. A
  database job that also opens a browser goes to a worker with both (the MacBook) while it is up, and waits for it
  while it refuses jobs for a moment (memory pressure, drained).
  Send Safari and Chrome tests as separate rruns: a mixed one waits for the laptop as a whole (a waiting one gets a tip saying so).
- WebKit: `--workers=1`. Measured 2026-12-26 on the laptop: with 4 workers 4-5 phone tests hit the 60 s limit; the same
  tests passed twice with one, in 12-34 s each.
- Two browser runs on one worker clash on fixed ports: give each its own (dentall: `MOBILE_E2E_PORT`,
  `MOBILE_E2E_BUNDLED_PORT`).

### Exit codes and result classes

Every rrun job ends with ONE line right after the command's output, `rrun: <class> (exit N[ on <worker>,
<secs>][; why]) - <next action>`, then any detail lines (a shard table, a cached-result note). Four
classes, so an agent never has to guess:

- `pass` - exit 0.
- `fail` - the command's own non-zero exit: the code is broken. Fix the code.
- `infra` - the pool, not the code: rerun it, never debug it (76 says it may have run, so check a DB
  job's side effects first).
- `needs-human` - rerunning will not help: tell the owner (who and why are on the line).

rrun's own codes (`rd_run.EXIT_CODES`; `tests/test_contract.py` checks this table against the code
and runs a scenario that emits each one):

| code | class       | meaning |
|------|-------------|---------|
| 72   | infra       | this worktree stayed busy past the wait (every lane, fleet.json `wt_lanes` 8, held; or a run writing into it / runs blocking a writer); never ran (`rrun --mine`) |
| 73   | infra       | every worker stayed busy past `rr_wait_min` (it queued on the best one all that time); never ran |
| 75   | infra       | never ran: no worker reachable and the job may not run on this machine (`RRUN_STRICT=1`, a heavy / DB job), lost before the start |
| 76   | infra       | may have run: the link (every reconnect) or the worker's record of the result was lost after the start, the runner ended after the start without the command's exit status, the worker restarted or its doctor stopped the command (never its 129 / 143 as a `fail`), a build's outputs could not be copied back, or the command's output could not be written on this Mac (`local output write failed`: a full disk under `rrun ... > log`, a closed pipe; the relay keeps draining and the job ends on the worker as it would have; never re-run and never run on this Mac instead - free space and rerun; 75 when it had not started) |
| 77   | needs-human | no worker may take this job (fleet.json `classes` / `heavy_slots` 0 / `cold_ok`, or this repo crashed with SIGILL on every candidate; `max_cost_s` causes it only on a slow-disk machine) |
| 124  | infra       | hit its wall-clock cap (`RRUN_TIMEOUT`) and was killed |
| 132  | infra       | SIGILL on a worker: its CPU lacks an instruction this repo's code uses (a native package built for a newer x86 level, e.g. x86-64-v3 code on the AVX-only minis). A job safe to repeat (tests, typecheck, lint, build, a DB job's throwaway DB) has already re-run once on a worker whose CPU is not known to be as old; this code means no such rerun was possible. That CPU tier is skipped for this repo for `rr_isa_days` (7) while the pool has a newer one - see the scheduler's eligibility. A SIGILL on the rerun too is `fail` (exit 132, `crashed with SIGILL on every CPU tier tried`): a trap or an explicit exit 132 in the code |
| 65   | needs-human | the worker refused the request (bad input or an unsafe path, e.g. a symlinked mirror) |
| 69   | infra       | the repo was missing on the worker; never ran |
| 70   | infra       | the worker's runner failed; never ran |
| 127  | infra       | a command was not found on the worker (`<tool>: command not found`; the line names the tool, e.g. pnpm): a tool missing on that worker, not the code - run it here with `RRUN=0 <command>` and tell the owner. A tool that is not installed on this Mac either (not on PATH, in no `node_modules/.bin` of the repo) is the repo's own gap: `fail` (`... not installed here either ...`), e.g. a lint script calling an undeclared eslint. A shell / interpreter whose script never reached the worker (`bash tmp/x.sh` where git ignores `tmp/`: rrun sends only tracked and untracked-not-ignored files) is `fail` too, naming the script: `` `tmp/x.sh` was not sent to hp: git ignores it here ...`` - move it to a path git does not ignore. It needs the worker's own words naming that file as missing (bash 127, python / node / perl 1 or 2); a 127 without them stays the missing-tool case above. On this machine (`RRUN=0`, a local run) a 127 stays the command's own `fail` |
| 78   | infra       | installing dependencies on the worker failed (`npm ci` / `pnpm install` / `prisma generate`); never ran - the last 25 lines of its npm log are shown, not the whole log |
| 79   | fail        | the DB lane's setup step (`pnpm db:migrate` / `pnpm db:provision`) failed on the worker; the command was not started - its redacted log tail is shown: fix the migration / provision script |

**When the pool itself fails, the job runs on this Mac (2026-11-13).** Every worker unreachable (after
the reconnect wait), a run that is safe to repeat lost mid-run twice (or once, when no other worker is
left to rerun it on), a worker's runner failing (69 / 70) twice, or once when no other worker is left, or
a SIGILL with no other CPU tier left: rrun runs the command here instead of ending infra, with ONE loud line before its output, `rrun: pool unavailable (<reason>), ran LOCALLY on this
Mac`, and route.log target `fallback-local` with `why=<reason>` (the steward's `pool-failing` finding and the dashboard's
`pool-failing:<worker>` alert count these plus worker-side lost / 69 / 70 / 127 / 132 outcomes: 3+ in an hour or
>20% of 10+ runs; it should be rare).
The exit code is then the command's own (`pass` / `fail`, judged like any local run). It never happens for
a busy pool (that queues: 73), a `fail` result, a needs-human code, `RRUN_STRICT=1` (fail-closed, as
dentall's safe-push wants) or a job that must not run on an agent machine: heavy (tsc) and DB jobs,
including a run-local Postgres lane job (a DB job must never meet a real database here). Those end with
the pool's own infra code instead: 75 when no worker could be reached, 69 / 70 when a worker's runner
failed (the runner's code), 76 when a run was lost after its start, 132 for a SIGILL. So
for an agent, `infra` now means the pool could not run it AND it was not allowed to run here: rerun it;
never debug it.

128+N: stopped by signal N (Ctrl-C, a tool's TERM) - `infra`, rerun if you still need it. A command that
dies of SIGILL on a worker (exit 132) is not the code's result either (row 132); on this machine (local
fallback, `RDOCKER_MODE=local`) a 132 stays the command's own `fail`. Any other
code is the command's own (`fail`): after the start only the worker's authenticated EXIT status is
the command's result. A sharded run is the test result when every shard ran (any real shard failure is
the result), `infra` when a shard gave none.
A failing run whose output mentions a missing test DB (`Environment variable not found:
DATABASE_URL`, `ECONNREFUSED` to a DB port) keeps its exit and class and gets one more line, `rrun: N
failures mention DATABASE_URL - likely no test DB on <worker>; rerun with npm run test:db`: a hint,
never a verdict (a real failure must not hide behind it). The fix is placement: a suite that needs a
DB is a db job.
One that says `INFRA: postgres never became ready` also keeps its exit and class and gets `rrun: a test database
never came up on <worker> ... rerun with RRUN_NOT=<worker>`: the database container was too slow to start there.
A failed vitest run (`npx vitest run`, a one-`vitest run` npm script, `npm run test:db`; `cd dir &&` / `--prefix` kept)
gets one advisory line, `rrun: next: rerun only the N failing files: rrun <same command, those files, no --shard>`;
none when unsure (infra exit, >50 files, a lost shard, FAIL lines that disagree with vitest's summary).
Known limitation: vitest file filters are substring matches, so a suggested path can also select another file whose path contains it (every failing file is still included).
Known limitation: `test:db` is trusted by name to forward its arguments to `vitest run`.

Troubleshooting: exit 72 → other rruns of this worktree kept it busy (`rrun --mine`); exit 124 →
the command hit its cap (a hung test runner, e.g. vitest kept alive by open DB handles: the silence line
names the last test file; fix the teardown, or `RRUN_TIMEOUT=<min>` if it is really that long). Falls
back to the laptop every time (`pool unavailable ..., ran LOCALLY`) → `rdocker doctor` (the push over ssh
is the reachability test). Exit 73 → the job queued on its best worker for `rr_wait_min` and never got a
slot (the queue lines name the holders). Exit 75 → no worker could
start it (check `rdocker status`, then rerun). A `... mention DATABASE_URL` line → rerun through `npm
run test:db`, which provisions the DB. Exit 132 → a worker's CPU could not run this repo's code; just
rerun (`rrun --where` lists the skipped workers as `never this repo crashed there with SIGILL ...`).
Exit 76 → the link or the result was lost after the start (rerun; a DB job: check its side effects); with
`local output write failed (... No space left on device)` it is this Mac's disk: free space, then rerun.
Exit 77 → `rrun: needs-human (exit 77, 0s; no eligible worker for this job (class heavy, predicted ~15m):
laptop takes only light/normal/db jobs (this is heavy); ...` - every worker's fleet.json eligibility
rules it out (tell the owner).
A docker command refused with exit 1 inside a job → it targeted another run's container / network /
volume, or an unscoped prune (see Docker scope above). Exit 78 → `npm ci` / `prisma generate` / a local
package rebuild (`npm run <script>  (in ./<pkg>)` above it) failed on the worker (log tail above it);
fix the lockfile / schema / build, or `RRUN=0` to run locally. Works locally but fails on the worker
with a missing file → it is gitignored and not an allowlisted env file: commit it, or generate it in the
command. First run in a repo is slow (history push + `npm ci`); later runs add ~1-3 s.

## Pool scheduler: finish time, shards, hedges

Every job is re-planned from a fresh probe of every enabled worker (one ssh each, in parallel), so a
worker that sleeps or drops out is skipped on the next job and one that comes back (or is added to
fleet.json) is used once it answers.

- **Down memo (2026-11-13).** A worker that does not answer the probe at all (the 4 s timeout, or ssh
  cannot connect: timed out, refused, no route, unknown name) is written to
  `~/.local/state/rdocker/down/<alias>.json` (first and latest no-answer, count; shared by every client
  on this Mac) and jobs do **not probe** it for 60 s, then 120 s while it stays silent (a cap kept short:
  nickmbp comes and goes during the day). So only one job per window pays the timeout; the rest plan in
  well under a second. Any answer (busy and share-off count) deletes the memo at once. A connection
  that is closed or reset after connecting (a busy sshd) or an answer that was an error is never
  "down". `rrun --where` always probes every host and updates the memos from what it sees (a silent
  one shows `(no answer in 6.0 s; jobs skip it for 60s)`); a job skipping a host shows it as `down
  (skipped, not answering since HH:MM; next check in Ns)`. No daemon: rrun reads and writes the memo.
  When 3 or more workers, and at least half of those asked, miss the same probe, that is this Mac's own connection
  stalling (measured on the Air 2026-12-26): they are asked again after 2 s and none is skipped (`own_link_down`). Memos most workers got within 10 s are ignored too.
- **A dev push goes first (2026-12-13).** rrun looks up its own process tree (`ps`): an ancestor `node
  .../scripts/safe-push.mjs` marks every job of that run as a push job (`rrun: part of a dev push: this job
  goes before other waiting jobs`). Nothing in the repo or the environment switches it on. There is still no
  queue for ordinary jobs; a push job jumps them like this:
  - **Waiting.** It holds its `~/rr/wait/<pid>` file locked (the lock dies with it). Before each try it writes
    there, from the held slot locks alone, what others must not take: `all`; `heavy` (every heavy lock is
    held: lighter jobs keep using free slots, so a heavy push can then wait for one of them to end); or `-`
    (nothing runs there whose end would help). Ordinary runners
    waiting there, or arriving, take no such slot (`gate=push`, runs.log `wgate=push`); the push job tries
    every 1 s (others 5 s). Push jobs do not hold each other back, and are never sharded, hedged or timed out
    onto this Mac (nor when a Codex agent started the push). Nothing running is stopped: it gets the **next** slot that frees. A push needs one slot
    at a time, so no worker is closed to other jobs.
  - **Push machines.** fleet.json top-level `"push_hosts"` (in order). A push job goes to the
    first that is up and can start within 5 min, whatever its ordinary rank (`max_cost_s` does not apply to
    this choice); else the normal ranking (down, share off, drained or a long queue fall back at once). One
    waiting on its push machine looks elsewhere only after 5 min there (a drained one refuses it at once).
    `RRUN_NOT` / `--host` still win: a pin that excludes a push machine removes it from the push too.
  - **Limits.** A runner is the one its client sent, so a Mac that has not pulled this yet (and jobs already
    waiting at the pull) neither yields nor gets priority. The 60 min slot wait (73) still applies.
- **A worker that is down** is left out of the job's order (no connect attempt, no note; `rrun --where` adds
  `not tried`) while another worker could take the job (free or busy with a predicted finish). When a worker
  cannot be reached but another only said "busy", the job waits and re-plans; it ends 75 (or runs here) only
  when no worker could be reached.
- **Optional workers.** `"optional": true` in fleet.json (`nickmbp`: often away from home, a nice
  addition) = nothing warns while it is down: `rrun --where` adds `optional: not tried`,
  `rrun --jobs` lists it as `away`, and rd-steward records it as `away (optional)` with **no finding**.
  When it answers it is a candidate that ranks on its predicted finish + 15 % (`rr_optional_margin`), so it
  never wins a tie with a regular worker (the Air vs hp or the laptop), only a clear lead. A non-optional worker that is down gets the
  steward `unreachable` finding. ROLLOUT: a client older than this rejects the unknown field (whole
  fleet.json, one-host fallback), so add the field only once every client runs this code.
  A worker that cannot take the job now (short of memory, no slot of its kind, paused, share off) never
  counts as that other worker: then the down one stays in the order, tried last.

- **Slow-disk machines take only loaded, short jobs** (expected to finish there within `max_cost_s`, at the load the machine has right now)**.** fleet.json `ready_hosts` (mini-a, mini-b: 5400 rpm disks, where copying
  a project's packages takes minutes): a job goes there only when its packages are in the project's own copy there or a
  ready copy of every package set it needs is waiting. They keep up to 40 ready copies, of every package set used
  there in the last two days (other machines: 6, one hour). runs.log says `setup=spare` for a job that took ready copies.
- **Browser jobs.** Class `browser`: Playwright or Puppeteer in the command (also as inline code, `node -e "require('playwright')"`), in the npm script it runs, or in the
  shell / node script it names. It plans 3 GB and goes only to a machine in fleet.json `browser_hosts` (the
  laptop) or `browser_also_hosts` (nickmbp, which keeps all its other work); no other worker is a fallback. Screenshot
  baselines differ between them (Linux and macOS draw text differently): pin one machine to compare those. While nobody browses there (no run holds a slot or waits, no `laptop-browser`
  is open) the laptop also takes ONE light or normal job expected to last at most 10 minutes (`rd_pool.is_filler`); a
  second slot stays free, so a browser job that arrives starts at once. A command that also needs 8 GB or more (guard
  tier, server test type-check) keeps its own class: split it. Interactive browsing: `scripts/devtools/laptop-browser`.
- **`db_hosts` (fleet.json, top level).** Machines that take db jobs on top of their `classes` (minim4, and airm2 with a
  2 CPU / 2 GB VM; their Docker is the worker account's own, `share/mac-user-colima.sh`). A waiting rrun brings the runner it started with,
  and one from before this key cannot find that Docker; it does not know the key either, so it never goes there.
  A failed run's containers are removed there at once, not kept: rd-doctor does not cover that engine.
- **Memory per job (2026-11-21).** The command is read together with the shell scripts it carries packed (base64, gzip, xz) or runs
  from a `.sh` file. A job plans light 1 / normal 2 / db 2 / build 3 / heavy 6 GB; a db job that
  also type-checks (any `run-guard-tier.mjs`, or tsc / typecheck in the same command) plans **8 GB**, and
  dentall's server test type-check however it is called (npm script or `.mjs`; it peaks near 10.4 GB) **11 GB**. A
  worker whose total RAM minus 1 GB (a Mac: minus 2 GB and its free-memory floor) is under a job's need never takes it (`--where`: "needs about 8 GB; it
  has 8.5 GB"). A job
  that needs over 60 % of a worker's RAM is priced there behind the whole line (`rd_pool.tight`): it starts only when
  nearly nothing else runs. A browser job with `typecheck:e2e` (0.65 GB) keeps its 3 GB. The total is the probe's live reading (`mem_total_mb`, 2026-11-25), so a RAM upgrade counts at
  once; fleet `mem_gb` is only the fallback for a worker that did not answer and for an unprobed plan. A guard tier placed as a 2 GB db job swapped the 8.5 GB laptop to load 37 for 90 minutes.
  Since 2026-11-24 a guard tier (`run-guard-tier.mjs`) is a **heavy** job, not db: dentall verified its
  needs-install members use no database, Docker or outside network, so a worker without Docker may take it.
  It still plans 8 GB; chained with a DB command it stays db.
  **Big checks** plan at least **5 GB** in whatever class their name gives them, and never fall back to an agent's
  Mac (a Codex agent's job still may: its jobs never wait for the pool): `check:tenant-context-coverage`, `check:enqueue-trace`, `check:trusted-infra-callers`, `check:db-all`,
  `route-matrix-extract.mjs`, `gen-demo-endpoints.mjs` (measured 4-5 GB each on every worker), and any
  package.json script whose body runs one of these or sets `--max-old-space-size` to 1000 or more. Their `:self-test` runs are small
  and keep the class default. As "light 1 GB" jobs they fell back to a 16 GB Mac and filled it.
- **Eligibility first, and hard (2026-11-11).** Optional fleet.json fields per worker: `classes` (the
  job classes it takes: `light` / `normal` / `heavy` / `db` / `build`), `max_cost_s` (the longest
  predicted command it should take, in seconds on that worker: the evidence prediction below, no
  momentary load factor; **soft since 2026-11-13**, see Placement - it no longer excludes a worker) and
  `cold_ok: false` (a manual override: never a job whose packages are not prepared there yet - a
  warm-only worker). **No cold budget since 2026-11-21:** before, a worker whose measured cold-setup
  p75 was over `rr_cold_budget_s` (60 s) took warm jobs only, which left the laptop (cold p75 ~150 s)
  idle while hp queued for many minutes. Now a cold worker is a candidate like any other and competes
  on its finish estimate, which carries its cold setup (see **setup** under Placement). No field = no limit. A heavy job never goes to a worker with `heavy_slots: 0` (it could
  never get a slot there) - read from fleet.json too, so it holds for a worker that did not answer the
  probe and for an unprobed plan (one worker, `--host`) - nor to one whose probe `heavy_cap` is 0 (its RAM or
  share level allows none, below).
- **Heavy slots size themselves from RAM (2026-11-25).** Fleet `heavy_slots` is only a **ceiling**: a worker
  hands out at most floor((total RAM GB - 4) / 8) heavy slots (4 GB kept for the OS and ordinary jobs, 8 GB
  per heavy job, or the job's `need_gb` when larger; the total rounded up to whole GB, since Linux reads a
  24 GB box as ~23.3), never below 0, read live on every pass of the slot wait. 24 GB -> 2, 32 -> 3, 40 -> 4,
  64 -> 7 (then the ceiling). A total that cannot be read never restores the bare ceiling: the same rule
  runs on fleet `mem_gb` (sent with the job and the probe request), and with that unknown too at most 1. So
  a RAM upgrade needs no fleet edit: hp is set to the ceiling 6 and its RAM
  decides (hp froze on 2026-11-25 with 3 heavy x 8 GB = all of its 24 GB). The rule has one home,
  `ram_heavy_cap` in `rr_runner.pl`'s share-spec block: the runner's `share_caps` applies it first (the share
  level can only lower it further), and the pool probe, which splices that block, reports the result as
  `heavy_cap` (plus `heavy_ram_cap`, the RAM step alone, so `--where` says which one bit); the probe request
  carries the job's `need_gb`, so both count a larger job the same way. A heavy job sent where no heavy slot
  can exist is refused at once with 73 and the reason: `UNAVAIL heavy-slots` (fleet 0), `UNAVAIL ram-total`
  ("this worker has N MB of RAM") or `UNAVAIL ram-cap` (the share level). `--host` and a one-worker fleet
  send the same `cls` / `need_gb` / heavy fields whenever the host has a fleet entry, so the runner's heavy
  cap and memory gate hold there too; only a bare host with no fleet entry keeps the plain slot logic. A worker that fails one is **not a candidate at all** for that
  job: not ranked, not the wait host, no shard, no hedge. `rrun --where` lists it as `never <why>`.
  **SIGILL is measured too (2026-11-13), no field:** the probe reads each worker's x86-64 level (1-4)
  from its CPU flags (`/proc/cpuinfo`, macOS `sysctl machdep.cpu`; v2 = cx16 pni ssse3 sse4_1 sse4_2
  lahf_lm popcnt, v3 = + avx avx2 bmi1 bmi2 fma movbe abm f16c, v4 = + AVX-512) and this repo's
  SIGILL runs (`runs.log` `outcome=rc=132`) in the last `rr_isa_days` (7, capped at `rr_history_days`).
  Judged across the pool: a crash on a tier below a newer known tier skips that worker and every worker
  whose CPU is no newer for this repo (other repos still run there) - one crash on mini-a (v2) also
  skips mini-b (v2) while hp (v3) takes it; a crash on a worker whose tier is unknown skips that worker
  only. It skips **nobody** when a higher tier crashed too, when only the top known tier crashed, or
  when it would skip every worker left: a SIGILL everywhere is the code's own, so a repo is never
  locked out. A 132 row is not counted in the worker's infra rate. A new `history_since` forgets it.
  Nothing eligible → exit 77 at once with the reasons. A plan without a probe (`--host`, a one-worker
  fleet) checks the class only. `history_since` (a unix epoch, per worker): its `runs.log` rows before
  it are ignored - set it at a hardware or config change. New fields need the matching code on every
  client first: an older rd_fleet rejects unknown fields and would ignore the whole fleet.
- **Placement = earliest predicted finish, from evidence (2026-11-11; by finish, not "free first",
  since 2026-11-13).** Every number comes from the
  workers' own `runs.log` (read on the worker by the probe, offsets honoured, rows since `history_since`
  and in the last `rr_history_days` (14); rates over the last `rr_history_rows` (300) of them; timing
  from completed runs only, rc 0/1). `eta = setup + queue + run + rtt + risk` is the predicted FINISH:
  - **run**: a command is **repo + argv** (2026-11-13: `npm run test` is a different script in every
    repo; dentall's took 30 min where another repo's took 5 s and was predicted from it). This worker's
    median of the exact command (3+ runs); else the pool's median of it, scaled by this worker's per-kind
    ratio learned from commands both it and others ran (3+ pairs; without pairs its bench `speed`,
    calibrated on the workers that have a ratio); else its own 1-2 runs; else its median for the
    command's kind in this repo (tsc, vitest files / dirs / suite / shard, test:db, lint, build, check),
    then the pool's; else the kind across all repos (`kind-any`, never below the class default). A full
    suite and a run of named files are different kinds (2026-11-24: mini-b ran a full `npm run test:db`
    for 7.7 h): `test:db` / `npm test` with a file or name-filter argument (shardable's rule: dirs and
    globs still mean the suite), a `-t` filter or a `--shard` is the `-files` kind, so a full suite is never priced from targeted runs;
    the per-worker ratio still learns from both. The
    class default (`rr_job_cost_s`) / bench speed is the last resort. **Wild misses are fed back:** a run
    that took over `rr_miss_x` (5) x its `pred_s` and 30 s more (any outcome, a cap kill too; runs.log
    `pred_s` vs `cmd_s`, route.log `miss_x=`) lifts the estimate of that command to that run's time on
    every worker (`(own+miss)` / `(pool+miss)`) until it has 3 runs there. Then multiplied by ONE contention
    factor and divided by the memory factor seen now (the memory factor falls to 0.1 when free memory is
    barely the job's need): the larger of the learned slowdown at the concurrency the job would join
    (min(busy + waiting + 1, the slot cap)) and 1 / (CPU share x memory factor, floored at 0.01), x load
    / threads (at least 1) when load / threads is at least `rr_overload_ratio` - the worst source, never their product. `rr_cont_aware 0`: the second
    term alone, its load factor only on a worker with a free slot, as before.
  - **ranked on a pessimistic run where it is uncertain:** a command with 3+ runs there ranks on its
    median; any other estimate ranks on it x 1.25 (`pool`), 1.5 (own 1-2 runs, `kind`, `pool-kind`) or 2
    (`kind-any`, `default`), so a guess never beats a measured worker by a hair. `rrun --where` shows
    both as `run` `48s` or `40s-80s`.
  - **setup**: one of three states, decided by the runner's own deps rule on its full deps stamp
    (lockfile digest + the worker's `node -v` + the install args): `ready` (the mirror this run uses
    there already holds that stamp: a checkout), `clone` (npm only: the worker's store entry for that
    stamp has it, copied in - measured 33-81 s median on hp / trialvm) or `cold` (an install: also when
    only another worktree's mirror, or another Node version, has the packages, and always for pnpm
    without its exact stamp). Each run is priced on its own mirror: a worker's second shard, or a
    retry / hedge / move while this rrun holds lane 0 there, uses the next process lane's mirror.
    Each state is the p75 of that worker's runs.log prepares of the same `setup=` kind,
    else 2 s ready / 60 s clone / 90 s cold; + 30 s without the repo's git mirror. A probe asked without
    a worktree id (`rdocker warm`) prices ready and clone together (`warm`). A cold setup is corrected by what happened
    (2026-11-21), so a wrong estimate cannot keep winning jobs: it is multiplied by the worker's
    overrun factor (the median actual / `spred_s` of its last 5 cold prepares, 1x to 4x; faster never
    discounts it), and is never below this repo's slowest recent cold prepare on that worker (its last 10:
    one big install is not outvoted by cheaper ones in the same repo; runs.log keys it by repo, not lockfile). `spred_s` logs
    the estimate before that correction, so the factor never feeds on itself.
  - **queue**: 0 when the worker has more open slots of the job's kind (a heavy job: a heavy slot) than
    runs already waiting there (the probe counts the runner's `wait/` queue), else when one frees up
    after those waiters got theirs. **Open slots** are what the runner really hands out now: the
    probe's `slots_cap` (fleet slots scaled by the share level, under `~/rr/slots.cap`: one number; a
    file that is too long or not just a number - or not a regular file - reads as 0 in the runner and the
    probe alike, fail closed; a symlink is ignored), of which only
    `rr_slots_base` (2) while the worker has no spare room (the runner's own `spare_room`: free memory
    under `rr_spare_min_free_pct` 25 % or load per CPU over `rr_spare_max_load` 1.5, or no reading).
    Only holders of open slots count (probe `held`: slot index + age; the runner tries slots 0 .. open-1),
    so free base slots with the spare ones held is a free worker. Inside the **spare growth gap**
    (probe `spare_age_s` < `rr_spare_gap_s` 60; `spare_busy` = the stamped count) the open count is that
    count (never below the base), counted as the runner does: free base slots by index, then spare slots
    while the held count stays within it - so placement never shows a growth slot the runner would
    refuse, nor hides a refill it would grant; any holder's end frees one, and the gap's end (then one
    per gap up to the cap) is an earliest growth time in the queue estimate. An older probe without the
    fields, a gap that is over, or `rr_spare_gap_s` 0: no gap. Shards and the `--where` `free`
    column use the same count (free open slots less the runs waiting). **Learned concurrency**
    (`rr_cont_aware`, 1; 0 = the constant base and no ceiling, the probe then skips the curve): the probe
    reads a per-worker contention curve from runs.log (`ev.cont`: each completed run of 5 s+ whose exact
    command ran 3+ times there gets the mean slots held during it, rounded, and its time over that
    command's median there; the last 2,000 such runs, the 14-day window). A level counts with 30+ runs; the
    fit is monotone (more jobs never faster), linear between levels, proportional past the last (no more
    throughput). From throughput n / slowdown(n) over 1 .. fleet `max_slots`: **base** = the last n still
    gaining `rr_knee_gain` (10 %) over n - 1 (clamped to 2 .. max_slots) and **top** = the largest n within
    90 % of the best. They become the header's `slots_base` and `conc_max`; the runner applies `conc_max`
    like `slots.cap`, after the share level, to the slot count and the CPU share (slot indexes, as `slots.cap`:
    a lowered ceiling takes full effect as the jobs above it finish; placement ignores holders past it,
    as the probe omits those past `slots.cap`). Between base and top the
    spare rule (load, free memory, growth gap) still decides - which is also how a worker gets explored
    again once its high-n rows age out. No curve = the constant base and `max_slots`. hp's fleet slots are
    8 (its learned `top` is the contention cap now; heavy: the ceiling 6, so its RAM decides - 2 at 24 GB,
    3 at 32 GB), and its `history_since` drops the rows from before its 2026-11-28 fstrim fix.
    Each holder holds
    its slot for its command's median **hold** there (prepare + command; probe `jobs[].hmed`, else the
    command median, else the worker's typical hold `ev.hold`) x `rr_queue_overrun_x` (1.3), minus how
    long it has held it; a holder already past that has at least `rr_queue_age_k` (1.0) x its age
    left. Each waiter then holds a slot for the typical hold x 1.3.
    **Calibrated 2026-11-23** ("accurate, tune it with data"): rd_pool's own queue code replayed on
    probes rebuilt from 48 h of every worker's runs.log, against each job's measured `slot_s`
    (actual / predicted wait, median and p90, 2,773 placements on a full or queued worker):
    before 30.6 / 450 (hp 41, ethanair 36: a worker with runs waiting but one slot "free" read as
    queue 0 - 2,166 such placements waited a median 65 s; a running job past its median was priced as
    nearly done; prepare time and the 1.32x overrun under load were missing), after 1.06 / 12
    (3+ waiting: 75 -> 1.00). Tonight's case: ethanair at share medium (3 of 7 slots), 18 runs
    waiting, mini-a idle - it read as free. Every rrun's `route.log` line now carries `qpred_s` (the
    placements' predicted slot wait) beside the measured `slot_s`: re-tune from those
    (`rd-measure.py --keep` fetches the logs; it also keeps every fetched log in `~/.local/state/rdocker/logcache`). A holder past its estimate: at age a with a scaled
    median c it has max(c - a, `rr_queue_age_k` x a) left, so the age floor takes over from a = c / 2.
  - **risk**: p_infra (infra outcomes / fairly started runs, a 3 % prior over 30 runs) x (setup + half
    the run lost + a rerun on the best other worker). An unreliable worker loses only when that costs.
  - **slow workers (`max_cost_s`, soft; firm on `ready_hosts`):** a worker whose prediction for the job is over its
    `max_cost_s` is still a candidate, but ranks on its pessimistic run (p90 of its
    own runs) and goes first only when that finish beats the best other worker's by `rr_slow_gain_ratio`
    (25 %) of it + `rr_slow_gain_s` (15 s); otherwise it is tried after the others. Owner: "if they're
    just waiting it wouldn't hurt to use the Mac Mini ... I don't want to be constraining this in a way
    where we'll accidentally take even longer because we're predicting the wrong times." The margin
    applies only over `max_cost_s`: a worker under it (a cold laptop with a short run) pays only its
    cold setup in the eta, no margin. The minis take `db` jobs too since 2026-11-21: a pinned dentall `test:db` trial passed on each
    (Docker up; `postgres:17` pulled in 40 s / 46 s; the job at ~3.2 GB of 8 GB; 1,573 s on mini-a and
    1,697 s on mini-b vs 1,577 s on a loaded hp, of which 340 s was hp's slot wait).
  Each job logs its prediction (`pred_s=` in `runs.log` and `route.log`) next to the real `cmd_s`.
  Order tried: every worker that can take the job now (free or busy with an eta) by eta, slow ones that
  did not win after them, then the ones with no eta (low memory, no slot of the kind), down, off. The
  job queues on the first (see "How many at once": no bounce, one move). `rrun --where` shows per worker
  `queue` (with how many wait there), `run (from)`, `setup` (its state and estimate: `clone 53s`), `infra` and `finish`, a `(slow: ...)` note,
  and `pick: hp (earliest finish ~3m: queues there about 50s behind 2 waiting, then runs; ...)`.
- **Overloaded workers are held off.** A worker whose 1-min load per CPU thread is at least 1.5 at probe
  time (`rr_overload_ratio`, 0 = off) counts as busy even with a free slot, and its compute estimate is
  multiplied by load/threads (the contention factor's load term; the learned curve replaces it only when
  worse): it gets a job only when it would still finish first (2026-11-10: the WSL
  laptop, 8 threads, reached load 19). `rrun --where` marks it `(overloaded: held off)`.
- **Test jobs get a fair CPU share.** The runner sizes each vitest/jest job (each shard too) by the threads free when it starts: floor(min(cores - the shares of the jobs already running there, threads - 1-min load) / (1 + the jobs there still preparing)), at least the floor share max(1, cores / slots) and at most cores (cores = the threads the worker's share level allows, all of them without a switch; slots = as the level allows them, lowered by `slots.cap` / the learned ceiling). Each started job records its share in `~/rr/slots/<i>.cpu` for the jobs after it. So a lone job on an idle 20-thread worker gets ~18 workers instead of 1, a burst splits the free threads evenly, and a job arriving while the threads are taken gets the floor share; an unreadable load = the floor share. Jobs size themselves one at a time (`~/rr/slots/.cpu_lock`, 2 s at most, then the floor share), so a burst never hands the same free threads out twice. It uses `--maxWorkers=N` for `vitest run` / `jest`, or `VITEST_MAX_WORKERS/_THREADS/_FORKS` for an `npm test`/`npm run` script that is one plain vitest command. It skips the cap when you set a worker/pool flag or those env vars yourself, or when a vitest/jest config in the cwd names a limit (e.g. `fileParallelism: false`), and for an npm script running jest. Capped runs end with `[cpu_share=N ...]` in `runs.log`, and the cache key is unchanged.
- **Vitest shards (default on).** `vitest run` with no file arguments (or only dirs / globs) and 2+
  free workers is split with vitest's own `--shard=i/n`, in shares proportional to each worker's
  **predicted rate** for this job (1 / its predicted run): shards go one at a time to the worker that
  would then finish its share soonest (<= its free slots, 8 in all). A worker whose single shard would
  take over 2x the fastest worker's gets none (2026-11-11: a laptop shard hit the 30-min cap). A second
  shard on the same worker gets its own "lane" mirror (`<repo>-<12 hex>`, reaped like any mirror; one per
  worktree lane and shard, never shared). Output
  lines are prefixed `[shard i/n host]`; a merged `Test Files` / `Tests` summary is printed last; the
  result is the test result when every shard ran (see the exit-code section). A shard whose worker is
  lost before GO moves to the next worker (lost after GO: rerun once, as for any vitest job); if no
  worker takes it, it runs on this machine only when the run holds the worktree alone (a build with
  `--outputs`); in any other sharded run that shard ends with exit 75 (infra: rerun it), because a run's
  hold on its worktree is chosen once at its start and never changes. Never sharded: DB jobs (also a `vitest run` whose suite
  needs a test DB: the package has a `test:db*` script, its vitest setup files read
  `process.env.DATABASE_URL`, or a `*.db.test.*` file is in scope - then the whole run is a db job),
  `--watch`, `--ui`, `--coverage*`, `--shard` already, json/junit/blob reporters, `--outputFile`, named
  test files, `--host`. `RRUN_SHARD=0` = never, `RRUN_SHARD=n` = force n shards (`rr_shard: false`
  turns auto off). A worker with `"shards": false` in fleet.json never gets a shard, nor a shard's
  failover; it still takes whole jobs.
- **Hedged duplicates (default OFF: `RRUN_HEDGE=1` or `rr_hedge: true`).** For tsc / lint / vitest /
  jest only (never DB, never builds): once a run has taken 2x its expected time and a free worker with
  a 3x better eta shows up (re-probed every 15 s, `rr_hedge_poll_s`), one duplicate starts there with
  its output held. The first to finish wins and the other is stopped. If the duplicate wins, the
  original's partial output is already on screen and the duplicate's follows after a marker note.
  That is why it is off by default.

## Rentable Mac workers / share switch

A Mac can be a pool **worker** (never the home): fleet.json `os: "mac"`, role `worker`, e.g. `nickmbp`
(Nick's M5 Max, `rd-nickmbp`, port 2222) and `airm4` (the owner's MacBook Air M4, `rd-airm4`, port 2222;
opt-in, `optional: true`, no `db` class: no Docker on a 16 GB Air). Jobs run as a hidden non-admin `rd`
user with its own sshd (key-only, Tailscale-only); nothing touches the owner's account. It stays
`enabled: true`: whether it takes jobs is the **owner's live switch**, read on the worker before every job
(no fleet.json push, no reinstall).

- **Switch:** the owner runs `rdocker-share off|low|medium|high|cpu <10-100>|ram <GB>|stop|status`
  (`share/rdocker-share.sh`), or uses the SwiftBar menu (`share/rdocker-share.1m.sh`; `share/README.md`).
  It writes `/Users/Shared/rdocker/share`, one line (on Linux `~/rr/share`; `RR_SHARE_FILE` overrides): a
  preset word or `cpu=<10-100> ram=<GB>` (either or both). Old words: `some` = medium, `max` = high.
  **No file = everything**, so Linux workers behave as before. A file with anything else = off. The rules
  live once, in the `share-spec` block of `rr_runner.pl` (copied verbatim into `rdocker-share.sh`, spliced
  into the pool probe; a test keeps the copies equal).
- **What each level means:** `off` = no new jobs (running ones finish): the probe reports state `off`
  (`rrun --where` shows it, plus a `share` column), it is tried last, and its runner refuses at once
  (exit 73 + `UNAVAIL share=off`, also when switched off while a job waits for a slot), so rrun moves to
  the next worker. Presets: `low` = 25 % of the cores + a RAM cap of 25 % of the memory, `medium` = 75 % +
  50 %, `high` = all cores and no RAM cap (like no share file; the memory guard still holds new jobs back); custom = the given CPU % and GB. The CPU % scales the slots and heavy slots
  (floor, min 1; heavy after the RAM rule above lowered the fleet ceiling) and the cores the jobs share (fair
  CPU share above); the RAM cap allows one job per 2 GB
  and one heavy job per 6 GB (0 = no heavy job there: heavy-ineligible like fleet `heavy_slots: 0`, and the
  runner refuses one at once with 73 + `UNAVAIL ram-cap`), caps one job's node heap at 3/4 of it, and a new job
  waits (`gate=mem`) while the `rd` user's processes already use it up; the probe's `mem_room_mb` lets the
  scheduler see it. On nickmbp (18 threads, 64 GB) `some` / `max` give exactly the old slots and VM.
- **Memory guard (every Mac worker):** a new job starts only while macOS memory pressure is normal and free
  memory stays above a floor (20 % of RAM, at most 4 GB) after the job's need; otherwise the runner refuses
  at once (73 + `UNAVAIL memory`: "its owner's own apps need the memory now") and the probe reports
  `paused` (state `paused`, ranked with `off`). Running jobs are never stopped for it.
- **Off now (stop jobs):** `rdocker-share stop` (or the menu item) writes off plus a request that the root
  daemon `rd-worker-mac` turns into USR1 for the `rd` user's runners only: a job before GO is refused like
  share off (it moves on, nothing ran), a started command is stopped like a client KILL (runs.log
  `interrupted`, never a pool failure).
- **A Mac that is worker and agent (the Air, Nick's MacBook Pro):** heavy work never runs on the agent's
  Mac, unless that Mac is a worker with its share switch on. `rd_pool.is_self` finds the fleet worker whose
  ip is one of this machine's own addresses; while its share level here is on (low / medium / high /
  custom, `rd_pool.self_share`) its own agents' jobs go to its own capped `rd` worker FIRST (over ssh, like
  any worker, under the share caps; no optional margin, wins a tie), overflowing to the pool when its slots
  are full or its classes do not take the job (db jobs from the Air still go to the pool). Share off, no
  share file, or unreadable: it is left out of its own plan (`rrun --where` shows it as `self` with why).
- **Docker on a Mac worker = Colima as `rd`, on purpose.** This is the scoped exception to "never start
  Colima" (that rule is for CLIENT Macs). Before a db job, or on a job's first docker call through the
  rrun shim, the runner checks `docker info`; if the engine is not answering it runs `colima start
  --vm-type vz --vz-rosetta` (linux/amd64 images work) sized by the level (12 CPU / 24 GB x the CPU %:
  max 12 / 24, some 6 / 12 as before, never more than the cores, the RAM cap or half the memory; disk
  20 GB, sparse; an existing VM keeps its size) under the `~/rr/colima.lock` mkdir lock. No engine within 120 s
  (`RR_COLIMA_TIMEOUT`) = exit 73 + `UNAVAIL docker`, and the job moves on; the start keeps going in
  the background (a cold start is about 90 s), so the next job finds it up. An already-running Colima
  (also one started by hand) is used as is; a level change resizes it only on its next start.
  After each start the VM's own internet time service is switched off: the VM's clock follows the Mac's (Lima), and
  with both a database's `now()` jumped back 0.1 s every few seconds.
  Lima corrects only gaps over 0.1 s, so each db job also makes sure one clock holder runs (`$CLOCK_HOLD` in
  `rr_runner.pl`, lock `~/rr/state/clock-hold.lock`): four times a second it moves a clock that is behind forward and
  runs one that is ahead a tenth slower, so `now()` stays within 1 ms of the Mac and never goes back. macOS steps the
  Mac's own clock by about 50 ms now and then; that gap is closed in about half a second. It ends with the VM. A gap over
  20 ms is a line in `~/rr/log/clock.log` (UTC; negative = the VM was behind; `unseen_s` = time since the last look).
  With the share **off and no slot held**, the probe (and a job's end) runs `colima stop` in the
  background. No root, no LaunchAgent (`rd` has no GUI session). Log: `~/rr/log/colima.log` there.
- **Stays in the pool by itself (sticky share).** The share level survives sleep, wifi changes,
  Tailscale reconnects and reboots; nothing but the owner's switch turns it off (capacity can only dip
  for a while: the overload hold-off, the doctor's self-lifting health pause). One root installer,
  `sudo sh share/setup-mac-worker.sh` (re-runnable; THE way to set up or re-provision a Mac worker: the
  share switch seeded off FIRST, before any account or sshd (folder owned by the owner or root, else it
  refuses; an existing setting is kept, so a Mac with no share file ends up off), the `rd` user, its keys
  from fleet.json `client_keys`, the sshd on 2222 bound to the Tailscale address only, no forwarding,
  reloaded only when its config changed, `DenyUsers rd` for macOS Remote Login (drop-in), node per
  `pool_node_major`, `--docker` for colima + docker, SwiftBar + the plugin), which ends with
  `share/install-worker-mac.sh`: the switch, rd-doctor, the power sampler,
  the owner's reporter refresh and `com.rdocker.worker` (`share/rd-worker-mac.sh`, RunAtLoad + KeepAlive):
  while sharing is on (any level but off) the Mac stays awake, lid open or closed, plugged in or not (`pmset -a disablesleep 1` + `caffeinate -s` on AC /
  `-i` on battery; released below 10 % battery, held again from 15 % or on AC; needs `install-worker-mac.sh` re-run as root), and it re-kicks `com.rdocker.sshd` (bound to the Tailscale address only) when
  that address is up but nothing listens. A Mac that is already a worker gets newer root files with one pasted line:
  `share/mac-bundle.py --refresh --out FILE` prints it and the staging command (`share/refresh-mac-worker.sh`: only
  what differs, no job or sshd touched, ends with OK or FAILED). A lent Mac owner's reporter cannot read `rd`'s `~/rr`,
  so `com.rdocker.runs-public` (as `rd`, every 30 s) publishes the finished runs and the number and mean age of the
  waiting ones in `/Users/Shared/rdocker-runs` (`runs.log`, `wait`); older than 2 min, the reporter sends `queued` and
  `waitS` as null (not known), never 0. rd-doctor on macOS ignores `lost` rows logged within 5 min of a
  wake (the lid close's own losses, `DOCTOR_WAKE_GRACE_S`) and stops a Colima VM whose engine no longer
  answers after sleep (2 checks, no slot held). A db job's `docker info` probe has a 20 s limit.
  On every worker rd-doctor drains (slots.cap 0 until 3 healthy checks; a drained worker is healthy only with 10 % of disk free, so it does not reopen at the 5 % mark it closed at) after 3 infra failures in 5 min
  (`lost rc=N`, `rc=134`, `error rc=70`, `deps-failed`); `deps-failed` counts once per worktree and per agent
  session, so one project's broken install retried in a loop cannot take the worker offline. A drained worker
  (`slots.cap` 0) takes no new job: the runner refuses at once (73 + `UNAVAIL drained`, also when drained while a
  job waits for a slot), rrun moves on, and the planner ranks it last with state `drained` and no eta, whatever
  still runs there. A cap of 1 or more (or the learned `conc_max`) stays a slot wait. When every worker refuses
  with a reason that clears on its own (drained, the owner's memory, Docker starting: "not taking jobs for now"),
  rrun re-plans within the job's `rr_wait_min` and takes the first that reopens; share off or a RAM rule fails 73 at once.
- **~/rr prune on a Mac worker = the Linux rules, as `rd`.** `rd-worker-mac` (root) runs `rd-tune prune`
  (`server/rd-tune.sh`, installed as `/usr/local/libexec/rd-tune`) as `rd` at start and every 10 min, in
  the background, single instance (`~/rr/state/prune.lock`), nice 19 + `taskpolicy -b` (on a low disk normal priority and four
  deletes at once: one slow delete loses to the jobs that fill it): mirrors / store
  entries unused 2 days, and `~/rr/git` stores unused 1 day that have no mirror (every one-off clone leaves one of
  about 230 MB; the next push makes it again; on a low disk after 1 h, one at a time, before any mirror; never
  while a waiting run names it, and after 7 h while an older client that names none waits); below 25 % free on the `~/rr` volume (Mac default; Linux 20 %) the least recently
  used go until 30 % is free, anything not used in the last 10 min (Linux 30), never a mirror a running job
  uses. Still below HALF of a minimum after that, finished mirrors unused for 1 minute go too, on Linux as well. Under that pressure, with no slot held (it holds them all meanwhile) and only while Colima already runs (never started for it),
  also the Colima VM (its disk is on `~/rr`): stopped containers > 24 h, images and anonymous volumes no
  container uses, never `rdocker.keep` nor a pinned DB image (below), then `fstrim`. The VM's own Docker disk
  (10-120 GB) is measured too, every 10 min and also while jobs run: under 30 % free, stopped containers and
  untagged images older than 6 h go. Log: `/var/log/rd-worker-mac.log`. A Mac not yet
  re-installed can run `rd-tune prune-loop` as `rd` (detached; `~/rr/state/prune-loop.lock`,
  `~/rr/log/prune.log`).
- **/tmp on a Linux worker (rd-tune prune, every 30 min):** entries owned by the worker account whose entry and
  contents went unchanged for a day go (jobs' test fixtures and tool temp folders; dell1 held 1,413 and trialvm
  filled to 96 % before 2026-12-24). Node's `node-compile-cache` stays. Macs: macOS cleans its own temp folders.
- **Docker prune on a non-home worker (rd-tune, every 30 min, no slot held) keeps the DB images.** Stopped
  containers > 24 h and images built > 72 h ago that no container uses go (`image prune -a --filter
  until=72h`, never `rdocker.keep`). `until` tests the BUILD date, so until 2026-11-24 postgres:17 went
  every cycle and the next DB job re-pulled ~450 MB. Now each local image of a `KEEP_IMAGE_REPOS`
  repository (default `postgres`, any tag; env or tune.conf can widen it) first gets a pin: one created,
  never-started container `rd-pin-<repo>-<tag>` (`--network none`, labels `rdocker.keep=1` +
  `rdocker.pin=<repo:tag>`), so docker's own prune keeps the image. When the tag moves to a newer pull,
  rd-tune re-makes the pin on it (removing its own old pin by id) and the old image becomes prunable. A
  name taken by a container that is not a pin is never touched; that pass then skips the image prune and
  prints `rd-tune: pin <ref>: ...`. Remove a pin only by its exact name.
- **Speed:** `rdocker bench-worker <name>` runs the same benchmark as Linux's `rd-tune bench` over ssh
  (on a Mac the script is piped in, nothing installed) and stores `~/rr/speed` there, which the probe
  prefers over fleet.json's placeholder. `rrun --bench` also creates a missing `~/rr` (0700) now.

## Pre-warmed workers (`rdocker warm`)

A cold worker spends 90-140 s on a repo's first job (the git history, `npm ci`, `prisma generate`).
On every client Mac the launch agent `com.rdocker.warm` (installed by `rdocker install`, template
`units/com.rdocker.warm.plist`) runs `rdocker warm`, which does that work before a job needs it, for the
repos this Mac ran `rrun` in during the last 48 h (`route.log`), at most 2 per pass, newest first.

- **Per enabled fleet worker:** probe it (the same probe rrun uses); if its mirror lacks this HEAD,
  push (rrun's own push); if the current lockfile's packages are not there, run the runner's real
  prepare (slot, checkout, overlay, `npm ci` or a store clone, prisma) and stop at READY - GO is never
  sent, so **no command runs** and the runner exits 130. Warm twice = nothing the second time.
- **Polite:** one worker at a time (a `~/rr/state/warm.lock` dir on the worker keeps two clients
  apart), only on a worker running **no job** and with load/CPU below 0.7, at idle priority there (nice
  19, Linux idle I/O class), never queued for a slot, never a worker whose
  share is off (fleet.json `share` or the owner's switch), never Docker (the warm is not a db job, so
  the runner starts no engine on the home machine or anywhere), no allowlisted env files, no
  `route.log` line. A worktree with an rrun in flight is skipped this pass.
- **Every worker is warmed (2026-11-11)**, slow-disk and warm-only ones included: a slow-disk worker
  (the HDD minis, cold setup ~6 min) pays that setup in its eta, so it wins jobs mostly once warm; a
  warm-only worker (`cold_ok: false`) takes only jobs whose packages it already has, so warming is how
  it gets work at all. A detached prepare
  survives a long `npm ci`.
- **When:** a pass every 5 min; between passes an `ssh true` per worker every 60 s, and a worker that
  comes back online (Nick's MacBook waking up) starts a pass at once. And event-driven: a job that
  finds a worker cold for its lockfile queues one background `rdocker warm --once --repo <cwd>
  --after-lock S`, which waits (at most the job's cap + 1 min) for the worktree's lane 0 (the mirror it
  warms; the job's own lane when it runs there) BEFORE it
  takes this Mac's warm-pass lock (so other repos keep warming meanwhile), and warms right after the
  job. If a pass is running then, the request stays queued (`warm-trigger-<key>.pending` in the state
  dir) and the next pass warms it first. One waits per repo + lockfiles at a time; the throttle
  (`rr_warm_trigger_every_s`, 600 s) starts only when a warm really starts; `rr_warm_trigger: false`
  turns it off.
- `rdocker warm --once [--repo PATH]` runs one pass by hand. Log: `~/.local/state/rdocker/warm.log`, one
  line per push / prepare / skip (a repeated skip is logged when its reason changes). Keys:
  `rr_warm_interval_s`, `rr_warm_tick_s`, `rr_warm_window_h`, `rr_warm_max_repos`, `rr_warm_max_load`.
- On the worker, `~/rr/log/runs.log` shows a warm as `outcome=warm ... cmd_s=- argv=true` (stopped at
  READY; nothing ran). Its prepare time is real setup evidence for the scheduler.
- Log mirror (2026-11-24): the loop (never `--once`) also copies each reachable fleet worker's
  `runs.log` (optional Macs and this Mac's own worker included) into
  `~/.local/state/rdocker/logcache/runs.<name>.log`, at most every 30 min, in a background thread
  (one short ssh per worker; the whole log the first time, then the last 1,000 lines). The copy is
  append-only and never loses a line; `rd-measure.py` reads it for a worker that is offline (see
  share/README.md "Turnaround numbers").

## What runs where (automatic)

Commands that name an existing container / compose project are **located first** (asked on both
engines), then routed to wherever it actually lives. If its location cannot be established, the shim
**refuses** (exit 1, `cannot tell where <name> lives ... - refusing to guess`) rather than run on the
wrong engine.

**Lone engine timeout:** a health reading saying the engine did not answer, right after (<= 2 min) a reading
where it did, is re-probed once before anything routes on it - a starved laptop (load 100+) makes single
probes time out, and that alone must not send throwaways to the laptop.

**Blip wait:** when that refusal is only because the mini's side is unknown (unreachable, engine silent,
or its `inspect` did not answer), the shim first prints `rdocker: mini not answering - waiting up to
30s...` and retries the lookup every ~3 s (a forced health probe each time, not counted toward the slow-
link readings) for up to `blip_wait_s` (default 30, counted from the first lookup). Mini back -> the
command routes normally and runs once; not back -> the same refusal as before. No wait when the ssh
master is alive but the tunnel fails (only the forwarder can rebuild it), for `RDOCKER_MODE=mini`
refusals, for the "not a throwaway container" refusal, or on paths that already work without the mini
(pinned laptop containers, throwaway fallback).

| Command shape | Goes to |
|---|---|
| `exec/logs/rm/stop/start/port/cp/inspect/...`, compose `down/stop/logs/ps/...` | the engine that holds it (multi-name `rm`/`stop`/... split across both) |
| ...found on both engines | mini, unless it is pinned to the laptop |
| ...found on neither | default engine (docker prints its normal "No such" error) |
| ...found only on the laptop while the mini can't answer | read-only (`logs inspect port top stats diff wait export`, compose `ps logs top port`): laptop, with a notice. Mutating: **refused, exit 1** |
| ...mini can't answer and the laptop doesn't have it | **refused, exit 1** |
| `run`/`create` with named volumes, ports, env | mini |
| `run`/`create` with a laptop bind mount, or `--network host` | laptop |
| `compose up/run/create` whose rendered config has bind mounts or `network_mode: host`; `compose run -v <laptop path>` | laptop |
| `run`/`create`, `compose run`, or compose global flags with a flag rdocker's tables don't know | **refused, exit 1** (`unrecognized flag <f> ... will not pick an engine`) — see Self-resolution |
| compose whose `compose config` render fails | **exit 1**, compose's own error shown, nothing run |
| containers / compose projects in the **pin list** (incl. fallback pins) | laptop (a pin is a hint; the real location wins). A pinned name found on the laptop keeps working while the mini is unreachable, slow or its engine silent; an **unpinned** laptop container stays refused for mutating commands then (the mini may hold a same-named one) |
| `ps` | both engines merged while the laptop engine runs (one header; exit non-zero if either failed) |
| other commands (`ps`, `images`, `build`, `pull`, ...) when the mini is unreachable / engine down | laptop, with a notice |
| any command except a **new throwaway** container, while the mini is reachable but slow (round-trip > 300 ms, `max_rtt_ms`, on the last **2 consecutive** health readings) | mini — RTT never moves `ps`/`rm`/`inspect`/`build`/... to the laptop |
| anything with `RDOCKER_MODE=mini` while the mini is unavailable | **refused, exit 1** — never falls back |
| anything with `RDOCKER_MODE=local` | laptop |

**Laptop Docker stays off.** Agents may not start it either: the `no-docker-desktop.py` hook blocks
`open -a Docker` / `open .../Docker.app` / AppleScript activate / `docker desktop start` (four sessions had
the habit, 2026-10-15) unless the command carries `RDOCKER_LOCAL_START=1`. Each block is logged with the
session id to `~/.local/state/rdocker/blocked-desktop.log`. The same hook blocks container sweeps by
pattern (`docker rm $(docker ps ... --filter name=...)`, `... | xargs docker rm`, `docker container|system
prune`): every agent shares the mini's engine, so a name-prefix sweep deletes other agents' containers
(twice on 2026-10-15). Remove only your own, by exact name; `RDOCKER_ALLOW_SWEEP=1` if the user asked. rdocker never opens Docker Desktop for a command (`local_autostart`
false; `RDOCKER_LOCAL_START=1 <cmd>` opts in for that one command), and the daemon quits it after
`local_idle_stop_min` (15) idle minutes. When auto mode would fall back to the laptop but Docker Desktop
is not running, the command instead waits up to `blip_wait_s` (30) for the mini and runs there, or exits 1
with "laptop Docker is off ... `rdocker doctor`"; a slow mini is used rather than booting the laptop.
`RDOCKER_MODE=local` while the mini is healthy prints a once-an-hour (per folder) hint to drop it. The
heavy-script safety net (laptop placement) also yields: with Docker Desktop off the DB goes to the mini.

**Fallback policy for creating commands** (`run`, `create`, compose `up/run/create`) when the mini is
unavailable and Docker Desktop is already running: they fall back to the laptop **only if throwaway** — `--rm`, or no named-volume mount and no
`rdocker.keep` label (compose: no named volumes, and the model must be readable). Otherwise exit 1 with
the reason ("... not a throwaway container ..."); retry when the mini is back, add `--rm`, or force the
laptop with `RDOCKER_MODE=local`. A slow (but reachable) mini still gets non-throwaway containers and
every non-creating command; only new throwaway containers move to the laptop for speed, and only once the
engine answered slower than `max_rtt_ms` on **2 consecutive** health readings (`health.json` keeps the last
3 round-trips in `rtt_hist`) - one slow sample never starts Docker Desktop. An engine that does not answer
at all still falls back at once. Containers / compose projects created by a fallback are
recorded in `pins.fallback` (so later commands find them on the laptop - `exec`, `stop`, `rm` keep working
while the mini is out or slow) and removed from it when the shim removes them (`docker rm` /
`compose down` on the laptop).

Compose routing reads the rendered model (`docker compose config`, client-side). `docker compose -f -`
works: stdin is buffered once and replayed to both the render and the real command.

Pinned at install (2026-10-12): the containers that already lived on the laptop (`david_db`,
`owner-view-pg`, `summit-owner-preview-pg`, ...) and compose project `david`. Moving one is a data
migration — **ask the user first**, copy the volume, then `rdocker unpin <name>`.

## Ports (mini containers — emulates local Docker)

- **Fixed host port** (`-p 127.0.0.1:55433:5432`, `-p 8080:80`): must be free on the laptop (both
  `127.0.0.1` and `[::1]`), else the shim exits **125** with docker's own `port is already allocated`
  message (`... (on the laptop - rdocker)`) and creates nothing.
- **Ephemeral host port** (`-p 127.0.0.1::5432`, `-p 5432`): the shim picks a free laptop port from
  **20000-29999** (`ephemeral_port_range`) and writes it into the command explicitly. Ports are reserved
  under a lock until the shim finishes (re-extended every minute while docker runs, so a long image
  pull cannot let it lapse; a crashed shim's reservation expires after 15 min), so **parallel runs
  never collide**. If the mini reports the
  picked port as allocated, the just-created container is removed and the run is retried once with
  another port. `docker port` afterwards returns the real port — the playbook above stays correct.
- Compose: published ports from the rendered model get the same laptop preflight; entries without a host
  port are left to the mini and checked after start. `-P` (publish all) ports are chosen by the mini's
  Docker and mirrored after start.
- **Mirror required:** if a mirror cannot be established after start (laptop port taken meanwhile, tunnel
  failure), the container **this command created** is removed (`rm -f`) and the command exits 1; a
  container that already existed (`docker start`) is left running. Foreground `run` / `compose up` are
  watched the same way.
- **UDP** (or any non-TCP) publish → exit **125** `UDP publishes are not mirrored to the laptop`.
- Only host IPs `127.0.0.1`, `0.0.0.0`, `::` or none are mirrored; `[::1]:<p>:<cp>` (or a specific
  other IP) runs on the mini with **no** laptop mirror.

## Automatic lifecycle (janitor, mini every 10 min, logged; laptop: see below)

| Thing | Rule |
|---|---|
| protection | `rdocker.keep` with **any value except `0`/`false`/`no`** (empty counts as keep) protects containers, volumes and images. The label is re-checked by a fresh inspect **immediately before every destructive call**. No `container prune` is ever issued; volume prunes carry `--filter label!=rdocker.keep` |
| running container with `rdocker.ttl` | removed (`rm -f`, plus `-v` unless a volume is keep-labelled) once running longer than the TTL; the idle rule below does not apply to it |
| running container, idle (no keep / ttl label) | stopped after **3 h** idle (`idle_stop_hours`; was 12 h before 2026-10-14). Idle = no eth traffic (`docker stats` NetIO unchanged) **and** no established TCP connection. Each sample adds at most 2 janitor intervals (sleep / outage never counts fully); unreadable samples hold the clock. Uses the mini's clock |
| stopped / exited container | removed after **24 h** with `rm -v` — or plain `rm` (volumes kept) if any of its volumes is keep-labelled |
| named volume not used by any container | removed after **30 days** unused |
| anonymous volumes not used by any container | pruned each run (keep-labelled exempt) |
| image | removed after **3 days** unused by any container (running or stopped) — tracked in a last-use ledger, first seen = now. Removed tag by tag (`image rm <repo:tag>`; an image tagged in several repositories cannot be removed by id), then by id if an untagged remainder is left; never `-f`. Docker's refusals (in use, dependent child images, multi-repo) are skips, not errors. Dangling images pruned |
| build cache | pruned when older than 7 d, and capped at **1 GB** |
| keep-labelled container on the mini with restart policy `no` | `update --restart unless-stopped`, so kept DBs come back after a mini / Colima reboot (`--rm` ones skipped) |
| `rrun` mirror on the mini (`~/rr/w/<repo>-<wt>`) | removed after **2 d** unused (all unused ones when mini free < `host_min_free_gb`); a mirror whose repo slot is busy is skipped; bare repos in `~/rr/git` are kept, only the removed mirror's ref goes |
| container logs | capped per container: 10 MB × 3 files (json-file) |
| mini Colima/Lima log files | truncated past 50 MB; VM journald capped at 200 MB |
| `rrun` shared package store (`~/rr/deps/<key>/node_modules`) | an entry is published after a real `npm ci` (written whole, then renamed in; never changed after) and **cloned** (APFS `cp -c`, shared blocks) into any mirror of the same repo whose lockfile/package.json/.npmrc/node/npm args match - no `npm ci`; removed after **2 d** unused (10 min under disk pressure) |
| Ready copies (`~/rr/deps/.ready-<key>/node_modules`) | whole clones of store entries made ahead of time, so a run takes its `node_modules` with one rename instead of a copy (`... shared store (no npm ci), a ready copy`; runs.log says `setup=spare`). Every lifecycle script runs as after a clone; none there, or a wrong stamp = the normal clone. The `node_modules` it replaces is renamed to `.junk-<hex>` (always garbage, also a copy still being made), or deleted on the spot when no helper would come for it (disk low, a stop reason below) or 8 junk trees are there already. After a set-up that used the store, the runner starts **one helper per worker** (`rrun-runner ready-copies`, flock `~/rr/state/ready.lock`; own session, no slot, nice 19, + idle I/O on Linux; not macOS's background policy, under which deleting one tree took over a minute): it keeps **1** copy of each entry used in the last hour, **6** at most (a run from the dentall root sets up five dirs), then deletes the junk and exits; one helper makes at most 6 copies. A copy shares the entry's blocks where the filesystem can (APFS, XFS); it costs one inode per file, up to ~50,000 for a big server dir, so ~300,000 at the cap. It stops when the owner turns sharing off or stops the jobs, on macOS memory pressure and on a drained worker. Below 25 % / 10 GB free (Linux 20 % / 25 GB: rd-tune's own defaults; a tune.conf override does not reach the runner) it makes none and removes those there. rd-tune and the janitor remove ready copies and junk after 1 h, and under disk pressure before any mirror or entry (the janitor: before any entry) |
| npm cache on the mini (`~/.npm/_cacache`) | cleared above **1 GB**, only while no `rrun` run holds a slot |
| VM disk ≥ 50 % (~15 GB of 30) or mini free < 8 GB | remove unused images **oldest-unused first** (never in-use ones) until below, prune all build cache, log a WARNING |
| VM disk ≥ 60 % (~18 GB) | also remove every stopped non-keep container (keep-checked) + prune anonymous volumes |
| failed action | logged; clocks are kept (not reset); `last_error` is written to `janitor.json` and raised as an attention item. The next clean full pass clears both |
| idle stop record | every idle stop is recorded (`stopped_by_janitor` in `janitor.json` / `laptop_janitor.json`). A later `exec`/`cp`/`attach`/`top`/`port`/`logs -f` at that container starts it first — only if it is still stopped **and has not run since** (`State.StartedAt` not after the stop) — waits up to 15 s for Running (mirrors its ports on the mini), prints `rdocker: restarted <name> (the janitor stopped it after <N> h idle)` (or `rdocker: tried to restart <name> but it did not come up`), then runs the command once. Names match exactly; an id must be >= 12 hex chars. A user `docker stop`/`rm` of the name clears the record, and a janitor pass that sees the container running drops it; a container the user stopped (or started and then stopped any way) is never auto-started. A `--rm` container is deleted by its idle stop and cannot be restarted. `rdocker status` lists the last 24 h of janitor stops |
| freed VM blocks | `fstrim` hands them back to macOS each run |

Run it now: `rdocker clean [--dry-run] [--only PREFIX] [--force-critical]` (`--only` limits the
container/volume rules to a name prefix and skips global prunes and image GC; `--force-critical` applies
the disk-critical stopped-container removal now — keep-labelled still exempt). Exit codes: 0 = the pass
ran; 1 = it did not run: mini lock still held after 90 s, mini unreachable over ssh, or the mini's
docker engine not answering (also with `--dry-run`). The background janitor just skips such a pass.
Hard ceilings: VM disk 30 GB, VM RAM 11 GB (the VM keeps whatever RAM it has touched, so this cap IS its footprint), VM CPU 6 — the mini itself can never be filled or starved.
Laptop logs (`daemon.log`, `route.log`) rotate at 2 MB (one `.1` generation, under a lock).

### Laptop janitor (Docker Desktop)

Desktop has no janitor of its own, so throwaways the shim placed there used to pile up. Now:
- **Stamp:** every throwaway-shaped `run`/`create` (`--rm`, or no named volume and no `rdocker.keep`) the
  shim sends to the laptop gets `--label rdocker.placed=laptop-throwaway`, whatever the reason (fallback,
  slow mini, `RDOCKER_MODE=local`, bind mount, `--network host`). Non-throwaway containers and **compose
  services are never stamped** (so the laptop janitor never touches compose projects).
- **Scope:** only stamped containers (`ps -a --filter label=rdocker.placed=laptop-throwaway`). Immediately
  before each stop/rm it re-checks: a manual pin (`rdocker pin`, or the container's compose project
  pinned) or `rdocker.keep` on the container or any of its volumes → skipped.
- **Rules (the mini's):** idle `idle_stop_hours` (3 h: no NetIO change and no established connection,
  checked on the laptop engine) → stop; stopped 24 h → `rm -v` (anonymous volumes only); `rdocker.ttl`
  honoured. Containers only: no volume/image/prune work.
- Daemon job `laptop-janitor-run`, every `janitor_interval_min`, only while Desktop is running (never
  starts it), whatever the mini's health. State `laptop_janitor.json`; `daemon.log` lines start with
  `laptop janitor:`; a failure raises the attention item `laptop-janitor-error`.
- Opt out: `--label rdocker.keep=1` + a named volume, or `rdocker pin <name>`.

## Health

Health = raw HTTP `GET /_ping` (then `GET /version` for the server version) straight to the forwarded
mini docker socket over the SSH tunnel - no docker CLI subprocess, whose start-up used to add ~250 ms
(4 s timeout; the `/_ping` round-trip is the RTT),
never a raw probe of the mini's `:22`. A reading is reused for 30 s. If the probe fails, `ssh true` over
the existing master decides: tunnel alive → engine problem (tunnel and mirrors left alone); no answer →
the master may just be busy (a big image transfer), so it is **kept**: only the forwarder rebuilds a master
that `ssh -O check` still reports alive, and only after the liveness check failed on **3 consecutive**
forwarder checks spanning **≥ 45 s** (then the probe is retried once). A master that is gone (`-O check`
fails, socket dead) is rebuilt at once; a `-O check` that times out on a live control socket counts as
busy, not gone. Master creation is serialized across every process by an exclusive lock
(`~/.local/state/rdocker/master.lock`) and re-checked after the lock is taken, so concurrent shims and the
forwarder start exactly one master. Auto mode treats round-trips over **300 ms** (`max_rtt_ms`) on 2
consecutive readings as slow, which only sends new throwaway containers to the laptop.

**Engine recovery (the forwarder, never a laptop guess alone).** VM down → started (only if the Colima
profile exists). VM up but the engine silent → `colima restart` **only when all hold**: engine-probe
failures continuous for **10 min** (any success resets the clock; tunnel-class failures never count);
then, on the mini under the mini lock, `docker info` fails there too (30 s timeout — a slow tunnel or
laptop is not a dead engine) **and** `docker ps -q` lists no running container (or itself fails/hangs).
Never while the engine still answers `ps` with running containers. At most one restart per 30 min.
When it declines, it raises an attention item instead.

**Attention items (walk-away).** Conditions a human must act on are kept in
`~/.local/state/rdocker/attention.json` while they hold and cleared when they resolve: engine
unresponsive but not restarted (and why), no Colima profile, start failed, restart rate-limited / lock
lost / failed, `restart_pending` older than 24 h, janitor error, docker-CLI flag drift, a fleet reporter behind
the dotfiles version (`reporter-outdated`, below). `rdocker status`
shows each as a `WARN` row; every `docker` call prints **one stderr line per item at most once per
hour**: `rdocker: needs attention: <msg> (run rdocker status)` — never on stdout, exit code unchanged.

**Flag-table drift.** rdocker parses `run`/`create`/`compose [run|up|create]` with explicit flag tables
(`rd_args.SPECS`) and refuses flags it doesn't know. Once a day the forwarder (and every
`rdocker doctor`) diffs the laptop docker CLI's `--help` against them; new flags raise
`docker CLI has N flag(s) rdocker doesn't know: … - add them to rd_args.SPECS`.

**Fleet reporter updates.** Every machine's dashboard reporter (`~/.local/share/rdocker/reporter/rd-reporter.mjs`)
follows `reporter/rd-reporter.mjs`'s `VERSION` in these dotfiles; nothing is hand-copied. Once an hour the forwarder
spawns `rdocker reporter-update` (`rd_reporter.py`; due by `reporter-update.json`'s `ts`, so a reload does not re-run
it), which only carries the file - from the dotfiles, never a URL: this Mac runs
`node <dotfiles>/reporter/rd-reporter.mjs --install-self`, and each enabled pool worker gets it over `ssh <alias>` on
stdin (staged in the worker user's private `~/.local/state/rdocker/reporter-stage`, then `--install-self --others`
there, each run in its own temp folder). One install per machine user at a time: the carrier holds an OS lock on
`~/.local/state/rdocker/reporter-install.lock` for the whole run (`fcntl` here, perl `flock` on the worker; held = `busy`).
The installer is the new file itself: the installed `VERSION` must be older (never a downgrade), at most one
attempt an hour per machine user (`~/.local/state/rdocker/reporter-install.json`, shared by every agent Mac),
`node --check` + `--version` before the swap, atomic swap (temp, fsync, rename) keeping one `rd-reporter.mjs.bak`,
restart (Linux: `systemctl --user restart rd-reporter`; macOS: SIGTERM to its own reporter, which launchd's KeepAlive
starts again - also rd's LaunchDaemon on a lent Mac), then a NEW reporter process must appear within 20 s and stay up
8 s, or the `.bak` goes back and is restarted. The state says `started` from just before the swap until that verdict:
a run cut off there (or failing after the swap) is finished by the next one, which treats the `.bak` as the known-good
file and redoes the restart + check first. An unreachable worker keeps the other-user reporters it last showed. A reporter another user runs on a worker (a lent Mac owner's, e.g. nickmbp; a
control-only helper) cannot be written by the pool user: `--others` reports it with the version its 1.8.1+ marker
(`/Users/Shared/rdocker/reporter-<uid>-<stats|ctl>.version`) gives, and a lagging one raises the `reporter-outdated`
attention item naming `reporter/share-control-remote.sh <workspace> owner|helper <name>`, the only way to update it.
`rdocker status` shows a `fleet reporters` row (machines grouped by installed version); `rdocker reporter-update
[--force]` runs it now (`--force` skips the hourly limit, still never downgrades). Ship a reporter change = bump
`VERSION` (+ its changelog comment); the fleet follows within the hour.

## Exposure (honest)

- Container ports bind the **mini's loopback only**; the way in is SSH over Tailscale with the dedicated
  key `~/.ssh/rdocker_ed25519`. Nothing is reachable from the internet.
- On the **home LAN**, the mini's macOS sshd (`:22`, Remote Login) and Lima's DNS helper (`*:53`, DNS
  answers only) are visible.
- Optional manual hardening (needs the user's `sudo` on the mini — ask): disable sshd password auth
  (`PasswordAuthentication no`, `KbdInteractiveAuthentication no` in `/etc/ssh/sshd_config.d/`).

## Commands (`rdocker`, on PATH)

| Command | Does |
|---|---|
| `rdocker status` | health + RTT, where commands go, mirrored ports, conflicts, attention items (exit 1 if any `--` row; `WARN` rows never fail it) |
| `rdocker doctor` | status **+ repair** (Tailscale, mini engine start via the kick path — never a VM-up restart, forwarder, mirrors) + flag-drift check |
| `rdocker clean [--dry-run\|--only P\|--force-critical]` | run the janitor now; exit 1 if it could not run: mini lock held after 90 s, mini unreachable, or mini engine not answering (`--dry-run` too) |
| `rdocker use auto\|mini\|local\|off` | routing mode; also points the global docker context at the target (`off` = raw Docker Desktop behaviour, context → laptop) |
| `rdocker where <container>` | which engine holds it (says which engine could not be asked) |
| `rdocker pin\|unpin <name> [--compose]` | keep a container / compose project on the laptop |
| `rdocker logs [--route]` | forwarder + janitor log / per-command routing log (incl. refusals) |
| `rdocker sync` | reconcile port mirrors now |
| `rdocker run [-e K[=V]]... [--] <cmd>` / `rrun ...` | run a heavy job (test runner + its DB) on the mini — see "Heavy test jobs on the mini" |
| `rdocker add-server <name> <tailscale-ip> [--role home,worker] [--admin-user U] [--dry-run]` | provision a Linux box over ssh (`server/provision-linux.sh`) and add it to `fleet.json`; see `/dockersetup server` |
| `rdocker remove-server <name> --admin-user U [--purge-packages] [--fleet-only] [--dry-run]` | the reverse of add-server: run `server/unprovision-linux.sh` on the box over ssh, drop it from `fleet.json`, print the `wrangler secret delete`; see `/dockersetup server` |
| `rdocker bench-worker <name>` | benchmark one worker (Linux or Mac) over ssh; stores `~/rr/speed` there (the probe prefers it over fleet.json) |
| `rdocker warm [--once] [--repo PATH]` | pre-warm the pool workers for repos used here lately (the `com.rdocker.warm` agent runs it in a loop) — see "Pre-warmed workers" |
| `rdocker reporter-update [--force]` | bring this Mac's and every worker's dashboard reporter to the dotfiles `VERSION` now (hourly by itself) — see "Fleet reporter updates" |
| `rdocker sync-fleet [--pull]` | validate `fleet.json`, rewrite `~/.ssh/config.d/rdocker` from it (that file is rdocker-owned; old copies in `~/.ssh/rdocker-backups/`) |

`rdocker status` rows: tailscale on laptop · mini reachable (ssh control connection) · mini docker engine
(version, round-trip) · mode → where commands go · docker shim first on PATH · background forwarder ·
daemon process (pid, age, running the code on disk / reload pending / reload NOT picked up) · health
reading age · janitor last run · janitor last error (`--` only if from about the latest pass) · mini
disk · mini engine config (Colima restart pending) · janitor-stopped in the last 24 h (mini + laptop,
auto-restarted on use) · fallback pins · mirrored ports (IPv6 mirror
pending) · port conflicts (busy on laptop) · laptop Docker Desktop · global docker context · (doctor)
docker CLI flags vs `rd_args.SPECS` · fleet reporters (installed version per machine, last check) · one `WARN` row per attention item (with its age). Exit code: 1 only
for `--` rows (real faults); `WARN` rows are for a human and keep it 0.
`rdocker --help` exits 0; an unknown command prints usage and exits 2.

Per call: `RDOCKER_MODE=local|mini`, `RDOCKER_BYPASS=1` (raw docker), `RDOCKER_VERBOSE=1` (say why local).
Logs: `~/.local/state/rdocker/{daemon,route,warm}.log`; state: `health.json`, `forwards.json`, `reserved.json`,
`janitor.json`, `daemon.json` (running daemon pid/start/code mtime), `reporter-update.json` (last fleet reporter
check), `attention.json` (+
`attention-shown.json`, the shim notice's hourly rate state). Config: `~/.config/rdocker/config.json` (stores only keys that differ from the defaults;
every threshold above is a key there).

## Self-resolution (when invoked)

1. Starting containers → follow the database playbook above; nothing else needed.
2. Trouble → `rdocker status`; any `--` line → `rdocker doctor`, then re-check:
   - **mini unreachable** → laptop Tailscale off (doctor starts it) or the mini is down/offline.
     Throwaway work continues on the laptop; kept data and existing mini containers refuse until it is
     back. Tell the user the mini is offline.
   - **mini engine not responding** → VM down: the forwarder starts it (only if the Colima profile
     exists — else run `rdocker setup-mini`), via `launchctl kickstart` of `sh.brew.colima` when that
     agent is loaded, else `colima start` (works with no one logged in). VM up but docker silent:
     `colima restart` only after 10 min of continuous failures **and** a mini-side check that the
     engine is really dead with nothing running (see "Engine recovery"), at most once per 30 min,
     under the mini lock (`~/.rdocker/janitor.lock` on the mini, heartbeat, stale after 10 min).
     Otherwise a `WARN` row says why it was not restarted — tell the user.
   - **`WARN` rows / "rdocker: needs attention: …" on stderr** → read the message; it names the fix
     (e.g. `rdocker setup-mini`, add flags to `rd_args.SPECS`, stop containers so a pending config
     restart can run). Report it to the user; it clears itself once the condition resolves.
   - **"internal error routing <cmd>"** (exit 1) → an rdocker bug hit before docker ran; read-only
     commands still run, container commands refuse rather than guess an engine. Run `rdocker doctor`,
     see `rdocker logs --route` (traceback), and report it.
   - **"unrecognized flag ... will not pick an engine"** (exit 1) → a newer docker flag rdocker can't
     parse, so it can't see whether the command mounts laptop paths. Use the spelling rdocker knows if
     there is one; otherwise force an engine: `RDOCKER_MODE=local docker ...` (laptop) or
     `docker --context mini ...` (explicit context = unrouted, no port mirroring). Tell the user so the
     flag gets added to `rd_args.SPECS`.
   - **"modules failed to import"** (any import-time exception) → a broken rdocker install: read-only commands (`ps`, `images`,
     `pull`, ...) still run unrouted, anything that targets/creates a container exits 1. Run
     `rdocker doctor` and report it.
   - **exit 125 "port is already allocated"** / **port conflict** → a laptop process holds that port;
     free it or use an ephemeral port (`-p 127.0.0.1::<cport>`).
   - **"cannot tell where ... lives"** → the shim already waited up to `blip_wait_s` (30 s) for the mini;
     check `rdocker doctor`; don't force the laptop for a container that may live on the mini.
   - **shim not first on PATH** → `~/.local/bin` must precede `/usr/local/bin` (it does via `~/.zshrc`).
3. Never move pinned data, delete `rdocker.keep` things, or resize the mini VM without the user.

## Verify

- Unit (~370 tests, fake docker `tests/fake_docker.py`, no mini needed, hermetic temp `RDOCKER_HOME` +
  fail-closed stubs via `tests/rdmods.py`; files `test_args`, `test_daemon`, `test_engine`, `test_entry`,
  `test_janitor`, `test_laptop_janitor`, `test_ports`, `test_shim_safety`, `test_state`, `test_tunnel`,
  `test_zz_hermetic`; rrun: `test_run` (laptop side end to end through a fake ssh), `test_pool` /
  `test_sched` (placement by finish, cold workers on net time, setup-overrun feedback, slow-worker margin,
  wild misses, shards, hedges, membership), `test_runner`
  (`rr_runner.pl`: READY/GO handshake, heartbeat kill, INT, env-file deletion, keep-on-failure,
  symlink refusals, tmutil exclusion), `test_hook` (hook rewrite matrix incl. adversarial inputs)):
  `cd ~/.claude-dotfiles/scripts/rdocker && /usr/bin/python3 -m unittest discover -s tests`
- Live end-to-end (self-cleaning, removes only the `rde2e-<pid>-*` containers it created, non-disruptive by default):
  `bash ~/.claude-dotfiles/scripts/rdocker/tests/e2e.sh` (incl. a check that `-p <port>:80` with no IP
  still binds only the mini's loopback, i.e. the Lima override wins, and rrun cases on a throwaway repo:
  exit-code passthrough, `RRUN=0` local, env file copied then deleted, label cleanup on success; skipped
  when `~/.local/bin/rrun` is absent). `E2E_DISRUPTIVE=1` adds the tunnel-kill
  self-heal case (kills the shared SSH master — other windows' docker calls blip).

## Setup record (done 2026-10-12 — for a rebuild)

**Earlier host (2026-10-22, historical; the current host is in `fleet.json`): Nick's Mac mini** (`nicholass-mac-mini`, Tailscale 100.112.247.23, user
`nicholaspardon`, macOS 15.6, 16 GB). Set up over ssh with the `setup-mini` script (Homebrew colima +
docker as Nick's user only, VM 6 CPU / 5 GB / 30 GB (raised to 11 GB on 2026-10-26 by editing `memory:` in colima.yaml + `brew services` stop/start; restore running containers after), `brew services` at login, the same docker block +
Lima override; one PATH line in `~/.zshenv`; Nick's `~/.claude` and `~/dotfiles` untouched). The
laptop's `Host macmini-docker` block now says `HostName 100.112.247.23`, `HostKeyAlias
nickmini-docker`, `User nicholaspardon` (config `remote_socket`
`/Users/nicholaspardon/.colima/default/docker.sock`). The 11 long-lived DBs were copied volume by
volume and verified (database list + table counts); the originals stay **stopped, restart=no** on the
old mini (`ssh oldmini-docker`) as a backup. FileVault is on there too: after a reboot someone logs in
once. The VM clock polls NTP every 16-64 s (the janitor writes `/etc/systemd/timesyncd.conf.d/rdocker.conf`): DB tests compare the DB's now() with the host clock, and the VM drifted after the host slept. The host's own clock must be right too (`sntp time.apple.com`). Keep ssh backups OUT of `~/.ssh/config.d/` (everything in it is Included; a stale backup block
there supplied a wrong `HostKeyAlias` during the switch) - they live in `~/.ssh/rdocker-backups/`.

Previous mini (Omid's, until 2026-10-22): the Tailscale app (`brew install --cask tailscale-app`, since 2026-10-16, opens at login; the
Homebrew formula was removed and `/opt/homebrew/bin/tailscale` is a wrapper for the app's CLI), machine name `macminim4`, IP 100.73.250.43, key expiry off;
the laptop's `~/.ssh/config.d/rdocker` maps alias `macmini-docker` -> `HostName macminim4` with
`HostKeyAlias macmini-docker`,
Remote Login on, laptop keys in `~/.ssh/authorized_keys`. Laptop: `~/.ssh/config` → `Include
~/.ssh/config.d/*` (`rdocker` block); `rdocker setup-mini 6 8 30`; `rdocker install` (context `mini` =
`unix://~/.local/state/rdocker/mini-docker.sock`, shims, launch agent, pins). Mini Colima config:
`~/.colima/default/colima.yaml` `docker:` ip 127.0.0.1, log caps, BuildKit GC 1 GB;
`~/.colima/_lima/_config/override.yaml` port-forwards → 127.0.0.1, guest port 53 ignored.
`rdocker setup-mini` rewrites both idempotently and never restarts Colima itself: it sets
`restart_pending` in `janitor.json`, and the janitor restarts Colima only when `docker ps` on the mini
is empty, re-checked under the mini lock right before the restart.

**Known limits:** the Tailscale app starts at login, so after a mini reboot the network comes up only
once someone logs in (FileVault needs that login anyway).
`host.docker.internal` inside a mini container is the mini, not the laptop.

Source: `scripts/rdocker/` (stdlib, /usr/bin/python3 3.9). `rdocker.py` is a thin entry (launchd,
`~/.local/bin/rdocker` and `docker-shim` — which resolves its own real dir through the symlink — all
run it); code in `rd_common` (paths, config/state, locks, logs) → `rd_args` (per-subcommand flag
tables) → `rd_tunnel` (health, SSH master, port mirrors) → `rd_route` (shim routing) → `rd_janitor`
(janitor, mini lock, engine kick/restart) → `rd_daemon` (forwarder loop) → `rd_setup` (install,
setup-mini, CLI). Docker CLI flag research: `docs/docker-cli-semantics.md`. Brief:
`random/tools/online docker/tmp/briefs/2026-10-12-remote-docker-on-mac-mini.md`.

**Linux server (`server_os=linux`)**: set config `server_os` to `linux` (default `mac` = Colima/launchd,
unchanged) when the Docker host is Linux (e.g. Ubuntu 24.04, systemd dockerd, user in the
`docker` group). dockerd is the host's own systemd unit, so there is no VM: the disk % is
`df -P /var/lib/docker`, the engine kick is `sudo -n systemctl start docker` (restart is the same with
`restart`; status via `systemctl is-active docker`), housekeeping is `sudo -n journalctl --vacuum-size=50M`
+ `sudo -n fstrim -a` at most once a day across all clients' janitors (stamp + flock in the host's
`/var/tmp/rdocker-fstrim.*`, idle disk priority, detached; every-pass trims of the loop-mounted `~/rr` and
Docker images kept hp's SATA SSD busy almost all the time), and the Colima log trim / timesyncd drop-in are skipped. `remote_socket` defaults
to `/var/run/docker.sock` (`setup-mini` itself is mac-only; configure the Linux host by hand).
`server_docker_bin` (default `/usr/bin/docker` on linux) names the server's docker CLI. rr_runner.pl
falls back to `/usr/bin/docker`, reads memory/load from `/proc`, and clones the deps store with
`cp -a --reflink=auto`. On the Linux workers `~/rr` is a reflink-capable XFS image
(`server/rd-rrfs.sh`, mounted at boot by `rd-rrfs.service`), so a deps-store clone shares blocks and takes
~1 s instead of 10-35 s; `rd-rrfs rollback` / `drop-old` manage it. The image is sparse and mounted without
discard, so blocks freed inside it stay taken from the root disk until a trim; rd-doctor drains the worker below 5 %
free on EITHER `~/rr` or the disk holding the image. While that disk is below rd-tune's prune minimum (20 % /
25 GB), rd-tune (root) fstrims `~/rr` at most every 10 min (60 s cap, idle I/O; only a live loop mount at `~/rr`
whose image is on a disk, never the RAM volume's tmpfs). Limit: a trim only returns space the image already
freed. When data on that disk itself keeps it under the drain line, the worker stays drained and rd-doctor's
log says so (`disk critical`); an operator then shrinks the image or frees the disk. A big-RAM worker on a slow disk can keep
that image on a tmpfs instead (`rd-rrfs create --ram`, then `presync` + `cutover`; provision picks it for a fresh
box with >= 96 GB RAM and a rotational or slow root disk, `--rr-ram auto|N|off`): after a reboot `~/rr` starts
empty (jobs run cold once) except `~/rr/log` and `~/rr/spool`, bind-mounted from `/var/lib/rdocker-rr-keep`, and
`speed` / `pool_version` / the owner's `share` switch (and its removal), saved there on shutdown and by rd-doctor
every tick (`rd-rrfs save`). The volume and the tmpfs are resized to fit when the RAM shrank. On a disk too slow
to copy from (dell1), `rd-rrfs create --ram --gb N` (30 GB of RAM or more) then `rd-rrfs cutover --cold` starts with
empty caches and keeps the disk image for `rollback`; Docker's data stays on the disk, so such a worker takes no `db`
jobs. `rd-rrfs grow --gb N` makes a RAM volume in use larger, jobs running (at most half of the RAM); `rd-zram on <GB>`
(`server/rd-zram.sh`) adds compressed swap in RAM, where the volume's idle pages shrink to about 40%. Never prompts: only `sudo -n`. sudoers (`visudo -f /etc/sudoers.d/rdocker`):

    <user> ALL=(root) NOPASSWD: /usr/bin/systemctl start docker, /usr/bin/systemctl restart docker, /usr/bin/journalctl --vacuum-size=*, /usr/sbin/fstrim -a
