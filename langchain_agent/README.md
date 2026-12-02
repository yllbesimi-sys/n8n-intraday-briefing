# Questions about the data, with a LangChain agent

A small agent that answers plain-English questions about the same synthetic interval data:
"which intervals were short today?", "how bad was 11:00?", "what was the forecast at 14:00?".
It is built with LangChain's `create_agent`, in [`interval_agent.py`](interval_agent.py).

The n8n workflow and the [LangGraph briefing](../langgraph_briefing/README.md) do a fixed job: the
same steps, in the same order, on every run. A question is different. "How bad was 11:00?" needs
the gap for one interval; "what happened between 10:00 and 12:00?" needs a range. So here Claude
decides which steps to take, from a small set of tools, and code still does all the maths.

## How an agent works

`create_agent` builds a loop:

```mermaid
flowchart LR
    Q([question]) --> M["Claude<br/>(model node)"]
    M -- "wants a tool" --> H{"guarded tool?"}
    H -- "no" --> T["run the tool<br/>(tools node)"]
    H -- "send_to_telegram" --> P["pause: a person<br/>approves, edits or rejects"]
    P -- "approve / edit" --> T
    P -- "reject" --> M
    T -- "tool result" --> M
    M -- "no tool: the answer" --> A([answer])
    style P fill:#ffe9a8,stroke:#b38600
```

1. Your question goes to Claude, with the system prompt and a description of each tool.
2. Claude either answers, or asks for a tool call, like `calculate_gaps(start="11:00")`.
3. The tool runs in Python, and its result goes back to Claude.
4. Back to step 2, until Claude answers without asking for a tool.

Underneath, this is a LangGraph graph with two nodes (model and tools) and a loop between them.
`create_agent` writes that graph for you. In `langgraph_briefing/` you wrote every node and edge
yourself.

## The three tools

| Tool | What it does | Needs approval? |
| --- | --- | --- |
| `lookup_intervals(start, end)` | Returns the rows of `data/intraday_2026-11-23.csv` as they are in the file. Read-only: it only opens the file for reading, and the file is fixed in code, so Claude can't choose another one. | No |
| `calculate_gaps(start, end, only_short)` | Agents needed, gap and cause per interval, calculated by `find_gaps()` from `langgraph_briefing/briefing_graph.py`, the same maths as the n8n Code node. `only_short=true` keeps the intervals 2 or more agents short, worst first (`flag_intervals()`, the n8n Filter + Sort rule). | No |
| `send_to_telegram(text)` | Posts a message with `post_to_telegram()` from the LangGraph version. | **Yes, every time** |

A tool is a normal Python function with the `@tool` decorator. LangChain sends Claude the function
name, the docstring and the arguments (with the descriptions under `Args:`), so the docstrings are
written for Claude: they say exactly what comes back, for example that a gap of `-8.3` means 8.3
agents short.

Times can be written `11:00` or `9:30`. A time that isn't in the file, or isn't a time at all, gets
a plain answer back ("No intervals for 23:00. The file has 07:00 to 21:30, every 30 minutes."),
so Claude can correct itself instead of the program crashing.

**The maths stays in code.** The system prompt tells Claude never to calculate anything and to use
only numbers from tool results; `calculate_gaps` returns the numbers ready to quote. This is a
prompt rule, not a check like `check_numbers` in the LangGraph version: nothing verifies the numbers
in Claude's answer. For a message that leaves the program, the approval step is the check.

## Approval before sending: `HumanInTheLoopMiddleware`

Middleware hooks into the agent loop. `HumanInTheLoopMiddleware` looks at every tool call Claude
asks for, before it runs:

```python
HumanInTheLoopMiddleware(interrupt_on={
    "lookup_intervals": False,   # runs straight away
    "calculate_gaps": False,     # runs straight away
    "send_to_telegram": {"allowed_decisions": ["approve", "edit", "reject"], ...},
})
```

When Claude asks for `send_to_telegram`, the middleware calls LangGraph's `interrupt()`, the same
pause as `human_review` in the LangGraph version. `agent.invoke(...)` returns with the request
under `"__interrupt__"`, and nothing has been sent. `ask()` shows you the message and asks
`[a]pprove and send, [e]dit, or [r]eject?`, then resumes with
`Command(resume={"decisions": [...]})`:

- **approve**: the tool runs with Claude's text.
- **edit**: the tool runs with your text. Claude's original call stays in the chat history, and
  the tool result starts with a note that a reviewer replaced it, so Claude knows what was sent.
- **reject**: the tool doesn't run. Claude is told you rejected it and not to try again unless asked.

If Telegram fails (for example `Bad Request: chat not found`), the reason goes back to Claude as the
tool result, and Claude tells you. Asking again means a new approval.

A paused agent waits in an `InMemorySaver`, in memory. That is enough here: you approve right away,
in the same program. The LangGraph briefing needed a SQLite file because its approval can happen
later, from another window.

## How to run it

The agent uses the LangGraph version's virtual environment. One-time setup, from the project folder
in PowerShell (if `.venv-langgraph` already exists, only the second command is needed):

```powershell
python -m venv .venv-langgraph
```

```powershell
.venv-langgraph\Scripts\python -m pip install -r langchain_agent\requirements.txt
```

The tests need no keys and no network. Claude is replaced by a fake chat model that plays a script
(ask for this tool, then answer that), and Telegram by a fake that only remembers what it got:

```powershell
.venv-langgraph\Scripts\python -m unittest discover -s langchain_agent -v
```

For a real run, put the Anthropic key in the environment for this PowerShell window only. It is
never written to a file:

```powershell
$env:ANTHROPIC_API_KEY = [Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'Anthropic key')).Password
```

Ask one question:

```powershell
.venv-langgraph\Scripts\python langchain_agent\interval_agent.py "which intervals were short today?"
```

Or start a chat, where follow-ups like "send that to Telegram" know what "that" is. An empty line
ends it:

```powershell
.venv-langgraph\Scripts\python langchain_agent\interval_agent.py
```

To let it send, also set the Telegram values, as for the LangGraph version:

```powershell
$env:TELEGRAM_BOT_TOKEN = [Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'Telegram bot token')).Password
```

```powershell
$env:TELEGRAM_CHAT_ID = Read-Host 'Telegram chat ID'
```

Cost: same model (Claude Haiku 5.5) and the same 1500-token cap per Claude call as the briefing.
A question takes at least two Claude calls (one to ask for a tool, one to answer), and every call
sends the tool descriptions and the chat so far, so a question costs more than one briefing.

## What the tests check (21 tests)

- The tools on their own: one interval, a range, the whole day, bad times, and the 11:00 numbers
  (35.3 needed, 8.3 short, adherence and volume).
- `only_short=true` gives exactly 11:00, 10:30 and 17:30, in that order: Stage 2's "done when".
- `calculate_gaps` calls `find_gaps()` from `langgraph_briefing` and returns exactly its output.
- Read-only: the tools have no file argument, and the data file is byte-for-byte the same after.
- The agent: a gap question runs `calculate_gaps` without a pause, and Claude's next turn sees the
  result; a send pauses with nothing sent; approve sends once, edit sends your text, reject sends
  nothing; a Telegram error goes back to Claude.
- Claude gets the three tools and the system prompt (date, "never calculate").
- The model settings: Haiku 5.5, 1500 tokens, no temperature (Haiku 5.5 rejects non-default values).
- No `ANTHROPIC_API_KEY`: the program stops with a clear message before calling Claude.

Checked the other way too: with `send_to_telegram` set to `False` in `interrupt_on`, the approval
tests fail.

## Real run

One chat with Claude Haiku 5.5 and Telegram, on the full-day data:

- **About 11:00:** 8.3 agents short, 35.3 needed, 27 of 30 scheduled agents logged in, 180
  contacts against 150 forecast, adherence and volume. Every number matches `calculate_gaps`.
- **"what was the forecast 14:00?":** 130 contacts, and 130 actual, as in the file.
- **Sending:** the 11:00 summary paused for approval, was approved, and arrived in Telegram. A
  14:00 message was rejected: nothing was sent, and Claude said it would not retry unless asked.
  Asked again and approved, it arrived.

Not tried yet: "which intervals were short today?", a question the tools can't answer (the total
shortage for the day, which Claude should refuse to add up itself), and the edit decision.
