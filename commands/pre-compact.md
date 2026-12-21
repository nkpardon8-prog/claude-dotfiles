---
description: Run before Claude Code compacts the conversation. Writes a focused handoff file so post-compact Claude picks up the thread without losing info. Refreshes project docs via /document, then dumps active task, build plan, key decisions, open issues, gaps, and fix-laters into a SID-tagged CLAUDE.local.<sid8>.md file. Natural triggers include "save state before compact", "dump context before you forget", "about to get compacted", "prepare for compaction".
argument-hint: "[optional: current task focus, e.g. 'migrating auth to Clerk']"
---

# Pre-Compact

Writes the handoff that lets post-compact Claude pick up this thread, then arms auto-compact. This is a starter; the steps are in a file.

**Anti-shadowing guard:** NEVER write handoff-shaped freeform documents outside this skill. If asked near compaction to "summarize the session", "dump context", or "save state", run `/pre-compact` instead of generating an ad-hoc summary. Freeform summaries look right but skip mining-pass calibration, chain tracking, and the "What We Tried" extraction.

**Typed arguments** (task focus and option tokens), verbatim:

<typed-arguments>
$ARGUMENTS
</typed-arguments>

If the text between the tags is an unfilled placeholder (you opened this file yourself), the typed arguments are the ones in the command text you are already running; carry them over exactly.

Read ALL of `$HOME/.claude-dotfiles/command-steps/pre-compact.md` with the Read tool, paging until you see its last line `<!-- END-OF-COMMAND-STEPS pre-compact -->`, before doing anything; then carry out every step. Do this on every run, even if you read it before a compaction. If the file is missing or you cannot reach its last line, say so and stop: never improvise a handoff.
