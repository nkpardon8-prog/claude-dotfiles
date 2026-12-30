---
description: Set up THIS machine (macOS or Linux Mint / Ubuntu) as a client of the Mac mini Docker host - plain `docker` / `docker compose` and heavy test runs (`rrun`) then go to the mini, the local engine stays off. Run it once per new device; safe to re-run (idempotent). Windows is not supported yet.
---

# /dockersetup — join this machine to the Mac mini Docker host

**Arguments:** `$ARGUMENTS` (optional: `check` = report only, change nothing; `server <name> <tailscale-ip> [home,worker]` = the SERVER section at the end).

The mini (`macmini-docker` -> Nick's Mac mini, Tailscale `nicholass-mac-mini` 100.112.247.23) runs every container; this machine only runs
a `docker` shim, a background forwarder and the `rrun` client. Full reference: `/docker` (read its
"Linux client" and "Setup record" sections if anything below is unclear). Work through the steps in
order, report each result in one line, and stop at the first step that needs the user.

## 1. Detect the platform
`uname -s` -> `Darwin` (macOS) or `Linux`. On Linux also read `/etc/os-release` (Mint 21/22,
Ubuntu 22.04/24.04 are supported). Anything else (Windows, WSL, other distros): stop and say it is not
supported yet.

## 2. Prerequisites (check; install only with the user's OK - these need their password)
| Need | Check | macOS | Linux |
|---|---|---|---|
| Tailscale up, same tailnet | `tailscale status` lists `nicholass-mac-mini` | Tailscale app, signed in | `sudo tailscale up` |
| docker CLI (engine may stay off) | `command -v docker` (not `~/.local/bin/docker`) | Docker Desktop's CLI or `brew install docker` | `sudo apt install docker.io` |
| git, ssh, python3 | `git --version; ssh -V; /usr/bin/python3 --version` (>= 3.9) | built in | `sudo apt install git openssh-client python3` |
| the dotfiles | `~/.claude-dotfiles/scripts/rdocker/rdocker.py` exists | see the dotfiles README | same |

Never start a local Docker engine (Docker Desktop, `systemctl start docker`): the policy is "the mini is
the default"; a hook blocks it.

## 3. Install
```bash
/usr/bin/python3 ~/.claude-dotfiles/scripts/rdocker/rdocker.py install
```
It creates `~/.ssh/rdocker_ed25519` + the `~/.ssh/config.d/rdocker` alias + the `Include` line in
`~/.ssh/config` when missing (never overwriting; it backs the config up first), then the docker
context, the shims in `~/.local/bin` and the forwarder (launchd on macOS, the systemd user unit
`rdocker-forwarder.service` on Linux).

**Exit 2 with "Authorize this public key ..."** = the mini does not know this machine yet. Show the
user the printed `rdocker authorize-client '<key>'` line: it must run on a machine that can ALREADY
reach the mini (e.g. the MacBook Air - its Docker steward window can run it if the user asks there).
Never paste the key into the mini by any other route. Then re-run the install command above.

## 4. PATH and hooks
- `~/.local/bin` must come first on PATH in the login shell (`~/.zshrc` / `~/.bashrc`), so `docker`,
  `rrun`, `npm` and `rdocker` are the shims. Add `export PATH="$HOME/.local/bin:$PATH"` if missing,
  with the user's OK.
- Claude Code hooks: `~/.claude/settings.json` must register `scripts/hooks/rrun-route.py` and
  `scripts/hooks/no-docker-desktop.py` as `PreToolUse` Bash hooks (as `settings.json.template` does).
  If they are missing, show the user the block from the template; merge only with their OK.
- Linux, optional: `sudo loginctl enable-linger $USER` once keeps the forwarder running while logged
  out (only if the user wants it).

## 5. Verify (all must pass)
```bash
rdocker status                                   # every row OK; "commands go to MINI"
docker run --rm alpine:3.20 uname -m             # runs on the mini (aarch64)
N=dsetup-$$; docker run -d --rm --name $N -e POSTGRES_PASSWORD=x -p 127.0.0.1::5432 postgres:16-alpine \
  && sleep 5 && docker port $N 5432 && docker rm -f $N   # a mini port mirrored to localhost
```
In a git repo with a commit: `rrun sh -c 'hostname'` prints the mini's hostname.

## 6. Report
One short block: platform, what was installed or changed (files written, backups made), anything the
user still has to do (authorize the key, PATH, hooks, linger), and the verify results. `check` mode:
steps 1-2 and 5 only, no changes.

## Server mode: `/dockersetup server <name> <tailscale-ip> [roles]`
Adds a Linux box (Ubuntu Server 24.04 recommended; Mint/Debian OK; Windows only via WSL2 with systemd) to
the fleet (`scripts/rdocker/fleet.json`, the one machine registry). Run from a client that is already set up.
1. Box prerequisites (the user does these on the box): OS installed, wired network, Tailscale up
   (`tailscale ip -4` = the ip you pass), an admin login with sudo and ssh reachable (password is fine once).
2. Preview: `rdocker add-server <name> <ip> --role worker --admin-user <login> --dry-run`.
3. Run it without `--dry-run` (roles: `worker` default; `home,worker` makes it the docker host and
   repoints `macmini-docker` + config.json, kept DBs must be migrated by hand afterwards). It asks the sudo
   password once, then: provisions (user `rd`, key-only sshd on the Tailscale ip + loopback, docker-ce with a
   capped 30G ext4 data image, journald 50M, chrony, janitor sudoers, mise node 25 + pnpm 9, `rd-tune` timer),
   authorizes every `client_keys` entry of fleet.json, verifies ssh by alias, runs `rd-tune bench` (speed into
   fleet.json), creates the machine's reporter secret on the box (0600, never in fleet.json), commits+pushes
   the dotfiles (`--no-push` to skip the push).
4. Print and show the user the final line: `ssh <alias> ... | wrangler secret put MACHINE_KEY_<NAME>` - the
   owner runs it once to register the machine with the dashboard.
5. Other clients: `rdocker sync-fleet --pull` (pulls dotfiles, rewrites ssh blocks).
Self-recovery (every worker/home, automatic): sleep masked, lid/idle ignored, `Restart=always` + no start
limit on ssh/tailscaled/docker/chrony, hardware watchdog (30 s, reboot 2 min), `kernel.panic=10`, 2011 Mac mini
AC-loss power-on (`setpci` unit; other hardware: set BIOS "After Power Loss = On" by hand - HP ProDesk: F10 >
Advanced > Power-On Options), `tailscale set --auto-update`, `rd-netcheck.timer` (every 2 min: restarts tailscaled after 3
failed checks; when the physical uplink that last carried the IPv4 default route has its cable up but no IPv4
address for 2 checks - a lost DHCP lease - it bounces that one interface, at most once per 10 min; no pings, never
a virtual device, skipped on WSL), unattended security updates with reboot 04:30, docker `live-restore` on the home box.
add-server ends with a PASS/FAIL/SKIP table from `rd-verify` (re-run anytime: `ssh <alias> rd-verify`) and
exit 1 on any FAIL; a Tailscale key that expires is a FAIL (disable expiry in the admin console; fleet.json
records `ts_key_expiry`). Kept containers on a home box should use `--restart unless-stopped`.
Lock-down (`rd-harden.sh`, automatic): sshd key-only for everyone (`AuthenticationMethods publickey`, 3 tries,
20 s grace, no root/X11/agent forwarding, `AllowUsers rd <admin>`) - applied ONLY once the admin login and `rd`
both hold a client key (provisioning authorizes them), `sshd -t` must pass or it rolls back; ufw default deny,
tcp ssh only on `tailscale0`, udp 41641; `DOCKER-USER` drops physical-interface traffic; docker has no tcp
listener, socket 0660, group `docker` = `rd` only; avahi/cups/rpcbind off; any non-loopback, non-Tailscale
listener is a FAIL in `rd-verify`; reporter secret 0600 owned by `rd`. NOTE: the admin login also gets the
client keys (key-only ssh would otherwise lock it out); password logins stop working.
HP ProDesk checklist: BIOS wired boot, Ubuntu Server 24.04, `sudo tailscale up`, then
`rdocker add-server hp <ip> --role home,worker --admin-user <login>`; later migrate kept containers, then
`rrun --where`. Failed verify leaves the machine `enabled:false` in fleet.json - fix and re-run (idempotent).

### A Windows PC as a worker (Windows stays; Ubuntu runs inside it through WSL2)
Needs 64-bit Windows 10 2004 or later, virtualization on in the BIOS, 60 GB free on C:, and the same trusted wifi
as this Mac. Files: `scripts/rdocker/server/windows/`.
1. `python3 ~/.claude-dotfiles/scripts/rdocker/server/windows/serve.py <name>` prints one line. On the PC, paste
   it into PowerShell opened with "Run as administrator". Expect one or two "RESTART this PC, then paste the same
   line again" stops; keep serve.py running until it says DONE. It stops at a half-installed Windows update,
   because Linux support then reads "Enabled" but stays off: use Start > Power > "Update and restart".
2. Open the Tailscale link it prints, and disable key expiry for the new machine.
3. `ssh-add -t 7200 ~/.ssh/rdocker_ed25519`, then `rdocker add-server <name> <ip> --admin-user pooladmin`.
4. Remove the one-time sudo rule: `ssh -i ~/.ssh/rdocker_ed25519 pooladmin@<ip> sudo rm /etc/sudoers.d/pool-setup`.
Windows keeps at least 5 GB of memory, so a 16 GB PC takes `light`, `normal` and `db` jobs, not `heavy`. The PC must
stay on; after a power cut assume someone has to sign in to Windows before Linux starts.

### A Mac that has none of our files: `share/mac-bundle.py`
`/usr/bin/python3 scripts/rdocker/share/mac-bundle.py --serve 60` (on an agent Mac) builds the setup bundle, prints
the lines to paste into Terminal on the new Mac, and hands the bundle out on this Mac's Tailscale address only, for
60 minutes (`--out FILE` writes it for AirDrop instead). The lines, in order:
- CHECK: read-only facts, no password, no names.
- A: Tailscale from its own site, signature checked; the owner then signs in by hand. Also opens Apple's
  command line tools installer when they are missing (jobs need git).
- B: fetch, sha256 check, `setup-mac-worker.sh` with sudo. It refuses before any change when the Mac is unsuitable
  (`mac-check.sh precheck`), ends with DONE and the facts, and leaves sharing OFF
  unless built with `--share medium`. `--reporter <fleet name>` adds the dashboard reporter (it waits until `rd` has a
  node; its key stays in `~rd/.config/rdocker/reporter.json`). Use the `--confine` line on a Mac
  that holds someone's personal files.
- UNDO: `sudo sh /usr/local/libexec/rdocker-uninstall` (`--dry-run` first).
- LATER, newer root files on a Mac that is already a worker: `mac-bundle.py --refresh --out FILE` prints the staging
  command and the one line for its owner (`share/refresh-mac-worker.sh`).

Then add the Mac to fleet.json, give `rd` node if there is none (mise in `~rd/.local/bin`), check a job, and have
the owner open it with `rdocker-share low` if the line did not. Details: `scripts/rdocker/share/README.md`.

### Giving a box back: `rdocker remove-server <name> --admin-user <login>`
The exact reverse of add-server (for a friend who lent us a Linux server). Preview with `--dry-run` (prints
the commands, changes nothing). It copies `server/` to the box, runs `server/unprovision-linux.sh` there as
the admin login (never as `rd`, the user it deletes; asks the sudo password once), then drops the machine from
fleet.json, rewrites the ssh blocks, commits + pushes (`--no-push` to skip) and prints
`wrangler secret delete MACHINE_KEY_<NAME>` for the owner. `--purge-packages` also purges what provision
installed; `--fleet-only` just drops the entry (box gone). The home machine is refused: move home first.
The friend can run the script alone: `sudo bash unprovision-linux.sh [--user rd] [--yes] [--dry-run]
[--purge-packages]`. What it does:
- Stops rdocker's timers/services and every `rd` process, removes the pool's containers (labels
  `rdocker.rrun` / `.keep` / `.ttl` / `.placed`, an rrun compose project), their networks, and their volumes
  (labelled, or made by one of our containers: mounted by it and created no earlier). Never anything else; a
  docker listing that fails means nothing in docker is removed.
- Takes away both loop images (`/var/lib/docker` ext4, `~rd/rr` XFS; in RAM mode also its tmpfs and
  `/var/lib/rdocker-rr-keep`, the on-disk `~/rr/log` and `~/rr/spool`; only rd-rrfs's own binds there are unmounted), their fstab line / mount unit, and puts
  `/var/lib/docker.pre-rdocker` back (images on our disk go with it). A docker disk that holds any container,
  volume or network that is not ours is KEPT (and docker is never restarted under someone's containers);
  re-run once it is moved. Such a run exits 3 ("incomplete"), and remove-server then leaves fleet.json alone.
- Removes every rd-* unit, tool, `*rdocker*` drop-in (sshd, sysctl, journald, logind, watchdog, chrony,
  apt), the sudoers file, `/etc/rdocker`, the `rd` user with its home (mise node/pnpm, reporter, linger) when
  the record says provision created it, and the client keys provision added to the admin login (from the
  `/etc/rdocker/added-keys` ledger; that login's own keys stay; rewritten as that user, never as root). sshd is
  only reloaded, never restarted, so the session running it is never cut.
- Shared settings come back from the record the FIRST provision writes (`/etc/rdocker/prior-state` + copies
  of the files it edits in place): ufw on/off, avahi/cups/rpcbind, masked sleep targets, default target,
  `ssh.socket` (from the next boot), docker group members, sysctl values, `daemon.json`, `20auto-upgrades`,
  `wsl.conf`, ufw rules/defaults it did not already have; with `--purge-packages`, the packages and the
  dependencies our purge orphaned that the box lacked before (base tools - curl, git, perl, sudo,
  openssh-server, ... - always stay). Without `--purge-packages` the small root-only record stays so a later
  purge still knows what is ours. A box provisioned before that record existed keeps those shared settings and
  its `rd` user, and the summary prints the undo command for each.
- Prints what was removed, what was kept and why. Tailscale is never touched: `sudo tailscale logout` is the
  optional last step it prints.

## A Windows worker that is also the browser-testing machine

`scripts/rdocker/server/windows/browser-first.ps1` keeps browser work first on such a machine (the fleet's `laptop`):
while an agent is connected to its debug Chrome (port 9222), the worker takes no new pool jobs (`~/rr/share` in its
Linux side says `off`); running jobs finish, and it takes jobs again 2 minutes after the last connection closes.
Install: copy it to `C:\devtools\` and run `powershell -ExecutionPolicy Bypass -File C:\devtools\browser-first.ps1 -Install`
(as an administrator). It registers the task `rd-browser-first`, which starts at boot.
