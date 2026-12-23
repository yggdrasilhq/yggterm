import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ygg_reset as r

HEAD = "Claude Code\n❯ /limit-reset\n"
FULL = ("Use a reset?\nRefills your 5-hour and weekly limits now   your weekly reset day stays Sun\n"
        "{a} No, keep it\n{b} Yes, use my reset\n")


STATUS = ("❯ /status\n  Settings  Status   Config   Usage\n  Login method: Claude Pro account\n"
          "  Organization: one@example.test's Organization\n  Email: one@example.test\n  Esc to cancel")
MINE = "one_example.test"


class Screen:
    """`sent` holds what followed the account question; that question and its answer are in `asked_who`."""

    def __init__(self, first, after="Limits reset   your weekly reset day stays Sun", status=STATUS):
        self.first, self.after, self.sent, self.down, self.state = first, after, [], 0, "idle"
        self.status, self.asked_who = status, []

    def keys(self, *k):
        if self.state.startswith("status"):
            self.asked_who += k
            self.state = {("status-typed", ("Enter",)): "status", ("status", ("Escape",)): "idle"}[self.state, k]
            return
        self.sent += k
        if k == ("Enter",):
            self.state = {"typed": "asked", "asked": "answered"}[self.state]
        if k == ("Down",):
            self.down += 1

    def type(self, t):
        if t.startswith("/status"):
            self.state = "status-typed"; self.asked_who.append(t)
        else:
            self.state = "typed"; self.sent.append(t)

    def screen(self):
        if self.state == "status-typed":
            return "❯ /status\n auto mode on (shift+tab to cycle)"
        if self.state == "status":
            return self.status
        if self.state in ("idle", "typed"):
            return ("❯ /limit-reset" if self.state == "typed" else "❯ ") + "\n auto mode on (shift+tab to cycle)"
        if self.state == "answered":
            return HEAD + self.after
        return HEAD + self.first.format(a=" " if self.down else "❯", b="❯" if self.down else " ")


def quick(redeem, *args, **kw):
    """Run it on a clock that only sleeping moves, so a wait for something that never shows costs nothing."""
    now = [0.0]
    def sleep(seconds):
        now[0] += seconds
    with mock.patch.object(r.time, "monotonic", lambda: now[0]):
        return redeem(*args, sleep=sleep, **kw)


def go(screen, wanted, **kw):
    return quick(r.redeem, screen, wanted, lambda *a: None, MINE, **kw)


def dialog(title, body, yes="Yes, use my reset"):
    return f"{title}\n{body}\n{{a}} No, keep it\n{{b}} {yes}\n"


def shown(text):
    return r.classify(HEAD + text.format(a="❯", b=" "))


class Redeem(unittest.TestCase):
    def test_moves_to_yes_before_confirming(self):
        s = Screen(FULL)
        self.assertEqual(go(s, "full"), "done")
        self.assertEqual(s.sent, ["/limit-reset", "Enter", "Down", "Enter"])

    def test_a_full_reset_is_not_spent_when_only_the_short_one_was_wanted(self):
        s = Screen(FULL)
        self.assertEqual(go(s, "short"), "declined")
        self.assertEqual(s.sent[-1], "Escape")

    def test_the_real_unavailable_answer(self):
        self.assertEqual(go(Screen("  ⎿  A 5-hour limit reset isn't available right now."), "short"), "none")

    def test_the_real_try_again_answer(self):
        self.assertEqual(go(Screen("  ⎿  Couldn't reset your session limit right now · try again in a moment"), "short"), "later")

    def test_an_unreadable_answer_after_confirming_counts_as_maybe_spent(self):
        self.assertEqual(go(Screen(FULL, "Couldn't confirm the reset went through"), "full"), "unsure")

    def test_a_short_reset_is_not_taken_when_the_full_one_was_wanted(self):
        s = Screen("Reset now?\nstill counts toward your weekly limit\n{a} No, keep it\n{b} Yes, use my reset")
        self.assertEqual(go(s, "full"), "declined")

    def test_the_client_saying_allowance_is_left_ends_it(self):
        s = Screen("You still have 40% of your weekly limit left. Use your reset anyway?\n" + FULL)
        self.assertEqual(go(s, "full"), "early")
        self.assertEqual(s.sent[-1], "Escape")

    def test_a_dialog_that_changes_under_the_pointer_is_not_confirmed(self):
        s = Screen(FULL); s.first = FULL
        real = s.screen
        s.screen = lambda: real().replace("Yes, use my reset", "Yes, reset my settings") if s.down else real()
        self.assertIn(go(s, "full"), ("unknown", "declined"))
        self.assertEqual(s.sent.count("Enter"), 1)

    def test_an_account_that_moved_is_not_confirmed(self):
        s = Screen(FULL)
        self.assertEqual(go(s, "full", still_ours=lambda: False), "declined")
        self.assertEqual(s.sent, [])        # not even the command, which can act on its own

    def test_a_strange_menu_is_left(self):
        s = Screen("Use a reset?\n{a} No, keep it\n{b} Something else\n Yes, use my reset")
        self.assertEqual(go(s, "full"), "unknown")
        self.assertEqual(s.sent.count("Enter"), 1)


class Kind(unittest.TestCase):
    """A dialog is for one kind only when its own words say so."""

    def refused(self, text, wanted):
        s = Screen(text)
        self.assertIn(go(s, wanted), ("declined", "unknown"))
        self.assertEqual((s.sent[:2], s.sent[-1], s.sent.count("Enter")), (["/limit-reset", "Enter"], "Escape", 1))

    def test_five_hours_beside_the_weekly_reset_day_is_not_the_full_reset(self):
        d = dialog("Use a reset?", "Resets your 5-hour limit. Your weekly reset day stays Sun.", "Yes, use my 5-hour reset")
        self.assertEqual(shown(d), ("offer", "short"))
        self.refused(d, "full")

    def test_a_five_hour_reset_without_weekly_words_is_not_the_full_one(self):
        d = dialog("Use your 5-hour reset?", "Clears your current session quota.", "Yes, use my 5-hour reset")
        self.assertEqual(shown(d), ("offer", "short"))
        self.refused(d, "full")

    def test_a_dialog_naming_both_limits_loosely_is_neither(self):
        d = dialog("Use a reset?", "Refills your 5-hour limit now and your weekly limit too.")
        self.assertEqual(shown(d), ("unknown", None))
        self.refused(d, "short")
        self.refused(d, "full")

    def test_a_dialog_with_no_word_for_its_kind_is_neither(self):
        d = dialog("Use a reset?", "Your weekly reset day stays Sun.")
        self.refused(d, "full")
        self.refused(d, "short")

    def test_weak_or_other_words_for_the_week_do_not_make_it_the_short_one(self):
        for body in ("Clears your 5-hour and 7-day usage.", "Keeps your session going."):
            self.refused(dialog("Use a reset?", body), "short")

    def test_one_models_reset_is_neither(self):
        d = dialog("Use a Fable reset?", "Refills your limits now · returns what Fable used to your weekly limit",
                   "Yes, use my Fable reset")
        self.refused(d, "full")
        self.refused(d, "short")

    def test_the_clients_own_templates(self):
        for limits, kind in (("5-hour and weekly limits", "full"), ("weekly limit", "full"), ("limits", "full"),
                             ("session and weekly limits", "full"), ("5-hour limit", "short")):
            d = dialog("Use a reset?", f"Refills your {limits} now · your weekly reset day stays Sun · 1 reset left")
            self.assertEqual(shown(d), ("offer", kind), limits)

    def test_a_wrapped_sentence_still_counts(self):
        d = dialog("Use a reset?", "Refills your 5-hour and\nweekly limits now · your weekly reset day\nstays Sun")
        self.assertEqual(shown(d), ("offer", "full"))

    def test_a_count_of_full_resets_does_not_make_a_dialog_the_full_one(self):
        for count in ("1 full reset left", "2 full resets remaining", "1 reset left"):
            d = dialog("Use a reset?", f"Resets your 5-hour limit. {count}.")
            self.assertEqual(shown(d), ("offer", "short"), count)
            self.refused(d, "full")
            self.refused(dialog("Use a reset?", f"Clears your current session quota. {count}."), "full")

    def test_a_dialog_called_full_that_speaks_of_five_hours_is_neither(self):
        for body in ("Resets your 5-hour limit.", "Refills your 5-hour limit now"):
            d = dialog("Use a full reset?", body)
            self.assertEqual(shown(d), ("unknown", None), body)
            self.refused(d, "full")
            self.refused(d, "short")

    def test_a_dialog_may_be_called_full_in_so_many_words(self):
        self.assertEqual(shown(dialog("Use a full reset?", "1 full reset left · use by Dec 25")), ("offer", "full"))

    def test_the_chosen_line_must_name_the_wanted_kind(self):
        both = "Refills your 5-hour and weekly limits now · your weekly reset day stays Sun"
        self.refused(dialog("Use a reset?", both, "Yes, use my 5-hour reset"), "full")
        short = "still counts toward your weekly limit"
        self.refused(dialog("Reset now?", short, "Yes, use my weekly reset"), "short")
        self.refused(dialog("Reset now?", short, "Yes, use my full reset"), "short")


class Left(unittest.TestCase):
    def test_every_way_of_saying_allowance_is_left(self):
        for words in ("You have 40% of your weekly limit remaining. Use this reset?", "You still have usage left.",
                      "You haven't reached a limit yet — use your reset anyway?", "You have not hit your limit.",
                      "You are below your weekly limit.", "Weekly limit: 12 percent unused",
                      "Remaining this week: 40%", "You have weekly usage remaining.",
                      "Remaining: 40.5%", "You have 40.5% remaining", "Weekly limit: 0.5 percent unused",
                      "Weekly usage, 59.5 of 100, is left."):
            s = Screen(words + "\n" + FULL)
            self.assertEqual(go(s, "full"), "early", words)
            self.assertEqual(s.sent[-1], "Escape")

    def test_a_count_of_resets_is_not_allowance(self):
        for words in ("1 reset left · use by Dec 25", "Your limits are used up. 1 full reset left", "2 resets remaining"):
            self.assertEqual(shown(words + "\n" + FULL), ("offer", "full"), words)


class Replies(unittest.TestCase):
    def test_a_success_that_also_says_nothing_was_used_is_a_success(self):
        reply = "Limits reset   nothing was used from your weekly reset"
        self.assertEqual(go(Screen(FULL, reply), "full"), "done")

    def test_old_words_above_the_command_do_not_reopen_an_unread_answer(self):
        s = Screen(FULL, "Couldn't check for a reset right now · try again in a moment")
        real = s.screen
        s.screen = lambda: ("earlier: nothing was used\n" if s.state == "answered" else "") + real()
        self.assertEqual(go(s, "full"), "unsure")

    def test_the_client_saying_nothing_was_used_leaves_the_reset_open(self):
        for reply, out in (("Your limit had already reset on its own · nothing was used", "none"),
                           ("A different reset is on offer now · nothing was used · run /limit-reset to see it", "unsure"),
                           ("Couldn't reset your limits · nothing was used · try again in a moment", "later"),
                           ("Your reset only works at a usage limit, and you're not at one now · nothing was used", "none")):
            got = go(Screen(FULL, reply), "full")
            if "run /limit-reset" in reply:
                self.assertNotEqual(got, "done", reply)     # a reply naming the command again is read whole
            else:
                self.assertEqual(got, out, reply)

    def test_unavailable_and_already_used_are_not_successes(self):
        for reply in ("A 5-hour limit reset isn't available right now.",
                      "Weekly reset used · available again Sun 9am"):
            self.assertEqual(go(Screen("  ⎿  " + reply), "full"), "none", reply)

    def test_an_answer_that_points_at_the_usage_page_is_none(self):
        """The caller asks the usage page only after a plain 'none'."""
        reply = "Claude Code can't reset your weekly limit · any resets you have are at https://claude.ai/settings/usage"
        for wanted in ("full", "short"):
            self.assertEqual(go(Screen("  ⎿  " + reply), wanted), "none")

    def test_five_hours_reset_on_the_command_alone_is_not_the_full_reset(self):
        reply = "  ⎿  5-hour limit reset · next reset available Sun · your weekly limit still applies"
        self.assertEqual(go(Screen(reply), "full"), "spent-short")
        self.assertEqual(go(Screen(reply), "short"), "done")


# What client 2.1.356 can print under the command, read from its binary, with the blanks filled in.
REFUSALS = (
    "A 5-hour limit reset isn't available right now.",
    "Couldn't reset your 5-hour limit with this login · run /login, then try again",
    "Couldn't reset your 5-hour limit right now · try again in a moment",
    "Couldn't reset your limits with this login · run /login, then try again",
    "Couldn't reset your limits · nothing was used · try again in a moment",
    "Couldn't check for a reset right now · try again in a moment",
    "Your 5-hour limit is already being reset · one moment",
    "Your limits are already being reset · one moment",
    "No reset to use",
    "This limit may have lifted already · checking your limits now · run /limit-reset",
    "Your limits are clear",
    "no Fable usage this week to give back",
    "You have a reset saved for when you reach a usage limit · run /limit-reset again to use one",
    "A different reset is on offer now · nothing was used · run /limit-reset",
    "Your reset only works at a usage limit, and you're not at one now · nothing was used",
    "Your limit had already reset on its own · nothing was used",
    "This reset isn't available any more · nothing was used",
    "Your weekly reset is no longer on offer · nothing was used",
    "Your reset can't be used for this limit right now",
    "Your reset can't be used right now",
    "None of your resets refill your Opus limit",
    "That reset was already used · nothing changed just now · 1 reset left",
    "Another reset was just started on your account · checking your limits now · if you're still at the limit in a minute, try again",
    "Another reset was just started on your account · this one wasn't used · try again in a minute",
    "you're not at a usage limit right now",
    "Weekly reset used · available again Sun 9am",
    "Weekly reset kept · run /limit-reset at a limit to use it · use by Dec 25",
    "Resets kept · run /limit-reset when you want one · first expires Dec 25",
    "Reset your 5-hour limit now and keep working; once a week, still counts toward your weekly limit",
    "Your earlier reset went through after all · checking your limits now",
    "Fable reset used · what Fable used is back in your weekly limit",
    "Usage limit reset · Claude is continuing your task",
)
# These say an earlier try may have gone through. Nobody can tell which, so they are never a success.
DOUBTS = (
    "Your earlier reset may still be going through · checking your limits now · try again in a minute if they aren't refilled",
    "This reset isn't available any more · your earlier try may have gone through · checking your limits now",
    "Still couldn't confirm your reset · nothing more was used · if your limits aren't refilled in a few minutes, contact support",
    "Couldn't confirm the reset went through · if you're still at the limit in a moment, try again",
    "Couldn't confirm the reset went through · check /usage in a moment · if your limits weren't refilled, run /limit-reset again",
)
# Refusals the client is not known to print, which a looser reading took for successes.
LOOSE = (
    "No reset to use · your weekly limit resets Sun",
    "Couldn't check for a reset right now · your weekly limit resets Sun",
    "Your 5-hour limit resets in 2h",
    "Your limit reset is unavailable",
    "Your limit reset only works at a usage limit, and you're not at one now · nothing was used",
)
SUCCESSES = (
    "Limits reset · your weekly reset day stays Sun · 0 resets left",
    "Weekly limits reset · your weekly reset day stays Sun · 1 reset left",
    "Reset used · 1 reset left",
    "Weekly reset used · you're still at your 5-hour limit until 3pm · 0 resets left",
    "Full reset used · you're still at your Opus limit until Sun · 1 reset left",
)


class Strings(unittest.TestCase):
    def test_no_refusal_is_ever_recorded_as_spent(self):
        for wanted in ("full", "short"):
            for reply in REFUSALS + LOOSE:
                got = go(Screen("  ⎿  " + reply), wanted)
                self.assertIn(got, ("none", "later", "unknown"), (wanted, reply))

    def test_a_doubt_before_confirming_does_not_close_the_full_reset(self):
        for reply in DOUBTS:
            self.assertEqual(go(Screen("  ⎿  " + reply), "full"), "unknown", reply)
            self.assertEqual(go(Screen("  ⎿  " + reply), "short"), "unsure", reply)   # the command alone may have acted

    def test_a_doubt_after_confirming_counts_as_maybe_spent(self):
        for reply in DOUBTS:
            self.assertEqual(go(Screen(FULL, "  ⎿  " + reply), "full"), "unsure", reply)

    def test_the_clients_success_titles(self):
        for reply in SUCCESSES:
            self.assertEqual(go(Screen("  ⎿  " + reply), "full"), "done", reply)
            self.assertEqual(go(Screen(FULL, "  ⎿  " + reply), "full"), "done", reply)

    def test_an_earlier_try_going_through_is_a_success_only_after_confirming(self):
        for reply in ("Your earlier reset went through after all · checking your limits now", "Your limits are clear"):
            self.assertEqual(go(Screen("  ⎿  " + reply), "full"), "unknown", reply)
            self.assertEqual(go(Screen(FULL, "  ⎿  " + reply), "full"), "done", reply)


class Account(unittest.TestCase):
    def test_the_prompt_is_recognised_with_the_no_break_space_the_client_draws(self):
        self.assertEqual(r.plain("  a  \n\n\u276f\u00a0/status  "), "  a\n\u276f /status")

    def refused(self, status):
        s = Screen(FULL, status=status)
        self.assertEqual(go(s, "full"), "declined")
        self.assertEqual(s.sent, [])                    # the reset command is never typed
        self.assertEqual(s.asked_who[-1], "Escape")

    def test_another_account_in_the_session(self):
        self.refused(STATUS.replace("one@example.test", "other@example.com"))

    def test_an_account_that_cannot_be_read(self):
        self.refused("❯ /status\n  Settings  Status\n  Login method: API key\n  Esc to cancel")

    def test_a_second_address_does_not_hide_behind_the_wanted_one(self):
        self.refused("❯ /status\n  one@example.test\n  Organization: other@example.com's Organization")

    def test_the_email_line_decides_when_there_is_one(self):
        s = Screen(FULL, status=STATUS + "\n  MCP: owner@example.org")
        self.assertEqual(go(s, "full"), "done")
        self.assertEqual(s.asked_who, ["/status ", "Enter", "Escape"])


class Trust(unittest.TestCase):
    def test_the_folder_question_opens_on_exit_so_yes_is_chosen_first(self):
        s = Screen(FULL)
        asked, plain_screen, plain_keys = {"open": True, "yes": False}, s.screen, s.keys
        def screen():
            if asked["open"]:
                return "Trust this folder?\n%s No, exit\n%s Yes, I trust this folder\n enter to confirm" % ((" ", "❯") if asked["yes"] else ("❯", " "))
            return plain_screen()
        def keys(*k):
            if not asked["open"]:
                return plain_keys(*k)
            if k == ("Down",):
                asked["yes"] = True
            if k == ("Enter",):
                assert asked["yes"], "confirmed the exit"
                asked["open"] = False
        s.screen, s.keys = screen, keys
        self.assertEqual(go(s, "full"), "done")


class Notice(unittest.TestCase):
    def test_the_compaction_notice_keeps_the_owners_limit(self):
        s = Screen(FULL); real, keys = s.screen, s.keys
        st = {"open": True, "at": 0, "took": None}
        opts = ["Apply (all models)", "Apply (Haiku 5.5 only)", "Keep 500k"]
        def screen():
            if not st["open"]:
                return real()
            return "Autocompact now defaults to 400k tokens\n" + "\n".join(("❯ " if i == st["at"] else "  ") + o for i, o in enumerate(opts)) + "\nenter to confirm"
        def press(*k):
            if not st["open"]:
                return keys(*k)
            if k == ("Down",): st["at"] += 1
            if k == ("Enter",): st.update(open=False, took=opts[st["at"]])
        s.screen, s.keys = screen, press
        self.assertEqual(go(s, "full"), "done")
        self.assertEqual(st["took"], "Keep 500k")


class Worth(unittest.TestCase):
    def test_never_while_allowance_is_left(self):
        self.assertIsNone(r.worth(60, 80, 100, 3, 40, 5))
        self.assertIsNone(r.worth(99, 99, 100, 3, 40, 5))

    def test_full_at_the_weekly_limit_unless_the_week_is_about_to_turn(self):
        self.assertEqual(r.worth(50, 100, 60, 3, 40, -30), "full")
        self.assertIsNone(r.worth(50, 100, 2, 3, 40, -30))
        self.assertIsNone(r.worth(50, 100, 60, 3, None, -30))

    def test_five_hour_limit_uses_the_weekly_token_and_saves_the_full_one(self):
        self.assertEqual(r.worth(100, 40, 60, 3, 40, 10), "short")
        self.assertIsNone(r.worth(100, 40, 60, 3, None, -10))
        # With a full reset waiting to expire, the week is meant to be emptied, so the pace does not matter.
        self.assertEqual(r.worth(100, 67, 55, 4, 60, -1), "short")

    def test_use_it_or_lose_it_near_the_deadline(self):
        self.assertEqual(r.worth(100, 40, 60, 3, 5, 10), "full")
        self.assertNotEqual(r.worth(100, 40, 60, 3, 30, 10), "full")
        self.assertEqual(r.worth(96, 40, 60, 3, 5, 10, refused=True), "full")
        self.assertIsNone(r.worth(70, 40, 60, 3, 5, 10))

    def test_five_hours_about_to_turn_are_waited_out_when_there_is_time(self):
        self.assertIsNone(r.worth(100, 40, 60, 0.1, 20, 10))
        self.assertEqual(r.worth(100, 40, 60, 0.5, 20, 10), "full")
        self.assertEqual(r.worth(100, 40, 60, 0.1, 5, 10), "full")      # no time for another limit after it
        self.assertEqual(r.worth(100, 100, 60, 0.1, 20, 10), "full")    # the week is what is spent


if __name__ == "__main__":
    unittest.main()
