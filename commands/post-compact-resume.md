# Post-Compact Resume

Fired automatically after `/compact` by the Stop-hook chain, which types `/post-compact-resume <session_id>` into the input queue; the TUI runs it next turn. R8: `<session_id>` is the platform's authoritative UUID from the Stop hook payload - used verbatim, never rederived.

This is a starter; the steps are in a file.

**Typed argument** (the session id), verbatim between the tags:

<typed-arguments>
$ARGUMENTS
</typed-arguments>

If the text between the tags is an unfilled placeholder (you opened this file yourself), the typed arguments are the ones in the command text you are already running; carry them over exactly.

Read ALL of `$HOME/.claude-dotfiles/command-steps/post-compact-resume.md` with the Read tool, paging until you see its last line `<!-- END-OF-COMMAND-STEPS post-compact-resume -->`, before doing anything; then carry out every step. Do this on every run, even if you read it before a compaction. If the file is missing or you cannot reach its last line, say so and stop: never improvise a handoff or a resume.
