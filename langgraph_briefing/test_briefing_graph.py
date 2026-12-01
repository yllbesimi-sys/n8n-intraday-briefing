"""
Tests for the LangGraph briefing. No API key, no Telegram bot and no network needed:
Claude and Telegram are swapped for fakes, and the log goes to a temporary folder.

Run from the project folder:
    .venv-langgraph\\Scripts\\python -m unittest discover -s langgraph_briefing -v
"""

import csv
import tempfile
import unittest
import urllib.error
from pathlib import Path

from langgraph.types import Command

import briefing_graph as bg

FULL_DAY = bg.DATA_FILE


class FakeClaude:
    """Stands in for ask_claude(): remembers what it was sent, returns a fixed briefing."""
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, system, user):
        self.calls.append((system, user))
        if self.error:
            raise self.error
        return "Staffing briefing 2026-11-23: 1 interval short.", 900, 120


class FakeTelegram:
    """Stands in for post_to_telegram(): remembers every message instead of sending it."""
    def __init__(self):
        self.sent = []

    def __call__(self, text):
        self.sent.append(text)


class GraphTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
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
        self.graph = bg.build_graph()
        self.config = {"configurable": {"thread_id": self.id()}}

    def tearDown(self):
        bg.LOG_FILE, bg.ask_claude, bg.post_to_telegram = self.saved
        self.tmp.cleanup()

    def log_lines(self):
        with open(bg.LOG_FILE, newline="", encoding="utf-8") as f:
            return list(csv.reader(f))

    def run_until_pause(self, csv_path):
        return self.graph.invoke({"csv_path": str(csv_path), "dry_run": False}, self.config)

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
        self.assertEqual(self.telegram.sent, ["Staffing briefing 2026-11-23: 1 interval short."])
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
