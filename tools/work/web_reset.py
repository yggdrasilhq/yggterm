#!/usr/bin/env python3
"""Look at, or use, the free full usage reset on an account's own claude.ai usage page.

  web_reset.py --account SLUG --look   the state as JSON; presses nothing
  web_reset.py --account SLUG --use    one word: done, not-offered, not-at-limit, unsure, or unread

`unread` means the page could not be read or was not understood, and nothing was pressed. `unsure` means
the button was pressed and the page does not prove what came of it.

The page asks "are you sure" only while every limit is under half used. From there up, and always at a limit,
the first press spends the reset. So everything is checked before that press, and a dialog that opens anyway is
one this file does not know: the page is closed on it and it is never confirmed.

SLUG is the address with its @ written as _. The sign-in lives in the headless browser profile claude-usage-SLUG.
Making that sign-in is a person's or an agent's job, not this file's, and so is any check for being human.
"""
import argparse, fcntl, json, os, subprocess, sys, time
from pathlib import Path

URL = "https://claude.ai/settings/usage"
HOME = Path(os.environ.get("YGG_WORK_HOME", Path.home() / ".ygg/work"))
LIMITS = ("Current session", "This week")

# What the page says, as plain facts. The account comes from the page's own session.
FACTS = r"""(function(){
 var one=s=>document.querySelector(s), b=one('[data-testid="ce2-use"][data-type="full"]'), row=b&&b.closest('[role=group]');
 var pane=one('#resets')||one('[role=meter]'); pane=pane&&(pane.closest('[role=dialog]')||document.body);
 if(!window.__ygg){window.__ygg={};fetch('/api/account').then(r=>r.json()).then(j=>{window.__ygg.account=j.email_address||''}).catch(()=>{})}
 return {url:location.origin+location.pathname+location.hash, title:document.title, account:window.__ygg.account||null,
  meters:[...document.querySelectorAll('[role=meter]')].map(e=>[((document.getElementById(e.getAttribute('aria-labelledby'))||{}).innerText||'').split('\n')[0].trim(),
    parseFloat(e.getAttribute('aria-valuenow'))]),
  offer:b&&{label:((row&&row.querySelector('[data-testid="ce2-type"]'))||{}).innerText||'', button:b.innerText.trim(),
    expires:(((row&&row.querySelector('[data-testid="ce2-expires"]'))||{}).innerText||'').replace(/\s/g,' '),
    enabled:!b.disabled&&b.getAttribute('aria-disabled')!=='true', asks:b.getAttribute('aria-haspopup')==='dialog'},
  status:(one('[data-testid="ce2-status"]')||{dataset:{}}).dataset.state||null,
  dialogs:[...document.querySelectorAll('[role=dialog],[role=alertdialog]')].filter(d=>!d.querySelector('[role=meter]')&&d.getClientRects().length).map(d=>d.innerText.slice(0,1500)),
  fresh:!!pane&&/Last updated: (just now|less than a minute ago)/.test(pane.innerText), text:(pane||document.body).innerText.slice(0,6000)};
})()"""
TAG = "(function(){var b=document.querySelector('[data-testid=\"ce2-use\"][data-type=\"full\"]');" \
      "b.setAttribute('data-ygg','press');b.scrollIntoView({block:'center'});return true})()"


class Unread(Exception):
    """The page could not be read. Nothing was pressed."""


class Page:
    """One page in the headless browser; closed again on the way out."""
    def __init__(self, profile, url=URL):
        self.profile, self.url, self.id = profile, url, None

    def ctl(self, verb, *args, seconds=60):
        try:
            r = subprocess.run(["ychrome", "ctl", verb, *args], capture_output=True, text=True, timeout=seconds)
            return json.loads(r.stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "error": str(e)[:200]}

    def mine(self):
        return {p["page_id"] for p in self.ctl("pages").get("pages", []) if p["profile"] == self.profile}

    def __enter__(self):
        before = self.mine()
        r = self.ctl("open", "url=" + self.url, "profile=" + self.profile)
        # A slow first load answers with an error although the page is there.
        self.id = r.get("page_id") or next(iter(self.mine() - before), None)
        if not self.id:
            raise Unread("the browser opened no page: " + str(r.get("error")))
        return self

    def __exit__(self, *_):
        if self.id:
            self.ctl("close", "page_id=" + self.id)

    def js(self, code):
        r = self.ctl("eval", "page_id=" + self.id, "js=" + code)
        return r.get("value") if r.get("ok") else None

    def reload(self):
        self.ctl("goto", "page_id=" + self.id, "url=about:blank")
        self.ctl("goto", "page_id=" + self.id, "url=" + self.url)

    def click(self, selector):
        return self.ctl("input", "page_id=" + self.id, "events=" + json.dumps([{"type": "click", "selector": selector}]))


def limits(facts):
    return {name: used for name, used in facts["meters"] if name in LIMITS and isinstance(used, (int, float))}


def judge(facts, address):
    """(state, why) before anything is pressed: ready, not-offered, not-at-limit or unread."""
    if (facts["account"] or "").lower() != address.lower():
        return "unread", "another account is signed in"
    used = limits(facts)
    if len(used) != len(LIMITS) or not facts["fresh"]:
        return "unread", "no current reading of both limits on the page"
    if facts["dialogs"]:
        return "unread", "something is open in front of the page"
    if not facts["offer"]:
        return "not-offered", "the page lists no full reset"
    if not facts["offer"]["enabled"]:
        return "not-offered", "the page shows the reset but does not let it be used now"
    if max(used.values()) < 100:
        return "not-at-limit", ", ".join(f"{k} {v:g}%" for k, v in used.items())
    if facts["offer"]["asks"] or facts["offer"]["button"] != "Reset for free":
        return "unread", "at a limit, and the button is not the one known"
    return "ready", "at a limit: " + ", ".join(k for k, v in used.items() if v >= 100)


def settled(before, after, address):
    """What a freshly loaded page proves after the press."""
    was, now = limits(before), limits(after)
    if (after["account"] or "").lower() != address.lower() or not after["fresh"] or len(now) != len(LIMITS):
        return "unsure", "the page could not be read again"
    cleared = all(now[k] < 100 for k, v in was.items() if v >= 100)
    if cleared and after["offer"] != before["offer"]:
        return "done", ", ".join(f"{k} {was[k]:g}% to {now[k]:g}%" for k in LIMITS)
    return "unsure", "the limit is still full" if not cleared else "the limit is clear but the reset is still offered"


def load(page, seconds, sleep=time.sleep):
    """Facts once the page has settled. A browser check that clears by itself is waited for, never answered."""
    end, last, read = time.monotonic() + seconds, None, None
    while True:
        f = page.js(FACTS)
        if f:
            last = f
            if "/login" in f["url"]:
                raise Unread("signed out")
            if f["account"] is not None and f["fresh"] and len(limits(f)) == len(LIMITS):
                # The resets are read separately from the limits, and have no section when there are none.
                read = read or time.monotonic()
                if f["status"] or time.monotonic() - read > 20:
                    sleep(2)
                    return page.js(FACTS) or f
        if time.monotonic() > end:
            if last and last["title"].startswith("Just a moment"):
                raise Unread("the site is checking for a human and did not finish by itself")
            if last and last["account"] is not None and limits(last):
                return last                  # an old reading, or half of one: judge() says so
            raise Unread("the usage page did not load")
        sleep(2)


def use(page, address, note, still_ours=lambda: True, seconds=240, sleep=time.sleep):
    """(outcome, why). `note(label, facts)` keeps the evidence, and is called before the press.
    `still_ours` is the caller's own last word, asked just before the page is looked at for the last time."""
    before = load(page, seconds, sleep)
    note("opened", before)
    state, why = judge(before, address)
    if state != "ready":
        return state, why
    if not still_ours():
        return "unread", "the caller no longer wants it"
    if page.js(TAG) is not True:
        return "unread", "the button went away"
    sleep(1)
    now = page.js(FACTS)                     # the last look: a full limit, read by the page within the last minute
    if not now or judge(now, address)[0] != "ready" or now["offer"] != before["offer"]:
        return "unread", "the page changed before the press"
    note("pressing", now)
    answer = page.click('[data-ygg="press"]')
    note("pressed", answer)
    if answer.get("dispatched") == 0:
        return "unread", "the button could not be found to press"
    end = time.monotonic() + 45              # the page itself gives its request 35 seconds
    while time.monotonic() < end:
        sleep(2)
        f = page.js(FACTS)
        if not f:
            continue
        if f["dialogs"]:
            note("dialog", f)
            return "unsure", "the page asked something unknown; it was closed unanswered"
        if f["offer"] != before["offer"] and (not f["offer"] or f["offer"]["enabled"]) or f["status"] not in (None, before["status"]):
            break
    note("answered", f or {})
    result = "unsure", "the page could not be read again"
    for _ in range(2):
        page.reload()
        try:
            after = load(page, 60, sleep)
        except Unread:
            continue
        note("reloaded", after)
        result = settled(before, after, address)
        if result[0] == "done":
            break
        sleep(5)
    return result


def run(account, spend, still_ours=lambda: True):
    """(outcome, why, facts, evidence file) for one account. `spend` uses the reset; without it, nothing is pressed."""
    address = "@".join(account.rsplit("_", 1))
    (HOME / "logs").mkdir(parents=True, exist_ok=True)
    log = HOME / "logs" / f"web-reset-{account}-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    seen, facts = set(), None

    def note(label, facts):
        seen.add(label)
        with open(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
            facts = dict(facts)
            text = facts.pop("text", "")
            f.write(f"=== {time.strftime('%H:%M:%S')} {label}\n{json.dumps(facts, ensure_ascii=False)}\n{text}\n")
            f.flush(); os.fsync(f.fileno())

    with open(HOME / "logs" / f".web-reset-{account}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with Page("claude-usage-" + account) as page:
                if spend:
                    outcome, why = use(page, address, note, still_ours)
                else:
                    facts = load(page, 240)
                    note("looked", facts)
                    outcome, why = judge(facts, address)
        except BlockingIOError:
            outcome, why = "unread", "another run has this account open"
        except Exception as e:               # a fault here must not hide a press that was sent
            outcome = "unsure" if "pressing" in seen else "unread"
            why = str(e) if isinstance(e, Unread) else f"{type(e).__name__}: {e}"
    note("result", {"outcome": outcome, "why": why})
    return outcome, why, facts, log


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account", required=True, metavar="SLUG")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--look", action="store_true")
    mode.add_argument("--use", action="store_true")
    args = ap.parse_args(argv)
    outcome, why, facts, log = run(args.account, args.use)
    if args.use:
        print(why, file=sys.stderr)
        print(outcome)
    else:
        print(json.dumps({"account": args.account, "state": outcome, "why": why, "limits": limits(facts) if facts else None,
                          "offer": facts and facts["offer"], "evidence": str(log)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
