"""
Tests for the LangGraph briefing. No API key, no Telegram bot and no network needed:
Claude and Telegram are swapped for fakes, and the log and the SQLite checkpoint file go
to a temporary folder. The tests expect the full-day data file in data/.

Run from the project folder:
    .venv-langgraph\\Scripts\\python -m unittest discover -s langgraph_briefing -v
"""

import argparse
import contextlib
import csv
import io
import os
import tempfile
import unittest
import urllib.error
from datetime import timedelta
from pathlib import Path
from unittest import mock

from langgraph.types import Command

import briefing_graph as bg

FULL_DAY = bg.DATA_FILE


# A correct briefing for the 11:00 interval, and one with a wrong gap (7.1 instead of 8.3).
GOOD = ("Staffing briefing 2026-11-23: 1 interval short.\n"
        "11:00 - 8.3 agents short (adherence and volume): "
        "Suggest moving agents from offline work to the phones.")
WRONG = GOOD.replace("8.3", "7.1")


class FakeClaude:
    """Stands in for ask_claude(): remembers what it was sent and returns the replies it was
    given, one per call (the last one repeats). Each call 'costs' 900 input and 120 output tokens."""
    def __init__(self, replies=(GOOD,), error=None):
        self.replies = list(replies)
        self.calls = []
        self.error = error

    def __call__(self, system, user):
        self.calls.append((system, user))
        if self.error:
            raise self.error
        return self.replies[min(len(self.calls), len(self.replies)) - 1], 900, 120


class FakeTelegram:
    """Stands in for post_to_telegram(): remembers every message instead of sending it."""
    def __init__(self):
        self.sent = []

    def __call__(self, text):
        self.sent.append(text)


class GraphTest(unittest.TestCase):
    def setUp(self):
        # enterContext: cleaned up after the test, in reverse order, so the checkpoint file
        # (opened below) is closed before its folder is deleted. Windows won't delete an open file.
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = tmp / "checkpoints.db"
        # Swap the outside world for fakes, and remember the real ones to put back.
        self.saved = (bg.LOG_FILE, bg.ask_claude, bg.post_to_telegram)
        bg.LOG_FILE = tmp / "runs.csv"
        self.claude = FakeClaude()
        self.telegram = FakeTelegram()
        bg.ask_claude = self.claude
        bg.post_to_telegram = self.telegram
        # Pretend it is 11:00: keep only the intervals up to 11:00 (like --interval 11:00).
        self.up_to_11 = tmp / "up_to_11.csv"
        with open(FULL_DAY, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        rows = [r for r in rows if r["interval_start"] <= "11:00"]
        with open(self.up_to_11, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        # A real SQLite checkpoint file, like the command line uses.
        self.graph = bg.build_graph(self.enterContext(bg.open_checkpoints(self.db)))
        self.config = bg.config_for(self.id())

    def tearDown(self):
        bg.LOG_FILE, bg.ask_claude, bg.post_to_telegram = self.saved

    def log_lines(self):
        with open(bg.LOG_FILE, newline="", encoding="utf-8") as f:
            return list(csv.reader(f))

    def run_until_pause(self, csv_path):
        return self.graph.invoke({"csv_path": str(csv_path), "dry_run": False}, self.config)

    def flagged_at_11(self):
        state = bg.find_gaps(bg.load_data({"csv_path": str(self.up_to_11)}))
        return bg.flag_intervals(state["intervals"])

    # --- the gap maths, same check as Stage 2 -------------------------------------

    def test_all_flagged_intervals_match_stage_2(self):
        state = bg.load_data({"csv_path": str(FULL_DAY)})
        intervals = bg.find_gaps(state)["intervals"]
        flagged = bg.flag_intervals(intervals, newest_only=False)
        self.assertEqual([i["interval_start"] for i in flagged], ["11:00", "10:30", "17:30"])
        self.assertEqual(flagged[0]["cause"], "adherence and volume")

    def test_bad_number_stops_with_clear_error(self):
        rows = [{"date": "2026-11-23", "interval_start": "07:00", "forecast_contacts": "abc",
                 "actual_contacts": "1", "aht_seconds": "1", "scheduled_agents": "1",
                 "logged_in_agents": "1"}]
        with self.assertRaisesRegex(ValueError, "07:00: column forecast_contacts"):
            bg.find_gaps({"rows": rows})

    # --- whole runs through the graph ---------------------------------------------

    def test_quiet_run_skips_claude_and_telegram(self):
        result = self.run_until_pause(FULL_DAY)  # newest interval 21:30 is fine
        self.assertNotIn("__interrupt__", result)
        self.assertEqual(result["flagged"], [])
        self.assertEqual(self.claude.calls, [])
        self.assertEqual(self.telegram.sent, [])
        line = self.log_lines()[0]
        self.assertEqual(line[1:], ["ok", "21:30", "0", "no", "0", "0", ""])

    def test_flagged_run_pauses_before_sending(self):
        result = self.run_until_pause(self.up_to_11)
        self.assertIn("__interrupt__", result)
        self.assertEqual(result["__interrupt__"][0].value["newest_interval"], "11:00")
        self.assertEqual(self.graph.get_state(self.config).next, ("human_review",))
        self.assertEqual(self.telegram.sent, [])   # nothing sent while waiting
        self.assertFalse(bg.LOG_FILE.exists())     # and nothing logged yet
        # Claude got the same prompt and data the n8n node sent.
        system, user = self.claude.calls[0]
        self.assertIn("contact-centre team lead", system)
        self.assertIn('"interval_start": "11:00"', user)
        self.assertIn('"gap": -8.3', user)

    def test_approve_sends_and_logs(self):
        self.run_until_pause(self.up_to_11)
        result = self.graph.invoke(Command(resume={"action": "approve"}), self.config)
        self.assertEqual(self.telegram.sent, [GOOD])
        self.assertTrue(result["sent"])
        self.assertEqual(len(self.claude.calls), 1)  # resuming did not call Claude again
        self.assertEqual(self.log_lines()[0][1:], ["ok", "11:00", "1", "yes", "900", "120", ""])

    def test_edit_sends_the_edited_text(self):
        self.run_until_pause(self.up_to_11)
        self.graph.invoke(Command(resume={"action": "edit", "text": "Edited by the team lead."}),
                          self.config)
        self.assertEqual(self.telegram.sent, ["Edited by the team lead."])

    def test_reject_sends_nothing_but_logs(self):
        self.run_until_pause(self.up_to_11)
        result = self.graph.invoke(Command(resume={"action": "reject"}), self.config)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(result["decision"], "reject")
        self.assertEqual(self.log_lines()[0][1:], ["ok", "11:00", "1", "no", "900", "120", ""])

    def test_failed_node_can_be_named(self):
        bg.ask_claude = FakeClaude(error=RuntimeError("bad key"))
        with self.assertRaises(RuntimeError):
            self.run_until_pause(self.up_to_11)
        # What main() uses for the error alert: the node that was running when it broke.
        self.assertEqual(self.graph.get_state(self.config).next, ("write_briefing",))
        self.assertEqual(len(bg.ask_claude.calls), 1)  # not a temporary error: no retry

    # --- the number check ------------------------------------------------------------

    def test_numbers_not_in_data(self):
        flagged = self.flagged_at_11()
        self.assertEqual(bg.numbers_not_in_data(GOOD, flagged), [])
        self.assertEqual(bg.numbers_not_in_data(WRONG, flagged), ["7.1"])
        # A minus sign or "27.0" for 27 is fine; a time counts as one value, not 11 and 00.
        self.assertEqual(bg.numbers_not_in_data("11:00 gap -8.3, 27.0 logged in", flagged), [])
        # Wrong date, an interval that was not flagged, and 12 (reported once).
        self.assertEqual(bg.numbers_not_in_data("2026-11-24 at 10:30: 12 short, 12 again", flagged),
                         ["2026-11-24", "10:30", "12"])

    def test_template_passes_its_own_check(self):
        flagged = self.flagged_at_11()
        template = bg.numbers_only_briefing(flagged)
        self.assertEqual(template.splitlines()[:2], [
            "Staffing briefing 2026-11-23: 1 interval short.",
            "11:00 - 8.3 agents short (adherence and volume): 27 logged in, 35.3 needed, "
            "30 scheduled; 180 contacts, 150 forecast.",
        ])
        self.assertEqual(bg.numbers_not_in_data(template, flagged), [])

    def test_check_passes_first_time(self):
        draft = self.run_until_pause(self.up_to_11)["__interrupt__"][0].value
        self.assertEqual(draft["briefing"], GOOD)
        self.assertEqual(draft["number_check"],
                         "Number check: passed. Every number is in the flagged data.")
        self.assertEqual(len(self.claude.calls), 1)

    def test_wrong_number_gets_one_retry_naming_it(self):
        self.claude = bg.ask_claude = FakeClaude(replies=[WRONG, GOOD])
        draft = self.run_until_pause(self.up_to_11)["__interrupt__"][0].value
        self.assertEqual(len(self.claude.calls), 2)
        retry_message = self.claude.calls[1][1]
        self.assertIn("not in the data: 7.1.", retry_message)  # the wrong number is named
        self.assertIn(WRONG, retry_message)                    # Claude sees its first draft
        self.assertIn('"gap": -8.3', retry_message)            # and still has the data
        self.assertEqual(draft["briefing"], GOOD)
        self.assertEqual(draft["number_check"], "Number check: passed on the second draft. "
                         "The first draft had numbers not in the data: 7.1.")
        self.graph.invoke(Command(resume={"action": "approve"}), self.config)
        self.assertEqual(self.telegram.sent, [GOOD])
        self.assertEqual(self.log_lines()[0][5:7], ["1800", "240"])  # both drafts' tokens

    def test_two_wrong_drafts_fall_back_to_template(self):
        self.claude = bg.ask_claude = FakeClaude(replies=[WRONG, GOOD.replace("8.3", "6.4")])
        draft = self.run_until_pause(self.up_to_11)["__interrupt__"][0].value
        self.assertEqual(len(self.claude.calls), 2)  # one retry, never a third draft
        template = bg.numbers_only_briefing(self.flagged_at_11())
        self.assertEqual(draft["briefing"], template)
        self.assertEqual(draft["number_check"], "Number check: FAILED twice (not in the data: 6.4). "
                         "Claude's briefing was replaced with the numbers-only template.")
        self.graph.invoke(Command(resume={"action": "approve"}), self.config)
        self.assertEqual(self.telegram.sent, [template])

    # --- paused runs saved in SQLite ---------------------------------------------------

    def test_paused_run_survives_a_restart(self):
        db = self.db.with_name("restart.db")
        run_id = bg.new_run_id()
        # First "program": run until the approval pause, then close everything.
        with bg.open_checkpoints(db) as checkpointer:
            result = bg.start_run(bg.build_graph(checkpointer), run_id, str(self.up_to_11), False)
        self.assertIn("__interrupt__", result)
        self.assertEqual(len(self.claude.calls), 1)

        # Second "program", like after a restart: a brand-new checkpointer and graph on the
        # same file. From here on, any call to Claude fails the test.
        self.claude = bg.ask_claude = FakeClaude(error=AssertionError("resume called Claude"))
        with bg.open_checkpoints(db) as checkpointer:
            graph = bg.build_graph(checkpointer)
            self.assertEqual([run["run_id"] for run in bg.pending_runs(graph)], [run_id])
            draft = bg.waiting_for_approval(graph, run_id)
            self.assertEqual(draft["briefing"], GOOD)
            self.assertEqual(draft["number_check"],
                             "Number check: passed. Every number is in the flagged data.")
            result = bg.resume_run(graph, run_id, {"action": "approve"})
            self.assertEqual(bg.pending_runs(graph), [])  # not waiting any more

        self.assertEqual(self.claude.calls, [])
        self.assertTrue(result["sent"])
        self.assertEqual(self.telegram.sent, [GOOD])
        # The tokens of the Claude call from before the restart still reach the log.
        self.assertEqual(self.log_lines()[0][1:], ["ok", "11:00", "1", "yes", "900", "120", ""])

    def test_pending_lists_only_runs_waiting_for_approval(self):
        quiet, finished, waiting = bg.new_run_id(), bg.new_run_id(), bg.new_run_id()
        bg.start_run(self.graph, quiet, str(FULL_DAY), False)         # ends at once, nothing to approve
        bg.start_run(self.graph, finished, str(self.up_to_11), False)
        bg.resume_run(self.graph, finished, {"action": "reject"})     # approved or rejected: done
        bg.start_run(self.graph, waiting, str(self.up_to_11), True)   # a dry run, still waiting

        pending = bg.pending_runs(self.graph)
        self.assertEqual([run["run_id"] for run in pending], [waiting])
        self.assertTrue(pending[0]["dry_run"])  # remembered from the run command
        self.assertEqual(pending[0]["newest_interval"], "11:00")
        self.assertIsNone(bg.waiting_for_approval(self.graph, finished))
        self.assertIsNone(bg.waiting_for_approval(self.graph, "run-that-does-not-exist"))

    # --- runs that waited too long ------------------------------------------------------

    def pause_a_run(self):
        """Start a run that pauses for approval. Returns its id and when it paused."""
        run_id = bg.new_run_id()
        bg.start_run(self.graph, run_id, str(self.up_to_11), False)
        return run_id, bg.waiting_for_approval(self.graph, run_id)["paused_at"]

    def resume_at(self, run_id, clock, answer=None):
        """The resume command, run as if the time were `clock`. With answer=None the person
        must not even be asked. Returns the exit code and everything it printed."""
        if answer:
            ask = mock.Mock(return_value=answer)
        else:
            ask = mock.Mock(side_effect=AssertionError("the person was asked about this run"))
        printed = io.StringIO()
        with mock.patch.object(bg, "utc_now", return_value=clock), \
                mock.patch.object(bg, "ask_person", ask), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = bg.cmd_resume(self.graph, argparse.Namespace(run_id=run_id))
        return code, printed.getvalue()

    def test_resume_refuses_a_run_older_than_30_minutes(self):
        run_id, paused_at = self.pause_a_run()
        code, printed = self.resume_at(run_id, paused_at + timedelta(minutes=31))
        self.assertEqual(code, 1)
        self.assertIn(f"Run {run_id} expired", printed)
        self.assertEqual(self.telegram.sent, [])     # nothing sent
        self.assertEqual(len(self.claude.calls), 1)  # only the draft from before the pause
        # Logged once as expired, with what the draft cost.
        self.assertEqual(self.log_lines()[0][1:], ["expired", "11:00", "1", "no", "900", "120", ""])
        # The run is finished now: pending doesn't list it, and a second try logs nothing new.
        self.assertEqual(bg.pending_runs(self.graph), [])
        code, printed = self.resume_at(run_id, paused_at + timedelta(minutes=32))
        self.assertEqual(code, 1)
        self.assertIn("is not waiting for approval", printed)
        self.assertEqual(len(self.log_lines()), 1)

    def test_resume_still_works_at_exactly_30_minutes(self):
        run_id, paused_at = self.pause_a_run()
        code, _ = self.resume_at(run_id, paused_at + timedelta(minutes=30), {"action": "approve"})
        self.assertEqual(code, 0)
        self.assertEqual(self.telegram.sent, [GOOD])
        self.assertEqual(self.log_lines()[0][1], "ok")

    def test_pending_marks_expired_runs(self):
        run_id, paused_at = self.pause_a_run()
        self.assertFalse(bg.pending_runs(self.graph)[0]["expired"])  # just paused
        with mock.patch.object(bg, "utc_now", return_value=paused_at + timedelta(minutes=31)):
            pending = bg.pending_runs(self.graph)
        # Still listed (only resume ends it), but marked, so the person knows not to bother.
        self.assertEqual([run["run_id"] for run in pending], [run_id])
        self.assertTrue(pending[0]["expired"])

    def test_run_ids_are_unique(self):
        self.assertEqual(len({bg.new_run_id() for _ in range(50)}), 50)

    # --- Telegram errors -------------------------------------------------------------

    def test_telegram_error_shows_telegrams_reason(self):
        real_post = self.saved[2]  # setUp swapped in the fake; this test needs the real one
        body = io.BytesIO(b'{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}')
        refused = urllib.error.HTTPError("https://api.telegram.org/bot123:fake/sendMessage",
                                         400, "Bad Request", None, body)
        self.addCleanup(refused.close)
        env = {"TELEGRAM_BOT_TOKEN": "123:fake", "TELEGRAM_CHAT_ID": "42"}
        with mock.patch.dict(os.environ, env), \
                mock.patch("urllib.request.urlopen", side_effect=refused):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                real_post("hello")
        self.assertEqual(str(caught.exception), "HTTP Error 400: Bad Request: chat not found")
        self.assertNotIn("123:fake", str(caught.exception))  # the token never shows
        self.assertFalse(bg.is_temporary(caught.exception))  # a wrong chat ID is not retried

    # --- which errors get a retry ---------------------------------------------------

    def test_is_temporary(self):
        def http_error(code):
            error = urllib.error.HTTPError("https://example.test", code, "x", None, None)
            self.addCleanup(error.close)  # an HTTPError holds a (here empty) response; close it
            return error

        self.assertTrue(bg.is_temporary(http_error(500)))
        self.assertTrue(bg.is_temporary(http_error(429)))
        self.assertFalse(bg.is_temporary(http_error(401)))
        self.assertTrue(bg.is_temporary(urllib.error.URLError("no network")))
        self.assertFalse(bg.is_temporary(RuntimeError("Set TELEGRAM_BOT_TOKEN")))


if __name__ == "__main__":
    unittest.main()
