"""
Tests for the LangChain interval agent. No API key, no Telegram bot and no network needed:
Claude is replaced by a fake chat model that plays a script (call this tool, then answer
that), and Telegram by a fake that only remembers what it was given. The tests expect the
full-day data file in data/.

Run from the project folder:
    .venv-langgraph\\Scripts\\python -m unittest discover -s langchain_agent -v
"""

import contextlib
import hashlib
import io
import json
import os
import unittest
from unittest import mock

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from pydantic import Field

import interval_agent as ia

bg = ia.bg  # the LangGraph module the agent reuses

ANSWER = "11:00 was 8.3 agents short (adherence and volume): 27 logged in, 35.3 needed."
EDITED = "11:00: 8.3 agents short. Moving agents from offline work to the phones."


def tool_call(name: str, args: dict, call_id: str = "call_1") -> AIMessage:
    """A Claude turn that asks for one tool, the way ChatAnthropic would return it."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


class FakeModel(GenericFakeChatModel):
    """Stands in for ChatAnthropic. Returns the scripted messages one per call, and remembers
    what it was sent each time, so a test can check what Claude would have seen."""
    received: list = Field(default_factory=list)
    tool_names: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        # create_agent hands the tools to the model here. The real model sends them to Claude.
        self.tool_names = [t.name for t in tools]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.received.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def fake_model(*script) -> FakeModel:
    return FakeModel(messages=iter(script))


class FakeTelegram:
    """Stands in for post_to_telegram(): remembers every message instead of sending it."""
    def __init__(self, error=None):
        self.sent = []
        self.error = error

    def __call__(self, text):
        if self.error:
            raise self.error
        self.sent.append(text)


def tool_messages(result) -> list[ToolMessage]:
    return [m for m in result["messages"] if isinstance(m, ToolMessage)]


class ToolTest(unittest.TestCase):
    """The tools on their own, called the way the agent calls them."""

    def setUp(self):
        self.tools = {t.name: t for t in ia.make_tools(send=FakeTelegram())}

    def call(self, name, **args):
        return self.tools[name].invoke(args)

    def test_lookup_one_interval_as_in_the_file(self):
        rows = json.loads(self.call("lookup_intervals", start="11:00"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actual_contacts"], "180")  # text, as in the CSV
        self.assertEqual(rows[0]["logged_in_agents"], "27")
        self.assertNotIn("gap", rows[0])  # no calculations in this tool

    def test_lookup_range_accepts_times_without_leading_zero(self):
        rows = json.loads(self.call("lookup_intervals", start="9:30", end="10:30"))
        self.assertEqual([r["interval_start"] for r in rows], ["09:30", "10:00", "10:30"])

    def test_lookup_whole_day(self):
        self.assertEqual(len(json.loads(self.call("lookup_intervals"))), 30)

    def test_bad_or_missing_times_get_a_clear_answer(self):
        self.assertEqual(self.call("lookup_intervals", start="lunch"), "'lunch' is not a time like 11:00.")
        self.assertIn("The file has 07:00 to 21:30", self.call("calculate_gaps", start="23:00"))

    def test_lookup_is_read_only(self):
        """Claude can't pick the file (no path argument), and calling the tools changes nothing."""
        self.assertEqual(set(self.tools["lookup_intervals"].args), {"start", "end"})
        self.assertEqual(set(self.tools["calculate_gaps"].args), {"start", "end", "only_short"})
        before = (hashlib.sha256(bg.DATA_FILE.read_bytes()).hexdigest(), bg.DATA_FILE.stat().st_mtime_ns)
        self.call("lookup_intervals")
        self.call("calculate_gaps", only_short=True)
        after = (hashlib.sha256(bg.DATA_FILE.read_bytes()).hexdigest(), bg.DATA_FILE.stat().st_mtime_ns)
        self.assertEqual(before, after)

    def test_gaps_for_11_00(self):
        [interval] = json.loads(self.call("calculate_gaps", start="11:00"))
        self.assertEqual(interval["required_agents"], 35.3)  # 180 x 300 / 1800 / 0.85
        self.assertEqual(interval["gap"], -8.3)              # 27 - 35.3
        self.assertEqual(interval["cause"], "adherence and volume")

    def test_short_intervals_are_the_stage_2_answer(self):
        """Stage 2's 'done when': exactly 11:00, 10:30 and 17:30, in that order."""
        short = json.loads(self.call("calculate_gaps", only_short=True))
        self.assertEqual([i["interval_start"] for i in short], ["11:00", "10:30", "17:30"])

    def test_quiet_range(self):
        self.assertEqual(self.call("calculate_gaps", start="07:00", end="08:00", only_short=True),
                         "No interval in that range is 2 or more agents short.")

    def test_gaps_come_from_briefing_graph(self):
        """The tool calls find_gaps() from langgraph_briefing, so the maths lives in one place."""
        with mock.patch.object(bg, "find_gaps", wraps=bg.find_gaps) as find_gaps:
            from_tool = json.loads(self.call("calculate_gaps"))
        find_gaps.assert_called_once()
        expected = bg.find_gaps(bg.load_data({"csv_path": str(bg.DATA_FILE)}))["intervals"]
        self.assertEqual(from_tool, expected)


class AgentTest(unittest.TestCase):
    """The whole agent, with a fake Claude playing a script."""

    def setUp(self):
        self.telegram = FakeTelegram()
        self.config = {"configurable": {"thread_id": "test"}}

    def agent(self, *script):
        self.model = fake_model(*script)
        return ia.build_agent(self.model, send=self.telegram)

    def start(self, agent, question="How bad was 11:00?"):
        return agent.invoke({"messages": [{"role": "user", "content": question}]}, self.config)

    def resume(self, agent, decision):
        return agent.invoke(ia.Command(resume={"decisions": [decision]}), self.config)

    def test_question_is_answered_from_the_gap_tool(self):
        agent = self.agent(tool_call("calculate_gaps", {"start": "11:00"}), AIMessage(content=ANSWER))
        result = self.start(agent)

        self.assertNotIn("__interrupt__", result)  # reading data never asks for approval
        [tool_result] = tool_messages(result)
        self.assertEqual(json.loads(tool_result.content)[0]["gap"], -8.3)
        # Claude's second turn saw the tool result, so its numbers can come from there.
        self.assertIn(tool_result.content, [m.content for m in self.model.received[1]])
        self.assertEqual(result["messages"][-1].content, ANSWER)
        self.assertEqual(self.telegram.sent, [])

    def test_claude_gets_the_tools_and_the_rules(self):
        agent = self.agent(AIMessage(content="Hello."))
        self.start(agent, "hi")
        self.assertEqual(self.model.tool_names, ["lookup_intervals", "calculate_gaps", "send_to_telegram"])
        system = self.model.received[0][0]
        self.assertIsInstance(system, SystemMessage)
        self.assertIn('"Today" means 2026-11-23', system.content)
        self.assertIn("Never calculate anything yourself", system.content)

    def test_send_pauses_before_anything_is_sent(self):
        agent = self.agent(tool_call("send_to_telegram", {"text": ANSWER}))
        result = self.start(agent, "Post that to Telegram")

        self.assertEqual(self.telegram.sent, [])  # paused: the tool has not run
        request = result["__interrupt__"][0].value
        [action] = request["action_requests"]
        self.assertEqual(action["name"], "send_to_telegram")
        self.assertEqual(action["args"], {"text": ANSWER})
        self.assertEqual(request["review_configs"][0]["allowed_decisions"], ["approve", "edit", "reject"])

    def test_approve_sends_once(self):
        agent = self.agent(tool_call("send_to_telegram", {"text": ANSWER}), AIMessage(content="Sent."))
        self.start(agent)
        result = self.resume(agent, {"type": "approve"})
        self.assertEqual(self.telegram.sent, [ANSWER])
        self.assertEqual(tool_messages(result)[-1].content, "Sent to Telegram.")

    def test_edit_sends_the_persons_text(self):
        agent = self.agent(tool_call("send_to_telegram", {"text": ANSWER}), AIMessage(content="Sent."))
        self.start(agent)
        result = self.resume(agent, {"type": "edit", "edited_action": {
            "name": "send_to_telegram", "args": {"text": EDITED}}})

        self.assertEqual(self.telegram.sent, [EDITED])
        # Claude is told a person changed the message before it was sent.
        self.assertIn("human reviewer replaced this tool call", tool_messages(result)[-1].content)

    def test_reject_sends_nothing(self):
        agent = self.agent(tool_call("send_to_telegram", {"text": ANSWER}), AIMessage(content="Not sent."))
        self.start(agent)
        result = self.resume(agent, {"type": "reject"})

        self.assertEqual(self.telegram.sent, [])
        self.assertIn("rejected", tool_messages(result)[-1].content)
        self.assertEqual(result["messages"][-1].content, "Not sent.")

    def test_telegram_error_goes_back_to_claude(self):
        self.telegram.error = RuntimeError("Bad Request: chat not found")
        agent = self.agent(tool_call("send_to_telegram", {"text": ANSWER}), AIMessage(content="It failed."))
        self.start(agent)
        result = self.resume(agent, {"type": "approve"})
        self.assertEqual(tool_messages(result)[-1].content,
                         "Not sent. Telegram error: Bad Request: chat not found")

    def test_ask_loops_until_answered(self):
        """ask(): question, pause, the reviewer's decision, resume, answer."""
        agent = self.agent(tool_call("calculate_gaps", {"only_short": True}),
                           tool_call("send_to_telegram", {"text": ANSWER}, "call_2"),
                           AIMessage(content="Sent the 11:00 summary."))
        reviewed = []

        def reviewer(action):
            reviewed.append(action["args"]["text"])
            return {"type": "approve"}

        answer = ia.ask(agent, "t1", "Which intervals were short? Send the worst to Telegram.", reviewer)
        self.assertEqual(answer, "Sent the 11:00 summary.")
        self.assertEqual(reviewed, [ANSWER])
        self.assertEqual(self.telegram.sent, [ANSWER])

    def test_answer_text_skips_thinking_blocks(self):
        message = AIMessage(content=[{"type": "thinking", "thinking": "", "signature": "abc"},
                                     {"type": "text", "text": ANSWER}])
        self.assertEqual(ia.answer_text(message), ANSWER)

    def test_no_text_names_the_stop_reason(self):
        message = AIMessage(content=[{"type": "thinking", "thinking": "", "signature": "abc"}],
                            response_metadata={"stop_reason": "max_tokens"})
        self.assertIn("stop_reason 'max_tokens'", ia.answer_text(message))


class SettingsTest(unittest.TestCase):
    def test_model_settings(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-a-real-key"}):
            model = ia.make_model()
        self.assertEqual(model.model, bg.MODEL)
        self.assertEqual(model.max_tokens, bg.MAX_TOKENS)
        self.assertIsNone(model.temperature)  # Claude Haiku 5.5 rejects non-default values

    def test_no_key_stops_before_calling_claude(self):
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(stderr):
            self.assertEqual(ia.main(["which intervals were short today?"]), 1)
        self.assertIn("Set ANTHROPIC_API_KEY", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
