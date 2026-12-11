"""A fake agent tab for line-codex-tab tests. It behaves the way the live tabs were observed to:
typed text lands in the composer WITHOUT submitting, and only an Enter submits - and only when the composer
holds text. Both the Terminal fake (osascript) and the Pane fake (runpane) drive the same model, so a test
can assert what the target actually received, not what the script believed it sent."""
import json

RULE = "─" * 40
PLACEHOLDER = "Ask Codex to do anything"


class TabModel:
    def __init__(self, kind="codex"):
        self.kind = kind
        self.composer = ""
        self.history = []          # visible earlier output
        self.submitted = []        # every message the agent actually received
        self.busy = False
        self.dialog = False        # a permission dialog is showing
        self.raw = None            # a fixed screen, overriding the render
        self.swallow_type = False  # typed text never reaches the composer
        self.enter_noop = False    # Enter does nothing
        self.work_on_submit = True # the agent starts working after a submit (else it finishes silently)
        self.echo_submitted = True # the submitted text stays visible in the output
        self.leaked_enter = 0      # Enter presses that hit a dialog
        self.leaked_text = []      # text typed into a dialog
        self.wrap = 0              # wrap the composer at this many columns (0 = no wrapping)

    def to_dict(self):
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d):
        m = cls(d.get("kind", "codex"))
        m.__dict__.update(d)
        return m

    def type(self, text):
        if self.dialog:
            self.leaked_text.append(text)
        elif not self.swallow_type:
            self.composer += text

    def enter(self):
        if self.dialog:
            self.leaked_enter += 1
            return
        if self.enter_noop or not self.composer:
            return
        self.submitted.append(self.composer)
        if self.echo_submitted:
            self.history.append(("› " if self.kind == "codex" else "> ") + self.composer)
        self.composer = ""
        self.busy = self.work_on_submit

    def wrapped(self, first, text, rest):
        if not self.wrap or len(text) <= self.wrap:
            return [first + text]
        chunks = [text[i:i + self.wrap] for i in range(0, len(text), self.wrap)]
        return [first + chunks[0]] + [rest + c for c in chunks[1:]]

    def render(self):
        if self.raw is not None:
            return self.raw
        rows = list(self.history)
        if self.kind == "codex":
            if self.dialog:
                rows += ["Would you like to run the following command?", "  $ git push",
                         "› 1. Yes, proceed (y)", "  2. No, and tell Codex what to do differently (esc)",
                         "Press enter to confirm or esc to cancel"]
                return "\n".join(rows) + "\n"
            if self.busy:
                rows.append("• Working (3s • esc to interrupt)")
            rows += self.wrapped("› ", self.composer or PLACEHOLDER, "  ") + ["  gpt-6.2 high · ~/work"]
            return "\n".join(rows) + "\n"
        if self.dialog:
            rows += ["Do you want to proceed?", "❯ 1. Yes", "  2. No"]
            return "\n".join(rows) + "\n"
        if self.busy:
            rows.append("✻ Pondering… (12s · esc to interrupt)")
        rows += [RULE] + self.wrapped("❯ ", self.composer, "  ") + [RULE, "  ? for shortcuts"]
        return "\n".join(rows) + "\n"
