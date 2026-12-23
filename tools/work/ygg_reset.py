#!/usr/bin/env python3
"""Spend a usage reset through the provider's own client, and only when it is worth spending.

The unmodified CLI is opened in a terminal on the account's host, given its own `/limit-reset`
command, and answered. What is on the screen decides: a screen this file does not recognise is
closed again, and nothing is spent. Before the command is typed, the session is asked which account
it runs as, because the command alone can already act.
"""
import re, shlex, subprocess, time

NONE = re.compile(r"isn't available|\bcan['’]t reset your [\w\s-]*limits?\b|No reset to use|no longer on offer|not at (?:a|one)|nothing was used|"
                  r"can't be used|Couldn't check for a reset|reset used\s*·\s*available again", re.I)
# The client's own success titles, in its own capitals. A success closes the offer for good, and the words
# "limit reset" also stand in refusals and status lines ("your weekly limit resets Sun"), so they are not enough.
DONE = re.compile(r"\b(?:Weekly limits|Limits) reset\b|"
                  r"\b(?:Reset|(?:Weekly|Full|5-hour) reset) used\b(?!\s*·\s*available again)|"
                  r"(?<!Fable )\breset used\s*·\s*you're still at your\b|"
                  r"\b(?:5-hour|session) limit reset\s*·\s*next reset\b")
# Success only as an answer to the confirming key. Before it, these speak of an earlier try or of no limit at all.
DONE_AFTER = re.compile(r"went through after all|Your limits are clear", re.I)
NOTHING = re.compile(r"nothing was used|already reset on its own", re.I)
SHORT_DONE = re.compile(r"(?:5-hour|session) limit reset\s*·\s*next reset|weekly limit still applies", re.I)
UNSURE = re.compile(r"Couldn't confirm|may (?:still )?(?:have gone|be going) through", re.I)
YES = re.compile(r"❯\s*(?:\d[.)]\s*)?(?:Yes, use my [\w\s-]*reset|Reset (?:my|your) (?:5-hour|weekly|usage) limits?(?: now)?)\b", re.I)
OFFER = re.compile(YES.pattern.replace("❯", "", 1), re.I)
# Any sign that allowance is left. A count of resets ("1 reset left") is not such a sign.
EARLY = re.compile(
    r"\banyway\b|\bstill have\b|haven't (?:yet )?(?:hit|reached)|\bnot (?:yet )?(?:hit|reached)\b|"
    r"\bnot (?:yet )?at (?:a|any|your|the) (?:[\w-]+ )?limit|\b(?:below|under) (?:a|any|your|the) (?:[\w-]+ )?limit|"
    # A full stop ends the sentence these three look within; a decimal point does not.
    r"\d\s*(?:%|percent\b)(?:[^·.?❯]|\.(?=\d)){0,60}?\b(?:left|remaining|unused|available)\b|"
    r"\b(?:left|remaining)\b(?:[^·.?❯]|\.(?=\d)){0,30}?\d\s*(?:%|percent\b)|"
    r"\b(?:usage|allowance|quota|limit)s?\b(?:[^·.?❯]|\.(?=\d)){0,30}?(?<!reset )(?<!resets )\b(?:left|remaining)\b", re.I)

# Which reset a dialog is for. Each kind needs words of its own; neither is assumed.
REFILL = re.compile(r"\brefills your (.{0,80}?) now\b", re.I)
FIVE = re.compile(r"\b(?:5-hour|five-hour)\b|\bsession (?:limit|reset|and\b)", re.I)
WEEK = re.compile(r"\bweek|\b(?:7|seven)-day", re.I)
STILL_WEEKLY = re.compile(r"(?:counts (?:toward|against)|uses) (?:your )?weekly(?: limit)?|weekly limit still applies", re.I)
WEEK_ASIDE = re.compile(r"weekly reset day stays|once a week|1/week", re.I)
COUNT = re.compile(r"\b\d+\s+(?:full\s+)?resets?\s+(?:left|remaining)\b", re.I)    # how many are held, not which this is
FABLE = re.compile(r"Fable reset|what Fable used", re.I)          # one model's allowance: neither kind
EMAIL = re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)+")


def worth(short_used, week_used, week_left_h, short_left_h, full_until_h, lag, refused=False):
    """Which reset is worth using now: 'full', 'short', or None.

    full: clears the weekly allowance and exists until a deadline (`full_until_h`, None when there is none).
    short: clears only the five-hour window, once a week, and still counts toward the week.
    Unused allowance is never thrown away, except where the reset itself is about to expire. A window counts as
    empty at 100%, or when a job was `refused` by it moments ago.
    """
    at_week = week_used >= 100 or (refused and week_used >= 98)
    at_short = short_used >= 100 or (refused and short_used >= 95)
    if full_until_h is not None and full_until_h > 0:
        if at_week and week_left_h > 3:
            return "full"
        # A reset only works at a limit, and unused it is worth nothing. It takes away no allowance that is
        # left, so in the last day the first limit of any kind is good enough: a later one may never come.
        # Except where the five hours are about to turn anyway and there is time for another limit after that.
        if (at_week or at_short) and full_until_h <= 24 and (at_week or short_left_h >= 0.25 or full_until_h <= 6):
            return "full"
    if at_short and not at_week and short_left_h > 0.75 and (lag > 0 or (full_until_h or 0) > 0):
        return "short"
    return None


LATER = re.compile(r"Couldn't reset your [\w\s-]*limits?\b.*try again", re.I)


def below(screen):
    """What stands under the typed command. A reply that names the command again stays whole."""
    _, found, tail = screen.rpartition("❯ /limit-reset")
    return tail if found else screen.rsplit("/limit-reset", 1)[-1]


def kind_of(text):
    """'full' (refills the week), 'short' (five hours only), or None when the words say both or neither."""
    if FABLE.search(text):
        return None
    m = REFILL.search(text)
    limits = m[1] if m else ""
    refills_week = bool(WEEK.search(limits)
                        or re.search(r"\blimits\b", limits, re.I) and not FIVE.search(limits))
    still_weekly = STILL_WEEKLY.search(text)
    if refills_week:
        return None if still_weekly else "full"
    if re.search(r"\bfull reset\b", COUNT.sub(" ", text), re.I):
        # Called full without saying what it refills: any word of five hours beside that makes it neither.
        return None if still_weekly or FIVE.search(text) else "full"
    other_week = WEEK.search(WEEK_ASIDE.sub("", STILL_WEEKLY.sub("", text)))
    return "short" if (still_weekly or FIVE.search(limits or text)) and not other_week else None


def fits(line, wanted):
    """The chosen line itself must not name another kind of reset."""
    other = r"5-hour|five-hour|session|fable" if wanted == "full" else r"weekly|\bfull\b|fable"
    return not re.search(other, line, re.I)


def classify(screen, confirmed=False):
    """('offer', kind) | ('early'|'later'|'none'|'done'|'unsure'|'unknown', None) for the text under the command.
    `confirmed`: the confirming key has been sent, so this is the answer to it."""
    text = " ".join(below(screen).split())      # a wrapped sentence is still one sentence
    if UNSURE.search(text):
        return "unsure", None
    if LATER.search(text):
        return "later", None
    if OFFER.search(text) and "No, keep it" in text:
        if EARLY.search(text):
            return "early", None
        kind = kind_of(text)
        return ("offer", kind) if kind else ("unknown", None)
    if DONE.search(text) or confirmed and DONE_AFTER.search(text):
        return "done", None
    if NONE.search(text):
        return "none", None
    return "unknown", None


def signed_in_as(screen, account):
    """The /status panel names the account this session runs as. Nothing readable is a no.
    `account` is the email with "_" for "@", as the hosts report it."""
    text = screen.rsplit("/status", 1)[-1]
    found = re.findall(rf"\bEmail:\s*({EMAIL.pattern})", text) or EMAIL.findall(text)
    return bool(found) and all(e.replace("@", "_").lower() == account.lower() for e in found)


def plain(text):
    """The client draws a no-break space after its prompt mark; every check here is written with ordinary ones."""
    return "\n".join(l.rstrip() for l in text.replace("\xa0", " ").splitlines() if l.strip())


class Terminal:
    def __init__(self, argv, name="ygg-reset"):
        self.base = ["tmux", "-L", name]
        subprocess.run(self.base + ["kill-server"], capture_output=True)
        subprocess.run(self.base + ["new-session", "-d", "-s", "r", "-x", "150", "-y", "50", shlex.join(argv)],
                       check=True, timeout=20)

    def keys(self, *keys):
        subprocess.run(self.base + ["send-keys", "-t", "r", *keys], check=True, timeout=10)

    def type(self, text):
        self.keys("-l", text)

    def screen(self):
        r = subprocess.run(self.base + ["capture-pane", "-p", "-t", "r"], capture_output=True, text=True, timeout=10)
        return plain(r.stdout)

    def close(self):
        subprocess.run(self.base + ["kill-server"], capture_output=True)


def until(term, test, seconds, sleep=time.sleep):
    end = time.monotonic() + seconds
    while True:
        s = term.screen()
        if test(s) or time.monotonic() > end:
            return s
        sleep(1)


def ready(screen):
    """The input line is there and no notice is in front of it."""
    return "❯" in screen and "to confirm" not in screen and "shift+tab" in screen


def choose(term, wanted, sleep=time.sleep):
    """Move the pointer to the option that matches. False when no option does."""
    for _ in range(8):
        line = next((l for l in reversed(term.screen().splitlines()) if "❯" in l and "/limit-reset" not in l), "")
        if wanted.search(line):
            return True
        term.keys("Down")
        sleep(0.5)
    return False


def redeem(term, wanted, note, account, sleep=time.sleep, still_ours=lambda: True):
    """Returns 'done', 'spent-short' (the five-hour reset went although the full one was wanted), 'none',
    'later', 'early', 'declined', 'failed', 'unsure' or 'unknown'. `note(label, screen)` keeps the evidence."""
    # One or more notices may stand in front of the input line. Each is answered on purpose, never by default.
    for _ in range(4):
        s = until(term, lambda s: ready(s) or "to confirm" in s, 40, sleep)
        if ready(s):
            break
        note("notice", s)
        if "Trust this folder?" in s:        # our own empty directory; opens on "No, exit"
            if not choose(term, re.compile(r"Yes, I trust"), sleep):
                return "failed"
            term.keys("Enter")
        elif "utocompact" in s and choose(term, re.compile(r"❯\s*Keep"), sleep):
            term.keys("Enter")               # the owner's own limit stays
        else:
            term.keys("Escape")
        sleep(2)
    else:
        return "failed"
    note("opened", s)
    term.type("/status ")               # the space closes the suggestions, so no longer command is picked
    if "❯ /status" not in until(term, lambda s: "❯ /status" in s, 10, sleep):
        return "failed"
    sleep(1)
    term.keys("Enter")
    s = until(term, lambda s: EMAIL.search(s.rsplit("/status", 1)[-1]), 20, sleep)
    note("account", s)
    term.keys("Escape")
    if not signed_in_as(s, account):
        note("declined", "this session did not show that it runs as the wanted account")
        return "declined"
    if not ready(until(term, ready, 20, sleep)):
        return "failed"
    if not still_ours():
        return "declined"
    term.type("/limit-reset")
    if "❯ /limit-reset" not in until(term, lambda s: "❯ /limit-reset" in s, 10, sleep):
        return "failed"
    sleep(1)
    term.keys("Enter")
    s = until(term, lambda s: classify(s)[0] != "unknown" and "Checking for a reset" not in s, 30, sleep)
    note("asked", s)
    state, kind = classify(s)
    if state != "offer":
        # With no dialog, the client may reset the five hours on the command alone. Say which one went.
        if state == "done" and wanted == "full" and SHORT_DONE.search(" ".join(below(s).split())):
            return "spent-short"
        if state in ("unknown", "early"):
            term.keys("Escape")
        # 'unsure' closes an offer too. A full reset is only ever spent through its dialog, so it stays open.
        return "unknown" if state == "unsure" and wanted == "full" else state
    if wanted != kind:
        term.keys("Escape")
        return "declined"
    if not choose(term, YES, sleep):
        term.keys("Escape")
        return "unknown"
    # The screen may have been redrawn: judge the whole dialog and the chosen line once more, then confirm.
    s = term.screen()
    line = next((l for l in reversed(s.splitlines()) if "❯" in l and "/limit-reset" not in l), "")
    if classify(s) != ("offer", wanted) or not YES.search(line) or not fits(line, wanted) or not still_ours():
        note("changed", s)
        term.keys("Escape")
        return "declined"
    note("confirming", s)
    term.keys("Enter")
    s = until(term, lambda s: "No, keep it" not in s and classify(s, True)[0] in ("done", "none", "later", "unsure"),
              45, sleep)
    note("answered", s)
    state = classify(s, True)[0]
    text = " ".join(below(s).split())
    # The answer was sent, so anything unreadable counts as possibly spent.
    if state in ("none", "later") and NOTHING.search(text) and not DONE.search(text) and not UNSURE.search(text):
        return state
    return "done" if state == "done" else "unsure"
