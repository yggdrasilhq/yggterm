"""The usage page's reset, tried on a saved copy of the page. The browser half runs with YGG_BROWSER=1.

YGG_USAGE_PAGE may name another saved copy (the whole settings dialog) to run the browser half on.
"""
import copy, http.server, json, os, re, sys, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import web_reset as r

ME = "someone@example.org"
OFFER = {"label": "Full reset", "button": "Reset for free", "expires": "Expires Mar 4, 9:00 AM UTC",
         "enabled": True, "asks": False}


def facts(session=100, week=40, offer=OFFER, **kw):
    return {"url": "https://claude.ai/new#settings/usage", "title": "Claude", "account": ME,
            "meters": [["Current session", session], ["This week", week], ["Credit", 100]],
            "offer": copy.deepcopy(offer), "status": "idle", "dialogs": [], "fresh": True, "text": "", **kw}


class Fake:
    """A page that reads `first` until it is pressed, then `then`, and `later` once loaded again."""
    def __init__(self, first, then=None, later=None, answer=None):
        self.first, self.then, self.later = first, then or first, later or then or first
        self.answer, self.pressed, self.loads = answer or {"ok": True, "dispatched": 3}, 0, 0

    def js(self, code):
        if code == r.TAG:
            return True
        return copy.deepcopy(self.later if self.loads else self.then if self.pressed else self.first)

    def click(self, selector):
        self.pressed += 1
        return self.answer

    def reload(self):
        self.loads += 1


def used(page, **kw):
    notes, clock = [], [0]
    with mock.patch.object(r.time, "monotonic", lambda: clock[0]):
        return r.use(page, ME, lambda label, f: notes.append(label), seconds=0,
                     sleep=lambda s: clock.__setitem__(0, clock[0] + s), **kw)[0], notes


class Judgement(unittest.TestCase):
    def test_only_a_full_limit_on_the_page_is_ready(self):
        self.assertEqual(r.judge(facts(), ME)[0], "ready")
        self.assertEqual(r.judge(facts(3, 100), ME)[0], "ready")
        self.assertEqual(r.judge(facts(99.9, 99), ME)[0], "not-at-limit")     # a full credit bar is not a limit

    def test_nothing_is_pressed_unless_everything_is_as_known(self):
        off, asks, other = dict(OFFER, enabled=False), dict(OFFER, asks=True), dict(OFFER, button="Buy a reset")
        for f, want in ((facts(offer=None), "not-offered"), (facts(offer=off), "not-offered"), (facts(81), "not-at-limit"),
                        (facts(offer=asks), "unread"), (facts(offer=other), "unread"), (facts(account="x@example.org"), "unread"),
                        (facts(fresh=False), "unread"), (facts(dialogs=["News"]), "unread"),
                        (facts(meters=[["Current session", 100]]), "unread")):
            page = Fake(f)
            self.assertEqual((used(page)[0], page.pressed), (want, 0))

    def test_done_needs_a_new_reading_with_the_limit_clear_and_the_reset_gone(self):
        page = Fake(facts(), facts(100, 40, None), facts(0, 0, None))
        self.assertEqual((used(page)[0], page.pressed, page.loads), ("done", 1, 1))
        for later in (facts(100, 40, None), facts(0, 40), facts(0, 0, None, account="x@example.org")):
            page = Fake(facts(), facts(status="failed"), later)
            self.assertEqual((used(page)[0], page.pressed), ("unsure", 1))

    def test_an_unknown_dialog_is_left_alone(self):
        page = Fake(facts(), facts(dialogs=["Use it early?"]))
        outcome, notes = used(page)
        self.assertEqual((outcome, page.pressed, notes[-1]), ("unsure", 1, "dialog"))

    def test_a_press_that_found_nothing_spent_nothing(self):
        page = Fake(facts(), answer={"ok": False, "dispatched": 0})
        self.assertEqual(used(page)[0], "unread")
        page = Fake(facts(), answer={"ok": False, "error": "timed out"})
        self.assertEqual(used(page)[0], "unsure")

    def test_the_last_look_must_itself_read_a_full_limit(self):
        for last in (facts(0), facts(99), facts(fresh=False), facts(meters=[]), facts(account="x@example.org"), None):
            page = Fake(facts()); reads = [facts(), facts(), last]
            page.js = lambda code: True if code == r.TAG else reads.pop(0)
            self.assertEqual((used(page)[0], page.pressed), ("unread", 0))

    def test_the_caller_has_the_last_word(self):
        page = Fake(facts())
        self.assertEqual((used(page, still_ours=lambda: False)[0], page.pressed), ("unread", 0))
        asked, page = [], Fake(facts(81))    # and is not asked when the page already says no
        self.assertEqual((used(page, still_ours=lambda: asked.append(1))[0], asked), ("not-at-limit", []))


class Whole(unittest.TestCase):
    """run(): the outcome when something breaks, by whether the press had been sent."""
    def run_with(self, page):
        class Opened:
            def __init__(self, profile): self.profile = profile
            def __enter__(self): return page
            def __exit__(self, *a): pass
        with tempfile.TemporaryDirectory() as d, mock.patch.object(r, "HOME", Path(d)), mock.patch.object(r, "Page", Opened), \
                mock.patch.object(r.time, "sleep", lambda s: None):
            outcome, why, _, log = r.run("someone_example.org", True)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            return outcome

    def test_a_fault_is_unread_before_the_press_and_unsure_after(self):
        page = Fake(facts()); page.click = lambda s: 1 / 0
        self.assertEqual(self.run_with(page), "unsure")
        page = Fake(facts()); page.js = lambda c: 1 / 0
        self.assertEqual(self.run_with(page), "unread")
        self.assertEqual(self.run_with(Fake(facts(url="https://claude.ai/login"))), "unread")


PRESS = """<script>document.querySelector('[data-testid=ce2-use]').addEventListener('click',e=>{
 if(!e.isTrusted)return;fetch('/pressed',{method:'POST'}).then(()=>{%s})})</script>"""


@unittest.skipUnless(os.environ.get("YGG_BROWSER"), "needs the headless browser")
class InTheBrowser(unittest.TestCase):
    PAGE = Path(os.environ.get("YGG_USAGE_PAGE") or Path(__file__).parent / "fixtures/usage_page.html").read_text()

    def run_page(self, session, after, script="", offer=True):
        """The saved page at `session` percent, and at `after` = (session percent, offered) once pressed."""
        state = {"now": (session, offer), "presses": 0}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, body, kind):
                self.send_response(200); self.send_header("Content-Type", kind); self.end_headers(); self.wfile.write(body.encode())

            def do_GET(self):
                if self.path == "/api/account":
                    return self.reply(json.dumps({"email_address": ME}), "application/json")
                percent, offered = state["now"]
                html = re.sub(r'aria-valuenow="[\d.]+"', f'aria-valuenow="{percent}"', outer.PAGE, count=1)
                html = re.sub(r"Last updated: [^<]*", "Last updated: just now", html)
                if not offered:
                    html = re.sub(r'<div id="resets-full".*?(?=<div role="status")', "", html, flags=re.S)
                self.reply("<!doctype html><meta charset=utf-8><title>Claude</title>" + html + (PRESS % script if offered else ""), "text/html")

            def do_POST(self):
                state["presses"] += 1; state["now"] = after
                self.reply("{}", "application/json")

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        with r.Page("agent-web-reset-test", f"http://127.0.0.1:{server.server_port}/settings/usage") as page:
            outcome = r.use(page, ME, lambda *a: None, seconds=30)
        return outcome[0], state["presses"]

    def test_done(self):
        gone = "document.querySelector('#resets-full').remove()"
        self.assertEqual(self.run_page(100, (0, False), gone), ("done", 1))

    def test_not_at_a_limit(self):
        self.assertEqual(self.run_page(81, (0, False)), ("not-at-limit", 0))

    def test_not_offered(self):
        self.assertEqual(self.run_page(100, (0, False), offer=False), ("not-offered", 0))

    def test_a_dialog_is_never_confirmed(self):
        opens = """document.body.insertAdjacentHTML('beforeend','<div role=alertdialog style="position:fixed;top:9px">Use it early?<button>Reset for free</button></div>')"""
        self.assertEqual(self.run_page(100, (100, True), opens), ("unsure", 1))

    def test_a_refusal_is_not_called_done(self):
        fails = "document.querySelector('[data-testid=ce2-status]').dataset.state='failed'"
        self.assertEqual(self.run_page(100, (100, True), fails), ("unsure", 1))


if __name__ == "__main__":
    unittest.main()
