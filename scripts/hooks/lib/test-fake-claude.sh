# shellcheck shell=bash
# Sourced by the auto-compact delivery tests. Runs commands as children of a throwaway process that
# is named `claude` and leads the foreground of its own pty, so the Stop hook's and the helper's
# identity checks run for real (no stubbed ps) and never resolve a live session.
#
#   fake_claude_start <dir>     sets FAKE_CLAUDE_PID and FAKE_CLAUDE_TTY
#   in_fake_claude <command...> runs it as a child of the fake claude; stdin and env are passed on
#   fake_claude_stop            kills only that pid
#   delivery_running <sentinel> rc 0 while a delivery helper holds that session's lock
#   delivery_pid <log>          the pid of the helper dispatched last

fake_claude_start() {
  FAKE_CLAUDE_DIR="$1/fake-claude.$RANDOM"
  mkdir -p "$FAKE_CLAUDE_DIR"
  mkfifo "$FAKE_CLAUDE_DIR/jobs" "$FAKE_CLAUDE_DIR/done"
  cat > "$FAKE_CLAUDE_DIR/session.sh" <<'SESSION'
echo "$$ $(tty)" > "$1/done"
while read -r job < "$1/jobs"; do bash "$job" > /dev/null 2>&1; echo "$?" > "$1/done"; done
SESSION
  python3 -c '
import os, pty, sys
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/bash", ["claude", sys.argv[1] + "/session.sh", sys.argv[1]])
try:
    while os.read(fd, 1024): pass
except OSError:
    pass
os.waitpid(pid, 0)' "$FAKE_CLAUDE_DIR" </dev/null >/dev/null 2>&1 &
  # shellcheck disable=SC2034  # read by the suites that source this
  read -r FAKE_CLAUDE_PID FAKE_CLAUDE_TTY < "$FAKE_CLAUDE_DIR/done"
}

in_fake_claude() {
  local rc
  cat > "$FAKE_CLAUDE_DIR/stdin"
  { export -p; printf 'cd %q\n' "$PWD"; printf '%q ' "$@"; printf '< %q\n' "$FAKE_CLAUDE_DIR/stdin"; } > "$FAKE_CLAUDE_DIR/job.sh"
  echo "$FAKE_CLAUDE_DIR/job.sh" > "$FAKE_CLAUDE_DIR/jobs"
  read -r rc < "$FAKE_CLAUDE_DIR/done"
  return "$rc"
}

fake_claude_stop() {
  [ -n "${FAKE_CLAUDE_PID:-}" ] && kill -9 "$FAKE_CLAUDE_PID" 2>/dev/null
  FAKE_CLAUDE_PID=""
  return 0
}

delivery_running() {
  [ -f "$1.lock" ] || return 1
  ! perl -MFcntl=:flock -e 'open my $f, ">>", shift or exit 0; exit(flock($f, LOCK_EX | LOCK_NB) ? 0 : 1)' "$1.lock"
}
delivery_pid() { sed -n 's/.*deliver-dispatched .*helper_pid=//p' "$1" | tail -1; }
