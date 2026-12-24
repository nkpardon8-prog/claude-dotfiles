#!/bin/sh
# rd-reporter-start: the dashboard reporter of the pool user (com.rdocker.reporter-rd), on whatever node this Mac has:
# Homebrew's, else the pool user's own (mise). None yet: exit, and launchd tries again a minute later.
set -u
NODE=/opt/homebrew/bin/node
[ -x "$NODE" ] || NODE=$("$HOME/.local/bin/mise" which node 2>/dev/null)
[ -x "$NODE" ] || { echo "rd-reporter-start: no node yet" >&2; exit 75; }
exec "$NODE" "$HOME/.local/share/rdocker/reporter/rd-reporter.mjs"
