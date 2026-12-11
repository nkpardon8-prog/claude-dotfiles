#!/bin/bash
# Forced command for the ssh key another Mac uses to message agents on THIS Mac.
# authorized_keys line: restrict,command="~/.claude-dotfiles/scripts/line-ssh-entry.sh" ssh-ed25519 AAAA... label
# Only the two exact commands line-codex-tab.py sends are allowed; anything else is refused. The message
# itself arrives as JSON on stdin and is never part of the command line.
set -u
REQ="${SSH_ORIGINAL_COMMAND:-}"
BASE="python3 ~/.claude-dotfiles/scripts/line-codex-tab.py send --local-only --exact --stdin"
case "$REQ" in
  "$BASE"|"$BASE --probe")
    exec /usr/bin/python3 "$HOME/.claude-dotfiles/scripts/line-codex-tab.py" send --local-only --exact --stdin ${REQ#"$BASE"} ;;
  *)
    echo "refused" >&2
    exit 126 ;;
esac
