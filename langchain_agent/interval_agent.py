"""
A small LangChain agent that answers plain-English questions about the interval data,
like "which intervals were short today?" or "how bad was 11:00?".

The n8n workflow and the LangGraph graph (langgraph_briefing/) follow steps written down in
advance. An agent is different: Claude decides which tool to call, reads the result, and
decides again, until it can answer. LangChain's create_agent builds that loop for you:

    question -> Claude -> wants a tool?  yes -> run the tool -> back to Claude
                                         no  -> that is the answer

Claude gets three tools and nothing else:
  - lookup_intervals  reads rows from the interval CSV. Read-only, and the file is fixed in
                      code, so Claude can't choose a different file.
  - calculate_gaps    agents needed, gap and cause, calculated by find_gaps() in
                      langgraph_briefing/briefing_graph.py: the same maths as the n8n Code node.
                      Claude is told never to calculate; every number comes from a tool.
  - send_to_telegram  posts a message. Guarded by HumanInTheLoopMiddleware: the agent stops
                      before this tool runs, and a person approves, edits or rejects the message.

Secrets: nothing is read from a file. ChatAnthropic reads ANTHROPIC_API_KEY from the
environment; Telegram uses TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, like the LangGraph version.

Run it from the project folder, with python = .venv-langgraph\\Scripts\\python:
    python langchain_agent\\interval_agent.py "which intervals were short today?"
    python langchain_agent\\interval_agent.py           a chat: several questions, empty line to stop
"""

import argparse
import json
import os
import re
import secrets
import sys
from pathlib import Path

from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

# Reuse the LangGraph version instead of copying it: the CSV loader, the gap maths, the
# "2+ agents short, worst first" rule, the model settings and the Telegram sender.
# briefing_graph.py is a plain file, not an installed package, so Python is told where it is.
PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT / "langgraph_briefing"))
import briefing_graph as bg  # noqa: E402  (has to come after the sys.path line)

TIME_PATTERN = re.compile(r"(\d{1,2}):(\d{2})")


# ---------------------------------------------------------------------------
# Small helpers for the tools.
# ---------------------------------------------------------------------------
def normalise_time(text: str) -> str:
    """'9:30' -> '09:30', so times compare correctly as text. Raises ValueError for
    anything that is not a time of day, like 'lunch' or '25:00'."""
    match = TIME_PATTERN.fullmatch(text.strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise ValueError(f"'{text}' is not a time like 11:00.")
    return f"{int(match[1]):02d}:{match[2]}"


def in_range(items: list[dict], start: str, end: str) -> list[dict]:
    """The intervals from start to end, both included.
    Only start: just that interval. Only end: from the first interval to end. Neither: all."""
    if not start and not end:
        return items
    first = normalise_time(start) if start else "00:00"
    last = normalise_time(end) if end else first
    return [i for i in items if first <= i["interval_start"] <= last]


def nothing_found(rows: list[dict], start: str, end: str) -> str:
    """What a tool says when no interval matches, so Claude knows which times exist."""
    asked = f"{start} to {end}" if start and end else start or f"up to {end}"
    return (f"No intervals for {asked}. The file has {rows[0]['interval_start']} to "
            f"{rows[-1]['interval_start']}, every 30 minutes.")


# ---------------------------------------------------------------------------
# The tools. A tool is a Python function plus a description: LangChain sends Claude
# the function's name, its docstring and its arguments, and Claude decides when to call it.
# The docstrings below are written for Claude, so they say exactly what each tool returns.
# ---------------------------------------------------------------------------
def make_tools(csv_path: Path = bg.DATA_FILE, send=None) -> list:
    """The agent's three tools. csv_path is fixed here, so Claude can't choose a file.
    send: the function that posts to Telegram. None = the real post_to_telegram from
    briefing_graph.py; the tests pass a fake instead."""

    def read_rows() -> list[dict]:
        # load_data opens the file for reading only. No tool writes anything.
        return bg.load_data({"csv_path": str(csv_path)})["rows"]

    @tool(parse_docstring=True)
    def lookup_intervals(start: str = "", end: str = "") -> str:
        """Look up rows of the interval data exactly as they are in the file: date,
        interval_start, forecast_contacts, actual_contacts, aht_seconds (average handling
        time), scheduled_agents and logged_in_agents. No calculations: use calculate_gaps
        for agents needed, gaps and causes.

        Args:
            start: First interval to include, as HH:MM, e.g. 11:00. Leave empty to begin at the first interval of the day.
            end: Last interval to include, as HH:MM. Leave empty for just the start interval. Leave both empty for the whole day.
        """
        rows = read_rows()
        try:
            found = in_range(rows, start, end)
        except ValueError as error:
            return str(error)
        return json.dumps(found) if found else nothing_found(rows, start, end)

    @tool(parse_docstring=True)
    def calculate_gaps(start: str = "", end: str = "", only_short: bool = False) -> str:
        """Calculate, per interval, the agents needed (required_agents), the gap and its
        cause. gap = logged_in_agents - required_agents, so a gap of -8.3 means 8.3 agents
        short. cause is adherence (fewer agents logged in than scheduled), volume (contacts
        over 110% of forecast), adherence and volume, or none. Each interval also has its
        raw numbers. Use this for every question about shortages, gaps or agents needed.

        Args:
            start: First interval to include, as HH:MM, e.g. 11:00. Leave empty to begin at the first interval of the day.
            end: Last interval to include, as HH:MM. Leave empty for just the start interval. Leave both empty for the whole day.
            only_short: True keeps only the intervals 2 or more agents short, worst first.
        """
        rows = read_rows()
        # The same calculation as the n8n Code node and the LangGraph find_gaps node.
        intervals = bg.find_gaps({"rows": rows})["intervals"]
        try:
            found = in_range(intervals, start, end)
        except ValueError as error:
            return str(error)
        if not found:
            return nothing_found(rows, start, end)
        if only_short:
            # The n8n Filter + Sort rule (gap <= -2, worst first), for every interval in
            # the range, not just the newest one.
            found = bg.flag_intervals(found, newest_only=False)
            if not found:
                return "No interval in that range is 2 or more agents short."
        return json.dumps(found)

    @tool(parse_docstring=True)
    def send_to_telegram(text: str) -> str:
        """Send a message to the team's Telegram chat. Use it only when the user asks you
        to send or post something. A person reads the message first and approves, edits
        or rejects it.

        Args:
            text: The message to send, as plain text.
        """
        try:
            (send or bg.post_to_telegram)(text)
        except Exception as error:
            # Give Claude the reason (e.g. "chat not found"), so it can tell the user,
            # instead of crashing the chat. post_to_telegram keeps the bot token out of it.
            return f"Not sent. Telegram error: {error}"
        return "Sent to Telegram."

    return [lookup_intervals, calculate_gaps, send_to_telegram]


# ---------------------------------------------------------------------------
# The agent: model + tools + system prompt + middleware.
# ---------------------------------------------------------------------------
def system_prompt(date: str, first: str, last: str) -> str:
    """The instructions Claude gets before every question. They don't change during a chat."""
    return f"""You answer questions about one day of contact-centre interval data: {date}, \
from {first} to {last}, one row per 30-minute interval. "Today" means {date}.

Rules:
- Never calculate anything yourself. Every number in your answer must appear in a tool result.
- For agents needed, gaps, causes or "how bad was it" questions, call calculate_gaps.
- "Short" means 2 or more agents short: call calculate_gaps with only_short=true.
- A gap of -8.3 means 8.3 agents short. Say it that way, without the minus sign.
- If the tools can't answer a question, say so. Don't guess.
- Keep answers short: one line per interval, with its time and numbers.
- Call send_to_telegram only when the user asks you to send or post something, and send \
only what they asked for."""


def make_model() -> ChatAnthropic:
    """Claude, through LangChain. Same model and token cap as the briefing (briefing_graph.py).
    No temperature setting: Claude Haiku 5.5 rejects anything but the default.
    ChatAnthropic reads ANTHROPIC_API_KEY from the environment."""
    return ChatAnthropic(model=bg.MODEL, max_tokens=bg.MAX_TOKENS)


def build_agent(model, csv_path: Path = bg.DATA_FILE, send=None, checkpointer=None):
    """create_agent builds a small LangGraph graph: a model node and a tools node, in a loop.
    model: ChatAnthropic for real runs, a fake chat model in the tests.
    checkpointer: where a paused run waits for approval. InMemorySaver keeps it in memory,
    which is enough here: the approval happens right away, in the same program."""
    rows = bg.load_data({"csv_path": str(csv_path)})["rows"]
    return create_agent(
        model,
        tools=make_tools(csv_path, send),
        system_prompt=system_prompt(rows[0]["date"], rows[0]["interval_start"],
                                    rows[-1]["interval_start"]),
        middleware=[
            # Middleware hooks into the loop. This one checks every tool call Claude makes:
            # a tool listed with allowed decisions pauses the agent (a LangGraph interrupt)
            # until a person answers; a tool listed as False runs straight away.
            HumanInTheLoopMiddleware(
                interrupt_on={
                    "lookup_intervals": False,  # only reads
                    "calculate_gaps": False,    # only calculates
                    "send_to_telegram": {
                        "allowed_decisions": ["approve", "edit", "reject"],
                        "description": "Send this message to Telegram?",
                    },
                },
                # One pause per Claude turn, listing every guarded call in it. Set here on
                # purpose: LangChain plans to change the default in its next major version.
                interrupt_mode="batched",
            ),
        ],
        checkpointer=checkpointer or InMemorySaver(),
    )


# ---------------------------------------------------------------------------
# Asking a question, with the person in the loop.
# ---------------------------------------------------------------------------
def answer_text(message) -> str:
    """The text of Claude's last message. Claude Haiku 5.5 thinks before it answers, so a
    message can hold thinking blocks as well as text; .text keeps only the text."""
    text = str(message.text).strip()
    if text:
        return text
    # Stage 3 lesson: if the token cap runs out while Claude is thinking, there is no text.
    stop = message.response_metadata.get("stop_reason", "unknown")
    return f"(No answer: Claude stopped with stop_reason '{stop}'.)"


def ask(agent, thread_id: str, question: str, review) -> str:
    """Send one question and return the answer.

    thread_id: the conversation. Questions with the same id share the chat history, so
    "send that to Telegram" knows what "that" is.
    review: called once per guarded tool call while the agent is paused; returns the
    person's decision. review_in_terminal() in a real run, a fake in the tests."""
    config = {"configurable": {"thread_id": thread_id}}
    result = agent.invoke({"messages": [{"role": "user", "content": question}]}, config)
    # The middleware paused the agent before send_to_telegram ran. Ask the person, then
    # resume with their decisions. Claude may ask again (e.g. after a Telegram error), so loop.
    while "__interrupt__" in result:
        request = result["__interrupt__"][0].value
        decisions = [review(action) for action in request["action_requests"]]
        result = agent.invoke(Command(resume={"decisions": decisions}), config)
    return answer_text(result["messages"][-1])


def review_in_terminal(action: dict) -> dict:
    """Show the message Claude wants to send, and ask what to do with it."""
    print(f"\n{action['description']}\n")
    print(action["args"].get("text", ""))
    while True:
        choice = input("\n[a]pprove and send, [e]dit, or [r]eject? ").strip().lower()
        if choice in ("a", "approve"):
            return {"type": "approve"}
        if choice in ("r", "reject"):
            # Claude is told the message was rejected and not to send it again unasked.
            return {"type": "reject"}
        if choice in ("e", "edit"):
            print("Type the new message. Finish with an empty line.")
            lines = []
            while (line := input()) != "":
                lines.append(line)
            if lines:
                # Your text is what gets sent. It is not number-checked: you wrote it.
                return {"type": "edit",
                        "edited_action": {"name": action["name"], "args": {"text": "\n".join(lines)}}}
            print("Nothing typed, so nothing changed.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ask questions about the interval data")
    parser.add_argument("question", nargs="?", help="one question; leave it out to chat")
    parser.add_argument("--csv", default=str(bg.DATA_FILE), help="interval file to read")
    args = parser.parse_args(argv)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Set ANTHROPIC_API_KEY in this PowerShell window first "
              "(see langchain_agent/README.md).", file=sys.stderr)
        return 1

    agent = build_agent(make_model(), Path(args.csv))
    thread_id = f"chat-{secrets.token_hex(4)}"
    if args.question:
        print(ask(agent, thread_id, args.question, review_in_terminal))
        return 0

    print("Ask about the interval data. An empty line ends the chat.")
    while question := input("\nYou: ").strip():
        print("\nAgent: " + ask(agent, thread_id, question, review_in_terminal))
    return 0


if __name__ == "__main__":
    sys.exit(main())
