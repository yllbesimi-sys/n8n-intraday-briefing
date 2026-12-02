"""
The intraday staffing briefing, rebuilt as a LangGraph graph.

Same job as the n8n workflow (workflows/stage-5-reliable.json), written as Python:
read the interval file, find the newest interval if it is 2+ agents short, have Claude
write a briefing, and send it to Telegram. Two differences: every number in Claude's
briefing is checked against the data, and the graph STOPS before sending and waits for
a person to approve, edit or reject the briefing.

How LangGraph works, in three words: state, nodes, edges.
  - State  = one Python dict that travels through the graph (like an n8n item, but one
             shared dict for the whole run instead of a list of items per node).
  - Nodes  = plain Python functions. Each one reads the state and returns ONLY the keys
             it wants to change. LangGraph merges that into the state.
  - Edges  = which node runs next. A normal edge always goes to the same node; a
             conditional edge calls a small function that picks the next node (like n8n's If).

The graph (the draw command prints it as a Mermaid diagram):

  START -> load_data -> find_gaps -> flag_newest
  flag_newest     2+ agents short          -> write_briefing
                  quiet                    -> log_run
  write_briefing                           -> check_numbers
  check_numbers   wrong number, 1st draft  -> write_briefing (one retry, wrong numbers named)
                  otherwise                -> human_review   (2nd wrong draft: numbers-only template)
  human_review    approve or edit          -> send_telegram -> log_run
                  reject                   -> log_run
  log_run -> END

Secrets: nothing is read from a file. The Anthropic SDK reads ANTHROPIC_API_KEY from the
environment; Telegram uses TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from the environment.

Paused runs are saved in logs/checkpoints.db (SQLite), so the approval can happen later,
from a new PowerShell window, even after a restart. But not much later: a run paused for
more than 30 minutes has expired, and resume refuses it and logs it as expired.

Run it from the project folder, with python = .venv-langgraph\\Scripts\\python:
    python langgraph_briefing\\briefing_graph.py run [--dry-run]   run until the approval pause, print the run id
    python langgraph_briefing\\briefing_graph.py pending           list the runs waiting for approval
    python langgraph_briefing\\briefing_graph.py resume <run_id>   show the draft, then approve, edit or reject
    python langgraph_briefing\\briefing_graph.py draw              print the graph as a Mermaid diagram
"""

import argparse
import csv
import json
import math
import os
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict

import anthropic
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy, interrupt

PROJECT = Path(__file__).resolve().parent.parent
DATA_FILE = PROJECT / "data" / "intraday_2026-11-23.csv"
PROMPT_FILE = PROJECT / "prompts" / "briefing.md"
# A separate log, so the n8n log (logs/runs.csv) and its daily summary stay as they were.
# Same columns, so `python scripts/summarise_log.py logs/langgraph_runs.csv` works on it.
LOG_FILE = PROJECT / "logs" / "langgraph_runs.csv"
# Every saved run: paused, finished or failed. In logs/, which is git-ignored, because it
# holds this PC's folder path and the briefings. Delete the file to start empty (paused
# runs are then gone).
CHECKPOINT_DB = PROJECT / "logs" / "checkpoints.db"

# Same settings as the n8n Anthropic node (see prompts/briefing.md for why 1500).
MODEL = "claude-haiku-5-5"
MAX_TOKENS = 1500

# Same planning numbers as scripts/staffing_gap.js.
INTERVAL_SECONDS = 1800  # one interval = 30 minutes
TARGET_OCCUPANCY = 0.85  # agents should be busy 85% of the time, not 100%
VOLUME_LIMIT = 1.10      # more than 110% of forecast counts as a volume problem
FLAG_AT = -2             # the n8n Filter: gap <= -2 (2 or more agents short)
MAX_DRAFTS = 2           # write_briefing runs at most twice: the first draft and one retry
# How long a paused run can wait for approval. One interval: after 30 minutes the next
# interval's data is in and this briefing is out of date. (Same idea as reporting only the
# newest interval: a problem is reported when it is current, not later.)
EXPIRE_AFTER = timedelta(minutes=30)


# ---------------------------------------------------------------------------
# The state: every key the graph can hold during one run.
# total=False means a key may be missing until the node that fills it has run.
# ---------------------------------------------------------------------------
class BriefingState(TypedDict, total=False):
    csv_path: str          # input: which interval file to read
    dry_run: bool          # input: True = print the briefing instead of sending it
    rows: list[dict]       # load_data: the CSV rows, as text
    intervals: list[dict]  # find_gaps: every interval with required_agents, gap, cause
    newest_interval: str   # find_gaps: the last interval in the file, e.g. "11:00"
    flagged: list[dict]    # flag_newest: the newest interval, if 2+ agents short (else empty)
    briefing: str          # write_briefing (replaced by check_numbers or human_review if needed)
    attempts: int          # write_briefing: how many drafts Claude has written (1 or 2)
    input_tokens: int      # write_briefing: tokens Claude read, all drafts added up
    output_tokens: int     # write_briefing: tokens Claude wrote, thinking included, all drafts
    mismatch: list[str]    # check_numbers: numbers in the latest draft that are not in the data
    number_check: str      # check_numbers: the line the reviewer sees, e.g. "Number check: passed."
    decision: str          # human_review: "approve", "edit", "reject" or "expired"
    sent: bool             # send_telegram: True once Telegram accepted the message


# ---------------------------------------------------------------------------
# Helpers that talk to the outside world. They are separate functions so the
# tests can swap them for fakes and run without an API key or a Telegram bot.
# ---------------------------------------------------------------------------
def ask_claude(system: str, user: str) -> tuple[str, int, int]:
    """Send one message to Claude. Returns (briefing text, input tokens, output tokens)."""
    # max_retries=0: the SDK would otherwise retry on its own. Here LangGraph's
    # RetryPolicy (in build_graph) does all the retrying, so there is one place to look.
    client = anthropic.Anthropic(max_retries=0)
    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    # Claude thinks before it answers, so the reply holds a thinking block and a text block.
    # Stage 3 lesson: if the token limit runs out during thinking, there is no text at all.
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if response.stop_reason != "end_turn" or not text:
        raise RuntimeError(f"Claude gave no usable briefing (stop_reason: {response.stop_reason})")
    return text, response.usage.input_tokens, response.usage.output_tokens


def post_to_telegram(text: str) -> None:
    """Send one message through the Telegram Bot API. Raises if Telegram says no."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the environment first")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as error:
        # Telegram says what went wrong in the reply body, e.g. "Bad Request: chat not found".
        # Use that as the error message, instead of just "Bad Request".
        # (The URL holds the bot token, so it is never put in the message.)
        try:
            description = json.load(error).get("description")
        except ValueError:
            description = None
        if description:
            error.msg = description
        raise  # the same error, so is_temporary() still sees its code (429, 5xx)
    if not reply.get("ok"):
        raise RuntimeError(f"Telegram refused the message: {reply.get('description')}")


def is_temporary(error: Exception) -> bool:
    """Which errors are worth another try. Used by the RetryPolicy on the two outside calls.

    n8n's "Retry on fail" retried every error, so a wrong API key was tried 3 times.
    Here only problems that can fix themselves are retried: no connection, rate limit
    (429), or a server error (5xx). A wrong key (401) fails at once.
    """
    if isinstance(error, anthropic.APIConnectionError):
        return True
    if isinstance(error, anthropic.APIStatusError):
        return error.status_code == 429 or error.status_code >= 500
    if isinstance(error, urllib.error.HTTPError):  # check before URLError: it is a kind of URLError
        return error.code == 429 or error.code >= 500
    if isinstance(error, urllib.error.URLError):
        return True
    return False


def load_system_prompt() -> str:
    """The system message is the first code block under '## System message' in prompts/briefing.md.
    Reading it from there means n8n and LangGraph always use the same, versioned prompt."""
    text = PROMPT_FILE.read_text(encoding="utf-8")
    match = re.search(r"## System message\s*```\s*\n(.*?)\n```", text, re.DOTALL)
    if not match:
        raise ValueError(f"No system message code block found in {PROMPT_FILE}")
    return match.group(1)


def to_number(text: str, column: str, interval: str) -> int | float:
    """'145' -> 145 and '3.5' -> 3.5. Like Number() in the JS version, but stops on bad values."""
    try:
        return int(text)
    except (TypeError, ValueError):
        pass
    try:
        return float(text)
    except (TypeError, ValueError):
        raise ValueError(f"Interval {interval}: column {column} is missing or not a number") from None


def round1(n: float) -> float:
    """One decimal place, rounding .5 up like JavaScript's Math.round.
    (Python's round() rounds .5 to the nearest even digit, which could differ from n8n.)"""
    return math.floor(n * 10 + 0.5) / 10


def flag_intervals(intervals: list[dict], newest_only: bool = True) -> list[dict]:
    """The n8n Filter + Sort: keep intervals 2+ agents short (newest only), worst first."""
    newest = intervals[-1]["interval_start"] if intervals else None
    flagged = [
        i for i in intervals
        if i["gap"] <= FLAG_AT and (not newest_only or i["interval_start"] == newest)
    ]
    return sorted(flagged, key=lambda i: i["gap"])  # most negative gap first


# Dates (2026-11-23) and times (11:00) are matched whole first, so "11:00" counts as one
# value and not as the two numbers 11 and 00. Anything else is a plain number: 8.3, 27.
NUMBER_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}|\d+(?:\.\d+)?")


def numbers_not_in_data(text: str, flagged: list[dict]) -> list[str]:
    """Every date, time and number in the text that is not in the flagged intervals.
    An empty list means the check passed."""
    allowed_text = {i["date"] for i in flagged} | {i["interval_start"] for i in flagged}
    allowed_numbers = {len(flagged)}  # the count in the first line: "1 interval short"
    for interval in flagged:
        for value in interval.values():
            if isinstance(value, (int, float)):
                # abs(): the prompt says to write the gap without the minus sign, so 8.3 for -8.3.
                allowed_numbers.add(abs(value))

    unknown = []
    for found in NUMBER_PATTERN.findall(text):
        if "-" in found:
            ok = found in allowed_text              # a date
        elif ":" in found:
            ok = found.zfill(5) in allowed_text     # a time; "9:30" counts as "09:30"
        else:
            ok = float(found) in allowed_numbers    # "27" and "27.0" both match 27
        if not ok and found not in unknown:
            unknown.append(found)
    return unknown


def numbers_only_briefing(flagged: list[dict]) -> str:
    """The fallback when Claude's draft fails the number check twice. Built straight from the
    data, without Claude, so every number in it is right. It suggests no action."""
    count = len(flagged)
    lines = [f"Staffing briefing {flagged[0]['date']}: {count} interval{'' if count == 1 else 's'} short."]
    for i in flagged:
        lines.append(
            f"{i['interval_start']} - {abs(i['gap'])} agents short ({i['cause']}): "
            f"{i['logged_in_agents']} logged in, {i['required_agents']} needed, "
            f"{i['scheduled_agents']} scheduled; {i['actual_contacts']} contacts, "
            f"{i['forecast_contacts']} forecast."
        )
    lines.append("Numbers only: the written briefing failed the number check twice.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The nodes. Each one: state in, a dict of changed keys out.
# ---------------------------------------------------------------------------
def load_data(state: BriefingState) -> dict:
    """n8n: Read/Write Files from Disk + Extract from File. CSV -> list of rows."""
    with open(state["csv_path"], newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{state['csv_path']} has no intervals")
    return {"rows": rows}


def find_gaps(state: BriefingState) -> dict:
    """n8n: Code node 'Code in JavaScript' (scripts/staffing_gap.js), line for line in Python."""
    intervals = []
    for row in state["rows"]:
        when = row.get("interval_start")
        forecast = to_number(row.get("forecast_contacts"), "forecast_contacts", when)
        actual = to_number(row.get("actual_contacts"), "actual_contacts", when)
        aht = to_number(row.get("aht_seconds"), "aht_seconds", when)
        scheduled = to_number(row.get("scheduled_agents"), "scheduled_agents", when)
        logged_in = to_number(row.get("logged_in_agents"), "logged_in_agents", when)

        # Agents needed for the contacts that came in: talk time / interval length / occupancy.
        required = actual * aht / INTERVAL_SECONDS / TARGET_OCCUPANCY
        gap = logged_in - required  # -3.2 means 3.2 agents short

        causes = []
        if logged_in < scheduled:
            causes.append("adherence")  # people missing
        if actual > forecast * VOLUME_LIMIT:
            causes.append("volume")     # more contacts than planned

        intervals.append({
            "date": row.get("date"),
            "interval_start": when,
            "forecast_contacts": forecast,
            "actual_contacts": actual,
            "aht_seconds": aht,
            "scheduled_agents": scheduled,
            "logged_in_agents": logged_in,
            "required_agents": round1(required),
            "gap": round1(gap),
            "cause": " and ".join(causes) if causes else "none",
        })
    return {"intervals": intervals, "newest_interval": intervals[-1]["interval_start"]}


def flag_newest(state: BriefingState) -> dict:
    """n8n: Filter (gap <= -2 AND newest interval) + Sort (worst first)."""
    return {"flagged": flag_intervals(state["intervals"], newest_only=True)}


def write_briefing(state: BriefingState) -> dict:
    """n8n: Aggregate + 'Message a model'. Same prompt, same model, same token limit.
    Runs a second time if check_numbers finds a number that is not in the data."""
    flagged = state["flagged"]
    # The same user message the n8n node built with {{ }} expressions.
    user = (
        f"Date: {flagged[0]['date']}\n"
        "Intervals short of agents, worst first:\n"
        "<intervals>\n"
        f"{json.dumps(flagged, indent=2)}\n"
        "</intervals>"
    )
    if state.get("mismatch"):
        # Second draft: check_numbers found numbers that are not in the data. Show Claude its
        # first draft and name those numbers. The data above stays, so it can find the right ones.
        user += (
            "\n\nYour previous briefing was:\n"
            f"<previous_briefing>\n{state['briefing']}\n</previous_briefing>\n"
            f"These numbers in it are not in the data: {', '.join(state['mismatch'])}. "
            "Write the briefing again. Use only numbers that appear in the intervals above."
        )
    text, input_tokens, output_tokens = ask_claude(load_system_prompt(), user)
    return {
        "briefing": text,
        "attempts": state.get("attempts", 0) + 1,
        # Added up, so after a retry the log shows what both drafts cost.
        "input_tokens": state.get("input_tokens", 0) + input_tokens,
        "output_tokens": state.get("output_tokens", 0) + output_tokens,
    }


def check_numbers(state: BriefingState) -> dict:
    """New, no n8n equivalent. The prompt tells Claude to use only numbers from the data;
    this node checks that it did, instead of trusting it.

    Three outcomes:
      - every number is in the data: passed, on to the reviewer
      - a wrong number in the first draft: route_after_check sends the run back to
        write_briefing once, with the wrong numbers named
      - still a wrong number in the second draft: Claude's text is replaced with
        numbers_only_briefing(), and the reviewer is told so
    """
    wrong = numbers_not_in_data(state["briefing"], state["flagged"])

    if not wrong:
        if state["attempts"] == 1:
            line = "Number check: passed. Every number is in the flagged data."
        else:
            # state["mismatch"] still holds what was wrong in the first draft.
            line = ("Number check: passed on the second draft. The first draft had numbers "
                    f"not in the data: {', '.join(state['mismatch'])}.")
        return {"mismatch": [], "number_check": line}

    if state["attempts"] < MAX_DRAFTS:
        return {"mismatch": wrong}  # route_after_check sends the run back to write_briefing

    return {
        "mismatch": wrong,
        "briefing": numbers_only_briefing(state["flagged"]),
        "number_check": (f"Number check: FAILED twice (not in the data: {', '.join(wrong)}). "
                         "Claude's briefing was replaced with the numbers-only template."),
    }


def human_review(state: BriefingState) -> dict:
    """No n8n equivalent in the built workflow (it was the optional Stage 5 approval step).

    interrupt() pauses the whole graph here. LangGraph saves the state in the checkpointer
    (logs/checkpoints.db) and hands the value below to whoever is running the graph. The
    `run` command then exits. The run continues only when someone calls the graph again with
    Command(resume=...) and the same run id (the `resume` command), maybe hours later, from
    a new program. That value becomes interrupt()'s return value.

    Careful: on resume, LangGraph runs this node again FROM THE TOP. So nothing before
    interrupt() may have side effects (no sending, no logging), or it would happen twice.
    """
    answer = interrupt({
        "briefing": state["briefing"],
        "newest_interval": state["newest_interval"],
        "number_check": state["number_check"],
    })

    action = answer.get("action")
    if action == "approve":
        return {"decision": "approve"}
    if action == "edit":  # the person's own text: it is not number-checked again
        return {"decision": "edit", "briefing": answer["text"]}
    if action == "expire":  # sent by expire_run() for a run that waited too long, not by a person
        return {"decision": "expired"}
    return {"decision": "reject"}


def send_telegram(state: BriefingState) -> dict:
    """n8n: 'Send a text message' (Telegram). Only reached after a person approved."""
    if state.get("dry_run"):
        print("\n[dry run] Would send to Telegram:\n" + state["briefing"])
        return {"sent": False}
    post_to_telegram(state["briefing"])
    return {"sent": True}


def log_run(state: BriefingState) -> dict:
    """n8n: 'Make log line' -> Convert to File -> Write File to Disk (append).
    Same columns as logs/runs.csv. Status is 'ok', or 'expired' for a run that waited too
    long for approval. Failures are logged by report_failure()."""
    write_log_line(
        status="expired" if state.get("decision") == "expired" else "ok",
        newest_interval=state.get("newest_interval", ""),
        flagged=len(state.get("flagged", [])),
        sent=state.get("sent", False),
        input_tokens=state.get("input_tokens", 0),
        output_tokens=state.get("output_tokens", 0),
        error_node="",
    )
    return {}


def write_log_line(status, newest_interval, flagged, sent, input_tokens, output_tokens, error_node):
    """Append one CSV line. csv.writer adds quotes only where needed, like csvField() in log_line.js."""
    run_time = datetime.now().astimezone().replace(microsecond=0).isoformat()
    LOG_FILE.parent.mkdir(exist_ok=True)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        csv.writer(f, lineterminator="\n").writerow([
            run_time, status, newest_interval, flagged, "yes" if sent else "no",
            input_tokens, output_tokens, error_node,
        ])


# ---------------------------------------------------------------------------
# Routing: the functions on the conditional edges. They return a node name.
# ---------------------------------------------------------------------------
def route_after_flag(state: BriefingState) -> str:
    """n8n: the If node. Quiet run (nothing flagged) -> skip Claude and Telegram."""
    return "write_briefing" if state["flagged"] else "log_run"


def route_after_check(state: BriefingState) -> str:
    """A wrong number in the first draft -> write it once more. Otherwise -> the reviewer.
    MAX_DRAFTS is what stops this loop from calling Claude again and again."""
    if state["mismatch"] and state["attempts"] < MAX_DRAFTS:
        return "write_briefing"
    return "human_review"


def route_after_review(state: BriefingState) -> str:
    """Approved or edited -> send. Rejected or expired -> log the run, send nothing."""
    return "log_run" if state["decision"] in ("reject", "expired") else "send_telegram"


# ---------------------------------------------------------------------------
# Wiring the graph together.
# ---------------------------------------------------------------------------
def build_graph(checkpointer=None):
    """checkpointer: where the state is saved after every step (see open_checkpoints).
    None is only good for drawing: without one, the graph can't pause and resume."""
    # n8n: retry on fail, 3 tries, 5 seconds apart. backoff_factor=1 keeps the wait at 5s
    # (no doubling), jitter=False keeps it exact. retry_on picks which errors get a retry.
    retry = RetryPolicy(max_attempts=3, initial_interval=5.0, backoff_factor=1.0,
                        jitter=False, retry_on=is_temporary)

    builder = StateGraph(BriefingState)
    builder.add_node("load_data", load_data)
    builder.add_node("find_gaps", find_gaps)
    builder.add_node("flag_newest", flag_newest)
    builder.add_node("write_briefing", write_briefing, retry_policy=retry)
    builder.add_node("check_numbers", check_numbers)
    builder.add_node("human_review", human_review)
    builder.add_node("send_telegram", send_telegram, retry_policy=retry)
    builder.add_node("log_run", log_run)

    builder.add_edge(START, "load_data")
    builder.add_edge("load_data", "find_gaps")
    builder.add_edge("find_gaps", "flag_newest")
    builder.add_conditional_edges("flag_newest", route_after_flag, ["write_briefing", "log_run"])
    builder.add_edge("write_briefing", "check_numbers")
    builder.add_conditional_edges("check_numbers", route_after_check, ["write_briefing", "human_review"])
    builder.add_conditional_edges("human_review", route_after_review, ["send_telegram", "log_run"])
    builder.add_edge("send_telegram", "log_run")
    builder.add_edge("log_run", END)

    # The checkpointer saves the state after every step. interrupt() needs one: it is
    # where the paused run waits until it is resumed.
    return builder.compile(checkpointer=checkpointer)


def open_checkpoints(path: Path | None = None):
    """Open the SQLite checkpoint file (created if missing). Use it in a `with` block, which
    closes the file again at the end:

        with open_checkpoints() as checkpointer:
            graph = build_graph(checkpointer)

    Before, the graph used InMemorySaver: the saved state lived in memory and was gone when
    the program ended, so the approval had to happen in the same program, at the keyboard.
    SqliteSaver writes the same saved states to a file instead."""
    path = path or CHECKPOINT_DB  # read here, not in the def line, so tests can point it elsewhere
    path.parent.mkdir(exist_ok=True)
    return SqliteSaver.from_conn_string(str(path))


# ---------------------------------------------------------------------------
# Runs, pauses and resumes. A run id is LangGraph's thread_id: the name the
# checkpointer files a run's saved states under, so resume finds the right run.
# ---------------------------------------------------------------------------
def config_for(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


def new_run_id() -> str:
    """Like run-20261202-095006-a3f1: the start time, plus 4 random characters so two runs
    started in the same second can't get the same id (and mix up their saved states)."""
    return f"run-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def start_run(graph, run_id: str, csv_path: str, dry_run: bool) -> dict:
    """Run the graph from the start until it ends (quiet run) or pauses for approval.
    dry_run is saved with the run, so a dry run stays a dry run when it is resumed."""
    return graph.invoke({"csv_path": csv_path, "dry_run": dry_run}, config_for(run_id))


def utc_now() -> datetime:
    """The time now, in UTC like the checkpointer's timestamps.
    A function of its own so the tests can set the clock (30 minutes later, for example)."""
    return datetime.now(timezone.utc)


def waiting_for_approval(graph, run_id: str) -> dict | None:
    """The draft a paused run is waiting on, or None if the run is not waiting
    (it finished, it failed, or there is no run with that id).

    get_state() reads the run's latest saved state from the checkpointer. A run paused by
    interrupt() has the value it handed out in snapshot.interrupts, and created_at says when
    that state was saved: the moment the run paused."""
    snapshot = graph.get_state(config_for(run_id))
    if not snapshot.interrupts:
        return None
    paused_at = datetime.fromisoformat(snapshot.created_at)
    return {
        **snapshot.interrupts[0].value,  # briefing, newest_interval, number_check
        "run_id": run_id,
        "dry_run": snapshot.values.get("dry_run", False),
        "paused_at": paused_at,
        "expired": utc_now() - paused_at > EXPIRE_AFTER,  # exactly 30 minutes still counts
    }


def pending_runs(graph) -> list[dict]:
    """Every run in the checkpoint file that is waiting for approval, oldest first.
    checkpointer.list(None) goes through every saved state of every run.

    The run ids are all collected first, and only then is each run's state read. While
    SqliteSaver is still listing, it holds a lock on the file, so calling get_state() inside
    that loop would wait for the lock forever."""
    run_ids = {saved.config["configurable"]["thread_id"] for saved in graph.checkpointer.list(None)}
    drafts = [waiting_for_approval(graph, run_id) for run_id in sorted(run_ids)]
    return [draft for draft in drafts if draft]


def resume_run(graph, run_id: str, answer: dict) -> dict:
    """Carry on a paused run from human_review, with the person's answer.

    This never calls Claude again: only human_review and the nodes after it run.
    write_briefing's briefing and token counts come out of the checkpoint file."""
    return graph.invoke(Command(resume=answer), config_for(run_id))


def expire_run(graph, run_id: str) -> dict:
    """End a paused run that waited too long. It goes through the graph like a reject
    (human_review -> log_run, nothing sent), but the log says 'expired'. Because it really
    ends the run, the saved state says it is finished: pending stops listing it, and a second
    resume finds nothing to do instead of logging it twice."""
    return resume_run(graph, run_id, {"action": "expire"})


# ---------------------------------------------------------------------------
# Running it from the command line, with the person in the loop.
# ---------------------------------------------------------------------------
def ask_person(draft: dict) -> dict:
    """Show the draft and ask what to do. Returns the value passed to Command(resume=...)."""
    dry = ", dry run: nothing is sent" if draft.get("dry_run") else ""
    print(f"\nDraft briefing for the {draft['newest_interval']} interval ({draft['run_id']}{dry}):\n")
    print(draft["briefing"])
    print(f"\n{draft['number_check']}")
    while True:
        choice = input("\n[a]pprove and send, [e]dit, or [r]eject? ").strip().lower()
        if choice in ("a", "approve"):
            return {"action": "approve"}
        if choice in ("r", "reject"):
            return {"action": "reject"}
        if choice in ("e", "edit"):
            print("Type the new briefing. Finish with an empty line.")
            lines = []
            while (line := input()) != "":
                lines.append(line)
            if lines:
                return {"action": "edit", "text": "\n".join(lines)}
            print("Nothing typed, so nothing changed.")


def report_failure(graph, run_id: str, error: Exception, dry_run: bool) -> int:
    """n8n: the separate Error workflow. The saved state says which node was about to run
    when it failed, so the log and the alert can name it, like "failed at write_briefing"."""
    failed = ", ".join(graph.get_state(config_for(run_id)).next) or "unknown"
    write_log_line("error", "", 0, False, 0, 0, failed)
    print(f"Run {run_id} failed at node {failed}: {error}", file=sys.stderr)
    if not dry_run:
        try:
            post_to_telegram(f"Intraday briefing (LangGraph) failed at node: {failed}")
        except Exception as alert_error:
            print(f"The error alert could not be sent either: {alert_error}", file=sys.stderr)
    return 1


def show_result(result: dict) -> None:
    """What happened in a run that reached the end."""
    if not result["flagged"]:
        print(f"Quiet run: the newest interval ({result['newest_interval']}) is not 2+ agents short.")
    elif result["decision"] == "reject":
        print("Rejected: nothing was sent.")
    elif result.get("sent"):
        print("Sent to Telegram.")
    shown = LOG_FILE.relative_to(PROJECT) if LOG_FILE.is_relative_to(PROJECT) else LOG_FILE
    print(f"Logged to {shown}")


def cmd_run(graph, args) -> int:
    """run: from the start to the approval pause, then exit. Nobody has to be at the keyboard."""
    run_id = new_run_id()
    try:
        result = start_run(graph, run_id, args.csv, args.dry_run)
    except Exception as error:
        return report_failure(graph, run_id, error, args.dry_run)
    # A paused run returns its interrupt() value under "__interrupt__".
    if "__interrupt__" in result:
        print(f"Waiting for approval. Run id: {run_id}")
        print(f"To review it: .venv-langgraph\\Scripts\\python langgraph_briefing\\briefing_graph.py resume {run_id}")
        return 0
    show_result(result)  # a quiet run has nothing to approve and is already finished
    return 0


def cmd_resume(graph, args) -> int:
    """resume <run_id>: show the saved draft and number check, then approve, edit or reject."""
    draft = waiting_for_approval(graph, args.run_id)
    if draft is None:
        print(f"Run {args.run_id} is not waiting for approval. "
              "The pending command lists the runs that are.", file=sys.stderr)
        return 1
    if draft["expired"]:
        try:
            expire_run(graph, args.run_id)
        except Exception as error:
            return report_failure(graph, args.run_id, error, draft["dry_run"])
        minutes = int(EXPIRE_AFTER.total_seconds() // 60)
        print(f"Run {args.run_id} expired: it paused at {draft['paused_at'].astimezone():%H:%M}, "
              f"more than {minutes} minutes ago, so its briefing is out of date. "
              "Nothing was sent. Logged as expired.", file=sys.stderr)
        return 1
    answer = ask_person(draft)
    try:
        result = resume_run(graph, args.run_id, answer)
    except Exception as error:
        return report_failure(graph, args.run_id, error, draft["dry_run"])
    show_result(result)
    return 0


def cmd_pending(graph, args) -> int:
    """pending: one line per run waiting for approval."""
    runs = pending_runs(graph)
    if not runs:
        print("No runs are waiting for approval.")
    for run in runs:
        dry = "  (dry run)" if run["dry_run"] else ""
        expired = "  (expired: resume will refuse it)" if run["expired"] else ""
        print(f"{run['run_id']}  interval {run['newest_interval']}  {run['number_check']}{dry}{expired}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Intraday staffing briefing as a LangGraph graph")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run until the approval pause, print the run id, exit")
    run.add_argument("--csv", default=str(DATA_FILE), help="interval file to read")
    run.add_argument("--dry-run", action="store_true",
                     help="print the briefing at the end instead of sending it (Claude is still called)")
    resume = commands.add_parser("resume", help="show a paused run's draft, then approve, edit or reject")
    resume.add_argument("run_id", help="the id that run printed, or one from pending")
    commands.add_parser("pending", help="list the runs waiting for approval")
    commands.add_parser("draw", help="print the graph as a Mermaid diagram")
    args = parser.parse_args()

    if args.command == "draw":
        print(build_graph().get_graph().draw_mermaid())
        return 0

    handlers = {"run": cmd_run, "resume": cmd_resume, "pending": cmd_pending}
    with open_checkpoints() as checkpointer:
        return handlers[args.command](build_graph(checkpointer), args)


if __name__ == "__main__":
    sys.exit(main())
