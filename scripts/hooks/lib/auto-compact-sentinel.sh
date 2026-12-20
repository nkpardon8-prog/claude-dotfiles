#!/usr/bin/env bash
# Idempotent source guard — second sourcing is a no-op (avoids `readonly` redeclaration
# errors if any caller transitively re-sources this lib).
[ -n "${_AC_LIB_LOADED:-}" ] && return 0
_AC_LIB_LOADED=1

# Shared helpers for the auto-compact-after-pre-compact feature.
# Sourced by `arm-auto-compact.sh` (writer) and `auto-compact-after-pre-compact.sh` (reader).
# Single source of truth for paths, schema, sentinel layout.
#
# Public functions:
#   ac_sentinel_path <sid>                    → echoes ~/.claude/progress/auto-compact-<sid>.json
#   ac_log_path                               → echoes ~/.claude/logs/auto-compact.log
#   ac_log <message>                          → append timestamped line to log; bounded ring (keep last 64K)
#   handoff_log <message>                     → delegate to ac_log with handoff: prefix
#   ac_resolve_session_id                     → echoes the current Claude Code session id (or empty); folds TTY basename into slug-fallback SID when CLAUDE_SESSION_ID unset (C1)
#   _ac_resolve_tty_basename_via_ppid         → echoes TTY basename (e.g. ttys012) via PPID-walk; empty on failure
#   ac_validate_tty <tty>                     → returns 0 if matches /dev/ttys[0-9]+, else 1
#   ac_claude_is <pid> <start> <tty>          → rc 0 iff that exact claude still leads that tty
#   ac_lock_delivery <sentinel>               → takes this session's delivery lock on fd 9; rc 1 if held
#   ac_is_test_stub <path>                    → rc 0 iff the path resolves inside a temp directory
#   ac_canonicalize_path <path>               → echoes realpath via cd -P; returns 1 on failure
#   _ac_validate_sentinel_path <path>         → shared preamble: symlink/size guard; returns 0 if OK
#   ac_write_sentinel <sid> <tty> <cwd> <nonce> → writes JSON sentinel via jq+atomic mv, mode 600
#   ac_read_sentinel_tty <path>               → echoes target_tty from sentinel (schema v1+)
#   ac_read_sentinel_cwd <path>               → echoes cwd from sentinel (schema v2+; empty for v1)
#   ac_read_sentinel_nonce <path>             → echoes marker_nonce from sentinel (schema v3+; empty for v1/v2)
#   ac_resolve_runpane_bin                    → echoes a runnable runpane (PANE_RUNPANE_BIN, else PATH); rc 1 if none
#   ac_validate_pane_panel_id <id>            → returns 0 if matches ^[A-Za-z0-9_-]{1,128}$
#   ac_write_sentinel_pane <sid> <tty|""> <cwd> <nonce> <panel> <runpane> <pane_dir> → Pane-delivery sentinel
#   ac_read_sentinel_delivery <path>          → echoes "pane" or "terminal" (absent field = terminal)
#   ac_read_sentinel_pane <path>              → echoes "<panel>\t<runpane>\t<pane_dir>" after validation
#   ac_read_breadcrumb_sid <path>             → echoes sid from breadcrumb (schema_version 1 only)
#   ac_read_breadcrumb_cwd <path>             → echoes cwd from breadcrumb (schema_version 1 only)
#   ac_read_breadcrumb_nonce <path>           → echoes nonce from breadcrumb (schema_version 1 only)
#   ac_read_breadcrumb_hostname <path>        → echoes hostname from breadcrumb (schema_version 1 only)
#
# Schema (v1):
#   {"schema_version":1,"target_tty":"/dev/ttys<N>","originating_command":"pre-compact"}
#
# Schema (v2 — Task 1.1a per pre-compact-soundness-hardening plan):
#   {"schema_version":2,...,"cwd":"/path/to/workspace"}
#
# Schema (v3 — R2 plan: adds marker_nonce for /post-compact-resume validation):
#   {"schema_version":3,...,"cwd":"/path/to/workspace","marker_nonce":"<uuid>"}
#
# Pane delivery (2026-10-16, still schema v3 — additive optional fields, every older reader
# picks fields by name so it ignores them):
#   {...v3 fields...,"delivery":"pane","pane_panel_id":"<id>","runpane_bin":"/abs/runpane","pane_dir":"/abs/.pane"}
#   target_tty is kept when resolvable and is "" otherwise. A sentinel WITHOUT `delivery` is a
#   Terminal.app sentinel, exactly as before.

readonly AC_SCHEMA_VERSION=3
readonly AC_MAX_SENTINEL_BYTES=4096

ac_sentinel_path() {
  printf '%s/.claude/progress/auto-compact-%s.json' "$HOME" "$1"
}

ac_log_path() {
  printf '%s/.claude/logs/auto-compact.log' "$HOME"
}

ac_log() {
  local log dir
  log=$(ac_log_path)
  dir=$(dirname "$log")
  # mkdir/chmod only when missing — saves a syscall pair on every log call.
  if [ ! -d "$dir" ]; then
    mkdir -p "$dir" 2>/dev/null
    chmod 700 "$dir" 2>/dev/null
  fi
  # umask 077 → log file mode 600 (matches sentinel mode for symmetry).
  ( umask 077 && printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >> "$log" ) 2>/dev/null || return 0
  # Bounded ring: if log exceeds 64KB, rewrite to last 32KB. Concurrent rotations can
  # truncate each other on burst load; accepted for a diagnostic ring (lossy is fine).
  local size
  size=$(wc -c < "$log" 2>/dev/null | tr -d '[:space:]')
  if [ -n "$size" ] && [ "$size" -gt 65536 ]; then
    local tmp
    tmp="${log}.tmp.$$"
    ( umask 077 && tail -c 32768 "$log" > "$tmp" ) 2>/dev/null && mv "$tmp" "$log" 2>/dev/null
  fi
  return 0
}

# Delegate to ac_log with handoff: prefix — no new log file (same ring, same rotation).
handoff_log() {
  ac_log "handoff:$1"
}

# ac_notify <message> — a failure the owner must SEE, not just a log line: logged as `notify`
# and shown as a macOS notification (message passed as argv, never interpolated into the
# script). Under AUTO_COMPACT_TEST_NO_FIRE only the log line is written.
ac_notify() {
  ac_log "notify $1"
  [ -n "${AUTO_COMPACT_TEST_NO_FIRE:-}" ] && return 0
  command -v osascript >/dev/null 2>&1 || return 0
  osascript -e 'on run argv' \
    -e 'display notification (item 1 of argv) with title "Auto-compact" sound name "Basso"' \
    -e 'end run' "$1" >/dev/null 2>&1 9>&- &
  return 0
}

# ---------------------------------------------------------------------------
# _ac_resolve_tty_basename_via_ppid
#
# C1 fix: resolves the controlling TTY basename (e.g. "ttys012") by walking
# the PPID chain — the same algorithm arm-auto-compact.sh uses to derive the
# target TTY.  Echoes the basename (without /dev/) on success; echoes nothing
# on failure (no TTY found, or TTY form not recognized).
#
# Only used by ac_resolve_session_id when CLAUDE_SESSION_ID is unset (slug
# fallback path).  When CLAUDE_SESSION_ID IS set the env var is returned
# as-is — no TTY suffix needed (the env var is already session-authoritative).
# ---------------------------------------------------------------------------
_ac_resolve_tty_basename_via_ppid() {
  local check_pid raw_tty
  check_pid="${PPID:-}"
  local _hop
  for _hop in 1 2 3 4 5; do
    [ -z "$check_pid" ] && break
    if [ "$check_pid" = "0" ] || [ "$check_pid" = "1" ]; then break; fi
    raw_tty=$(ps -o tty= -p "$check_pid" 2>/dev/null | tr -d '[:space:]')
    case "$raw_tty" in
      ttys[0-9]*) printf '%s' "$raw_tty"; return 0 ;;
    esac
    check_pid=$(ps -o ppid= -p "$check_pid" 2>/dev/null | tr -d '[:space:]')
  done
  # No TTY found in ancestry — return nothing (caller treats empty as "no TTY").
  return 1
}

# ---------------------------------------------------------------------------
# ac_compute_sid8 <sid>
#
# R3-fix-sweep C2: TTY-aware SID8 computation.  When SID contains a __ttysN
# suffix (slug-fallback path in ac_resolve_session_id), `head -c 8` returns
# only the first 8 bytes of the transcript UUID — the TTY discriminator is at
# position ~36+ and is never reached.  Two parallel sessions in the same cwd
# therefore get the same SID8, causing handoff filename clobber.
#
# This helper preserves the TTY suffix in SID8 so parallel-track sessions
# produce DISTINCT handoff filenames.
#
# Format:
#   With TTY suffix:    <first_8_of_transcript_uuid>_<tty_basename>
#   Without TTY suffix: <first_8_of_sid>  (unchanged behaviour — env-var path)
#
# Output charset: [A-Za-z0-9_-]+  — safe for filename construction.
# The underscore separator between UUID prefix and tty_basename is a single _
# (not double __) to keep SID8 short and human-readable while still
# distinguishing it from the UUID portion.
# ---------------------------------------------------------------------------
ac_compute_sid8() {
  local sid="$1"
  case "$sid" in
    *__ttys[0-9]*)
      local transcript_part tty_suffix prefix
      transcript_part="${sid%%__*}"
      tty_suffix="${sid##*__}"
      prefix=$(printf '%s' "$transcript_part" | head -c 8)
      [ -z "$prefix" ] && prefix="$transcript_part"
      printf '%s_%s' "$prefix" "$tty_suffix"
      ;;
    *)
      local prefix
      prefix=$(printf '%s' "$sid" | head -c 8)
      [ -z "$prefix" ] && prefix="$sid"
      printf '%s' "$prefix"
      ;;
  esac
}

ac_resolve_session_id() {
  local sid="${CLAUDE_SESSION_ID:-${CLAUDE_CODE_SESSION_ID:-}}"
  if [ -z "$sid" ]; then
    # Slug derivation: Claude Code's project transcript dirs replace every
    # non-alphanumeric byte of the absolute path with `-`. The naive
    # `s|/|-|g; s|^|-|` produces a double leading dash and ignores spaces.
    local slug dir transcript_sid tty_base
    slug=$(pwd | sed 's|[^A-Za-z0-9]|-|g')
    dir="$HOME/.claude/projects/${slug}"
    if [ -d "$dir" ]; then
      transcript_sid=$(ls -t "$dir"/*.jsonl 2>/dev/null | head -1 | xargs -I {} basename {} .jsonl 2>/dev/null)
    else
      transcript_sid=""
    fi
    # C1: fold TTY basename into slug-fallback SID to disambiguate N parallel
    # sessions sharing the same cwd (each session's claude process has a
    # distinct controlling TTY).  Format: <transcript_sid>__<tty_base>
    # Double underscore chosen: sanitizable ([A-Za-z0-9_-] set keeps both
    # underscores), visually distinct from single-underscore UUID delimiters.
    # Only fold when (a) CLAUDE_SESSION_ID was unset (we are in fallback mode)
    # AND (b) a transcript SID was found AND (c) the TTY resolves cleanly.
    if [ -n "$transcript_sid" ]; then
      tty_base=$(_ac_resolve_tty_basename_via_ppid 2>/dev/null) || tty_base=""
      if [ -n "$tty_base" ]; then
        sid="${transcript_sid}__${tty_base}"
      else
        sid="$transcript_sid"
      fi
    fi
  fi
  local final_sid
  final_sid=$(printf '%s' "$sid" | tr -cd 'A-Za-z0-9_-' | head -c 128)
  # Phase 4 (Round 4): refuse empty SID — emit arm-failed log and return non-zero.
  # An empty SID would result in a sentinel named auto-compact-.json (the "empty-SID
  # collision" where the first session in any new cwd shares a sentinel with any other
  # session that also resolves to an empty SID).
  if [ -z "$final_sid" ]; then
    ac_log "arm_failed reason=empty-sid cwd=$(pwd)"
    return 1
  fi
  printf '%s' "$final_sid"
}

ac_validate_tty() {
  [[ "$1" =~ ^/dev/ttys[0-9]+$ ]]
}

# ---------------------------------------------------------------------------
# Session-correlation helpers (bulletproof pre-compact↔compact↔resume delivery).
#
# The delivery seam (which Terminal tab the Stop hook types /compact + /post-compact-resume
# into) must bind to the TARGET SESSION'S OWN `claude` process — never to a bare `tty`, which
# is unstable across tab churn and shared across concurrent sessions. With N concurrent sessions
# the old tty-bound match misfired into a SIBLING session's tab (incident 2026-05-31 04:42Z:
# 49d80a3a's resume consumed by 24a704c2; R9 refused → safe, but no auto-resume).
#
# Proven contracts (scripts/hooks/session-correlation-assumptions/, 6/6 PASS 2026-05-31):
#   - An anchored-ERE ancestry walk resolves the session's REAL TUI `claude` (NOT a node wrapper,
#     a `.claude-dotfiles` path, or the `ucomm` version string). The walk climbs ONLY the caller's
#     own ancestry, so a Stop hook (a direct claude child) resolves ITS OWN session and can never
#     reach a sibling. (A1)
#   - `ps -o lstart=` + normalization is a byte-stable per-process birth time → defeats macOS pid
#     reuse when paired with the pid. (A5)
#   - foreground-PG-leader (`+`) check, PID-PINNED, rejects dead/non-claude/sibling/wrong-tty. (A3)
#   - `ps -o tty=` derives the controlling tty even mid-tool-call; a no-tty proc → fail-closed. (A4)
#
# ERE rationale: matches `claude`, `/path/to/claude`, `claude --flags`; rejects `.claude-dotfiles`,
# `node …/claude-cli.js`, `claudette`. MUST use `ps -o args=` (argv[0]) — NEVER `ucomm`, which is
# the version string (e.g. "2.1.156"); the 2026-05-14 regression aborted every arm for ~10 days
# because it matched on ucomm.
# ---------------------------------------------------------------------------
_AC_CLAUDE_ERE='(^|[[:space:]/])claude([[:space:]]|$)'

# ac_resolve_own_claude_pid → echoes the caller's own session `claude` pid; rc 1 on miss.
# Walks the PPID chain up to 8 hops (margin: a Stop hook is a direct child = hop 1, but a tool/
# wrapper-invoked context can be deeper — fingerprint recorded hop 3 via run-all+perl). Matches on
# `ps -o args=` with the anchored claude ERE; never ucomm.
ac_resolve_own_claude_pid() {
  local p="${PPID:-}" hop args
  for hop in 1 2 3 4 5 6 7 8; do
    [ -z "$p" ] && break
    if [ "$p" = "0" ] || [ "$p" = "1" ]; then break; fi
    args=$(ps -ww -o args= -p "$p" 2>/dev/null)
    if printf '%s' "$args" | grep -Eq "$_AC_CLAUDE_ERE"; then
      printf '%s' "$p"; return 0
    fi
    p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d '[:space:]')
  done
  return 1
}

# ac_pid_starttime <pid> → echoes a normalized, byte-stable process birth time (or empty).
# `ps -o lstart=` emits trailing spaces and double-spaces single-digit days ("May  5"); `tr -s ' '`
# + trim collapse that to a deterministic comparison key so the fire-path equality check cannot
# false-mismatch on whitespace/locale jitter (which would silently abort EVERY fire).
ac_pid_starttime() {
  ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' | sed 's/^ //;s/ *$//'
}

# ac_pid_argv_is_claude <pid> → rc 0 iff the pid's argv matches the anchored claude ERE.
ac_pid_argv_is_claude() {
  ps -ww -o args= -p "$1" 2>/dev/null | grep -Eq "$_AC_CLAUDE_ERE"
}

# ac_pid_tty <pid> → echoes the pid's controlling tty as /dev/ttysN; rc 1 (empty) for a process
# with no controlling terminal (ps reports "" or "??") — fail-closed so a severed/disowned proc
# can never yield a stale ttysN to type into.
ac_pid_tty() {
  local t
  t=$(ps -o tty= -p "$1" 2>/dev/null | tr -d '[:space:]')
  case "$t" in
    ttys[0-9]*) printf '/dev/%s' "$t"; return 0 ;;
  esac
  return 1
}

# ac_pid_is_foreground_leader_on_tty <pid> <ttysN> → rc 0 iff <pid> is the foreground-PG leader
# (`+` in stat) on <ttysN> AND its argv is claude. PID-PINNED: a sibling session's legitimate
# claude on the same tty is REJECTED (the exact incident the old "any foreground claude" check
# allowed). <ttysN> is the basename form (no /dev/), matching `ps -t`.
ac_pid_is_foreground_leader_on_tty() {
  ps -ww -t "$2" -o stat=,pid=,args= 2>/dev/null \
    | awk -v want="$1" '$1 ~ /\+/ && $2==want && $0 ~ /(^| |\/)claude( |$)/ {f=1} END{exit f?0:1}'
}

# ac_claude_is <pid> <start-time> <tty> → rc 0 iff that exact process is still claude, still on that
# tty and still its foreground leader. Run immediately before every write into a window.
ac_claude_is() {
  [ -n "$1" ] && [ -n "$2" ] && ac_validate_tty "$3" || return 1
  [ "$(ac_pid_tty "$1")" = "$3" ] && [ "$(ac_pid_starttime "$1")" = "$2" ] \
    && ac_pid_argv_is_claude "$1" && ac_pid_is_foreground_leader_on_tty "$1" "${3#/dev/}"
}

# ---------------------------------------------------------------------------
# A sentinel is permission for ONE delivery. The helper renames it to <sentinel>.consumed right before
# its first write; only the Stop hook asks for permission, and only <sentinel> grants it. Readers that
# ask "did /pre-compact run here?" accept either name.
# ---------------------------------------------------------------------------

# ac_lock_delivery <sentinel> → takes <sentinel>.lock on fd 9, without waiting. The kernel holds it
# for as long as any process keeps that fd open, so the helper inherits it from the hook and a crash
# releases it. rc 1 = another process holds it, 2 = the lock file cannot be opened. Nothing may ever
# delete a lock file: its holder keeps the deleted one, and the next caller would lock a new one.
ac_lock_delivery() {
  mkdir -p "$(dirname "$1")" 2>/dev/null
  { exec 9>>"$1.lock"; } 2>/dev/null || return 2
  perl -MFcntl=:flock -e 'open my $f, ">>&=9" or exit 2; exit(flock($f, LOCK_EX | LOCK_NB) ? 0 : 1)'
}

# ac_is_test_stub <path> → under AUTO_COMPACT_TEST_NO_FIRE only such a tool may run: the real osascript
# and runpane never live in a temp directory, and a symlink to them resolves outside it.
ac_is_test_stub() {
  [ -f "$1" ] || return 1
  case "$(/usr/bin/perl -MCwd=realpath -e 'print realpath(shift) // ""' "$1")" in
    /private/tmp/?*|/private/var/folders/?*) return 0 ;;
  esac
  return 1
}

# Returns canonical path via `cd -P` + `pwd -P`. Returns 1 on failure.
# Used at arm time AND at primer-compare to ensure string equality holds across
# symlinks, trailing slashes, and ./-segments.
ac_canonicalize_path() {
  local p="$1"
  [ -z "$p" ] && return 1
  ( cd -P "$p" 2>/dev/null && pwd -P ) || return 1
}

# Shared preamble: validate sentinel path before reading.
# Returns 0 if file is safe to read; non-zero (and logs) otherwise.
# Checks: file exists, not a symlink, not oversized.
_ac_validate_sentinel_path() {
  local p="$1"
  [ -f "$p" ] || return 1
  if [ -L "$p" ]; then ac_log "skip-sentinel reason=symlink path=$p"; return 1; fi
  local size
  # Explicit if-elif for stat: no || chaining which short-circuits on macOS BSD stat.
  if size=$(stat -f %z "$p" 2>/dev/null); then
    :
  elif size=$(stat -c %s "$p" 2>/dev/null); then
    :
  else
    size=0
  fi
  size=$(printf '%s' "$size" | tr -d '[:space:]')
  [ -z "$size" ] && size=0
  if [ "$size" -gt "${AC_MAX_SENTINEL_BYTES:-4096}" ]; then
    ac_log "skip-sentinel reason=oversized size=$size path=$p"
    return 1
  fi
  return 0
}

# Writes a sentinel JSON file atomically (tmp+rename) with mode 600.
# Args: <sid> <tty> <cwd> <nonce>
# The nonce arg is the marker_nonce that /pre-compact will embed in CLAUDE.local.md's
# END-OF-HANDOFF marker; /post-compact-resume validates nonce consistency.
# JSON construction via jq -c -n — escapes all special characters in cwd correctly
# (defense against path-injection if cwd contains quotes, backslashes, etc.).
ac_write_sentinel() {
  local sid="$1" tty="$2" cwd="${3:-}" nonce="${4:-}"
  local path
  path=$(ac_sentinel_path "$sid")
  ac_validate_tty "$tty" || return 1
  mkdir -p "$(dirname "$path")" 2>/dev/null
  chmod 700 "$(dirname "$path")" 2>/dev/null
  # Build JSON via jq -c -n — argjson for numeric schema_version, --arg for strings.
  local json
  json=$(jq -c -n \
    --argjson sv "$AC_SCHEMA_VERSION" \
    --arg tty "$tty" \
    --arg cwd "$cwd" \
    --arg nonce "$nonce" \
    '{schema_version:$sv,target_tty:$tty,originating_command:"pre-compact",cwd:$cwd,marker_nonce:$nonce}') || return 1
  # H8: reject sentinel JSON that exceeds the size cap (defends against oversized cwd
  # or nonce values inflating the sentinel beyond the expected ~300-byte range).
  if [ "${#json}" -gt "${AC_MAX_SENTINEL_BYTES:-4096}" ]; then
    ac_log "ac_write_sentinel skip reason=oversize size=${#json} limit=${AC_MAX_SENTINEL_BYTES:-4096}"
    return 1
  fi
  # Atomic write via temp+rename (POSIX same-fs atomicity verified by smoke 03).
  # Hook subprocess — not subject to orchestrator Bash tool restrictions.
  local tmp="${path}.tmp.$$"
  ( umask 077; printf '%s\n' "$json" > "$tmp" ) 2>/dev/null || return 1
  mv "$tmp" "$path" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
}

# Reads target_tty from a sentinel after validating: not a symlink, size bounded,
# parseable JSON, schema_version in range [1, AC_SCHEMA_VERSION], originating_command
# is "pre-compact", and target_tty is a valid TTY.
# Accepts ANY schema_version from 1 up to AC_SCHEMA_VERSION for backwards-compat.
# Echoes the validated target_tty on success, nothing on failure (returns non-zero).
ac_read_sentinel_tty() {
  local path="$1"
  _ac_validate_sentinel_path "$path" || return 1
  local raw
  # jq filter: type-guard on schema_version, range check, originating_command,
  # and string type-guard on target_tty. Parenthesization is LOAD-BEARING:
  # `((.target_tty // "") | type) == "string"` — without parens, jq `|` has lower
  # precedence than `and`, causing incorrect parse (round 3 regression).
  raw=$(jq -r --argjson v "$AC_SCHEMA_VERSION" '
    if type == "object"
       and ((.schema_version | type) == "number")
       and (.schema_version >= 1 and .schema_version <= $v)
       and (.originating_command // "") == "pre-compact"
       and (((.target_tty // "") | type) == "string")
    then .target_tty else empty end' < "$path" 2>/dev/null)
  if ! ac_validate_tty "$raw"; then
    ac_log "invalid target_tty='$raw' path=$path"
    return 1
  fi
  printf '%s' "$raw"
}

# Reads the cwd field from a sentinel after validating schema, size, type guards.
# Returns empty string (non-zero exit) for v1 sentinels (no cwd field), symlinks,
# oversized files, jq parse failures, schema_version out of range, or empty/missing cwd.
# Echoes the validated cwd on success, nothing on failure (returns non-zero).
ac_read_sentinel_cwd() {
  local sentinel="$1"
  _ac_validate_sentinel_path "$sentinel" || { ac_log "skip-sentinel reason=validate-failed path=$sentinel"; return 1; }
  local cwd
  cwd=$(jq -r --argjson v "${AC_SCHEMA_VERSION:-3}" '
    if ((.schema_version | type) == "number")
       and .schema_version >= 1
       and .schema_version <= $v
       and .originating_command == "pre-compact"
       and ((.cwd | type) == "string")
       and (.cwd != "")
    then .cwd
    else empty
    end' "$sentinel" 2>/dev/null) || { ac_log "skip-sentinel reason=jq-parse path=$sentinel"; return 1; }
  if [ -z "$cwd" ]; then
    ac_log "skip-sentinel reason=no-cwd-or-invalid-schema path=$sentinel"
    return 1
  fi
  printf '%s' "$cwd"
}

# Reads the marker_nonce field from a sentinel (schema v3+).
# Returns empty string (non-zero exit) for v1/v2 sentinels or missing field.
# Used by /post-compact-resume for nonce consistency validation.
ac_read_sentinel_nonce() {
  local sentinel="$1"
  _ac_validate_sentinel_path "$sentinel" || return 1
  local nonce
  nonce=$(jq -r --argjson v "${AC_SCHEMA_VERSION:-3}" '
    if ((.schema_version | type) == "number")
       and .schema_version >= 1
       and .schema_version <= $v
       and (.originating_command // "") == "pre-compact"
       and (((.marker_nonce // "") | type) == "string")
       and (.marker_nonce != "")
    then .marker_nonce
    else empty
    end' "$sentinel" 2>/dev/null) || { ac_log "skip-sentinel-nonce reason=jq-parse path=$sentinel"; return 1; }
  if [ -z "$nonce" ]; then
    return 1
  fi
  printf '%s' "$nonce"
}

# ---------------------------------------------------------------------------
# H1 (Commit 3 fix-sweep): ac_read_breadcrumb_* and _ac_validate_breadcrumb were
# defined here but never called — post-compact-resume-step2.sh inlines its own jq
# for breadcrumb reads and does not delegate to these helpers. Keeping dead helpers
# is actively harmful: _ac_validate_breadcrumb emitted `breadcrumb_read_invalid_schema`
# which could never fire, creating a phantom log verb in LOG_VERBS.md that G5 reverse
# scan would flag. Deleted here; step2.sh's inline jq is the canonical implementation.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# PANE DELIVERY (2026-10-16). Inside the Pane app the Claude pty is not a Terminal.app tab, so
# AppleScript `do script` finds no matching tab. A Pane panel is addressed by its panel id through
# the `runpane` CLI instead. These helpers are used ONLY on the Pane branch; the Terminal.app
# path never calls them.
# ---------------------------------------------------------------------------

ac_validate_pane_panel_id() {
  [[ "$1" =~ ^[A-Za-z0-9_-]{1,128}$ ]]
}

# Absolute path, no control bytes, bounded length. Used for runpane_bin / pane_dir.
_ac_validate_abs_path() {
  local p="$1"
  [ -n "$p" ] && [ "${#p}" -le 1024 ] || return 1
  case "$p" in /*) ;; *) return 1 ;; esac
  [[ "$p" =~ [[:cntrl:]] ]] && return 1
  return 0
}

# Echoes a runnable runpane binary: PANE_RUNPANE_BIN when it is an executable file, else
# `runpane` on PATH (resolved to an absolute path). rc 1 when neither exists.
ac_resolve_runpane_bin() {
  local b="${PANE_RUNPANE_BIN:-}"
  if [ -n "$b" ] && [ -f "$b" ] && [ -x "$b" ] && _ac_validate_abs_path "$b"; then
    printf '%s' "$b"; return 0
  fi
  b=$(command -v runpane 2>/dev/null) || b=""
  if [ -n "$b" ] && [ -f "$b" ] && [ -x "$b" ] && _ac_validate_abs_path "$b"; then
    printf '%s' "$b"; return 0
  fi
  return 1
}

# Args: <sid> <tty-or-empty> <cwd> <nonce> <panel_id> <runpane_bin> <pane_dir>
# Same atomic tmp+rename, mode 600 and size cap as ac_write_sentinel (kept separate so the
# Terminal.app writer is untouched).
ac_write_sentinel_pane() {
  local sid="$1" tty="$2" cwd="${3:-}" nonce="${4:-}" panel="$5" rp="$6" pdir="$7"
  local path
  path=$(ac_sentinel_path "$sid")
  ac_validate_tty "$tty" || tty=""
  ac_validate_pane_panel_id "$panel" || return 1
  _ac_validate_abs_path "$rp" || return 1
  _ac_validate_abs_path "$pdir" || return 1
  mkdir -p "$(dirname "$path")" 2>/dev/null
  chmod 700 "$(dirname "$path")" 2>/dev/null
  local json
  json=$(jq -c -n \
    --argjson sv "$AC_SCHEMA_VERSION" \
    --arg tty "$tty" \
    --arg cwd "$cwd" \
    --arg nonce "$nonce" \
    --arg panel "$panel" \
    --arg rp "$rp" \
    --arg pdir "$pdir" \
    '{schema_version:$sv,target_tty:$tty,originating_command:"pre-compact",cwd:$cwd,marker_nonce:$nonce,delivery:"pane",pane_panel_id:$panel,runpane_bin:$rp,pane_dir:$pdir}') || return 1
  if [ "${#json}" -gt "${AC_MAX_SENTINEL_BYTES:-4096}" ]; then
    ac_log "ac_write_sentinel skip reason=oversize size=${#json} limit=${AC_MAX_SENTINEL_BYTES:-4096} delivery=pane"
    return 1
  fi
  local tmp="${path}.tmp.$$"
  ( umask 077; printf '%s\n' "$json" > "$tmp" ) 2>/dev/null || return 1
  mv "$tmp" "$path" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
}

# Echoes "pane" when the sentinel asks for Pane delivery, "terminal" otherwise (including a
# missing/unknown `delivery` field — every pre-Pane sentinel is a Terminal.app sentinel).
ac_read_sentinel_delivery() {
  local path="$1" d
  _ac_validate_sentinel_path "$path" || return 1
  d=$(jq -r 'if type == "object" and (.delivery // "") == "pane" then "pane" else "terminal" end' < "$path" 2>/dev/null) || d="terminal"
  [ "$d" = "pane" ] && printf 'pane' || printf 'terminal'
}

# Echoes "<panel_id>\t<runpane_bin>\t<pane_dir>" for a schema-valid Pane sentinel; rc 1 (and a
# log line) when any field fails validation.
ac_read_sentinel_pane() {
  local path="$1" raw panel rp pdir
  _ac_validate_sentinel_path "$path" || return 1
  raw=$(jq -r --argjson v "$AC_SCHEMA_VERSION" '
    if type == "object"
       and ((.schema_version | type) == "number")
       and (.schema_version >= 1 and .schema_version <= $v)
       and (.originating_command // "") == "pre-compact"
       and (.delivery // "") == "pane"
       and ((.pane_panel_id | type) == "string")
       and ((.runpane_bin | type) == "string")
       and ((.pane_dir | type) == "string")
    then [.pane_panel_id, .runpane_bin, .pane_dir] | @tsv else empty end' < "$path" 2>/dev/null)
  IFS=$'\t' read -r panel rp pdir <<EOF
$raw
EOF
  if ! ac_validate_pane_panel_id "$panel" || ! _ac_validate_abs_path "$rp" || ! _ac_validate_abs_path "$pdir"; then
    ac_log "skip-sentinel reason=pane-fields-invalid path=$path"
    return 1
  fi
  printf '%s\t%s\t%s' "$panel" "$rp" "$pdir"
}
