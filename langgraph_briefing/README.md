# The briefing as a LangGraph graph

The same intraday staffing briefing as the n8n workflow, rebuilt in Python with
[LangGraph](https://langchain-ai.github.io/langgraph/). It reads the same synthetic data, uses the
same gap maths and the same prompt from `prompts/briefing.md`, and writes the same log columns.

Two things are new:

- **Claude's numbers are checked.** Every number in the briefing must appear in the flagged data.
  A wrong number gets Claude one more try; a second wrong draft is replaced by a template built
  straight from the data.
- **The graph pauses before anything is sent to Telegram.** A person reads the draft and the result
  of the number check, then chooses approve, edit or reject. In n8n this was the optional Stage 5
  approval step, and it was never built. The paused run is saved in a SQLite file, so the program
  can end and the approval can happen later, even after a restart.

## The graph

```mermaid
flowchart TD
    START([start]) --> load_data
    load_data --> find_gaps
    find_gaps --> flag_newest
    flag_newest -. "2+ short" .-> write_briefing
    flag_newest -. "quiet" .-> log_run
    write_briefing --> check_numbers
    check_numbers -. "wrong number, 1st draft" .-> write_briefing
    check_numbers -. "passed, or template" .-> human_review
    human_review -. "approve / edit" .-> send_telegram
    human_review -. "reject" .-> log_run
    send_telegram --> log_run
    log_run --> END([end])
    style human_review fill:#ffe9a8,stroke:#b38600
    style check_numbers fill:#d6f0dd,stroke:#2e7d4f
```

Dotted arrows are conditional edges: a small function decides which way to go.
`python langgraph_briefing/briefing_graph.py draw` prints the diagram LangGraph builds from the code.

## Three ideas before the nodes

| LangGraph | What it is | Closest thing in n8n |
| --- | --- | --- |
| **State** | One Python dict for the whole run (`BriefingState`). Every node can read all of it. | The items flowing between nodes, plus `$('Node name')` to look back at earlier nodes |
| **Node** | A plain Python function: state in, *only the changed keys* out. LangGraph merges them into the state. | A node on the canvas |
| **Edge** | Which node runs next. A conditional edge calls a function that returns a node name. | A connection; the If node for a conditional one |

The main difference from n8n: in n8n each node gets a *list of items* from the node before it. In
LangGraph there is one shared state, so `log_run` can read `flagged` and `input_tokens` directly
instead of reaching back with `$('Sort').isExecuted`.

## Node by node

### 1. `load_data`  (n8n: Read/Write Files from Disk + Extract from File)
Opens the CSV and turns each line into a dict, like `{"interval_start": "11:00", "actual_contacts": "180", ...}`.
The values are still text at this point, just like after n8n's Extract from File.
Returns `{"rows": [...]}`.

### 2. `find_gaps`  (n8n: Code node, `scripts/staffing_gap.js`)
The same calculation, line for line:
required agents = actual contacts x AHT seconds / 1800 / 0.85, gap = logged in - required, and the
cause (adherence, volume, both, or none). Two details keep it identical to the JavaScript:
- `to_number()` plays the part of `Number()`, and stops with a clear error on a bad value.
- `round1()` rounds .5 up like `Math.round`. Python's own `round()` rounds .5 to the nearest even
  number, which could have given a different answer from n8n on some values.

Checked: on the full-day file, all 30 intervals come out identical to the Code node's output.
Returns `{"intervals": [...], "newest_interval": "21:30"}`.

### 3. `flag_newest`  (n8n: Filter + Sort)
Keeps the newest interval only if it is 2 or more agents short (`gap <= -2`), sorted worst first.
So a problem is reported once, not every 30 minutes for the rest of the day (your Stage 4 decision).
Returns `{"flagged": [...]}`. The list is empty on a quiet run.

### Conditional edge `route_after_flag`  (n8n: If)
Not a node, just a function: `flagged` has something in it, so go to `write_briefing`; empty, so go
straight to `log_run`. Quiet runs never call Claude, so they cost nothing, as before.

The n8n bug where Sort crashed on an empty item can't happen here: an empty list sorts fine, and the
decision is made on the list itself, not on "does the first item have a gap field".

### 4. `write_briefing`  (n8n: Aggregate + Message a model)
Builds the same user message as the n8n node (date, then the flagged intervals as JSON between
`<intervals>` tags) and sends it to Claude Haiku 5.5 with the system message **read from
`prompts/briefing.md`**. Both versions use that one prompt file, so a prompt fix only has to be made once.

Two Stage 3 lessons are built in: the token limit stays at 1500, and if Claude's reply has no text
(for example the thinking used up the whole budget) the node raises an error instead of passing on
an empty briefing.

This node has a **retry policy**: 3 tries, 5 seconds apart, like n8n's "Retry on fail". One
improvement: n8n retried every error, so your broken-key test tried a wrong key three times. Here
`is_temporary()` only retries errors that can fix themselves (no connection, rate limit, server error).
A wrong key fails at once.

On a second draft (see `check_numbers`), the message also holds Claude's first draft and names the
numbers that were wrong. The tokens of both drafts are added up for the log.

### 5. `check_numbers`  (new: checking Claude's numbers)
The prompt tells Claude to use only numbers from the data. In Stage 3 you checked that by reading
three runs by hand. This node checks it on every run:

1. It pulls every number out of the briefing with a regular expression. Dates (`2026-11-23`) and
   times (`11:00`) are taken whole first, so `11:00` is one value, not the numbers 11 and 00.
2. It looks each one up in the flagged intervals: the date, the interval start, every number field,
   and the count of flagged intervals (for "1 interval short"). Number fields count without their
   minus sign, because the prompt asks for the gap as `8.3`, not `-8.3`.
3. Anything it can't find is a mismatch.

| Result | Next node | Line the reviewer sees |
| --- | --- | --- |
| First draft passes | `human_review` | `Number check: passed. Every number is in the flagged data.` |
| First draft has a mismatch | `write_briefing` again, with the wrong numbers named | (none yet) |
| Second draft passes | `human_review` | `Number check: passed on the second draft. The first draft had numbers not in the data: 7.1.` |
| Second draft has a mismatch too | `human_review`, with Claude's text replaced by the template | `Number check: FAILED twice (not in the data: 6.4). Claude's briefing was replaced with the numbers-only template.` |

The numbers-only template, for the 11:00 interval:

```
Staffing briefing 2026-11-23: 1 interval short.
11:00 - 8.3 agents short (adherence and volume): 27 logged in, 35.3 needed, 30 scheduled; 180 contacts, 150 forecast.
Numbers only: the written briefing failed the number check twice.
```

It suggests no action, because choosing the action wording is Claude's job. The reviewer can add
one with edit.

What the check can't see: it confirms that every number *appears* in the data, not that it sits
next to the right label. If Claude wrote "35.3 agents short" (the required agents, not the gap), 35.3
is in the data and the check passes. Numbers written as words ("one interval") are not checked
either. The reviewer is still the last check.

### Conditional edge `route_after_check`
A mismatch in the first draft goes back to `write_briefing`; everything else goes to `human_review`.
This is the graph's only loop. `MAX_DRAFTS = 2` ends it after one retry, so a stubborn mistake
can't keep calling Claude (and spending money).

### 6. `human_review`  (new: the interrupt)
This is the pause. The node calls `interrupt({...draft...})`, and three things happen:

1. LangGraph stops the run and saves the whole state in the **checkpointer**: the SQLite file
   `logs/checkpoints.db` (see "Where paused runs wait" below).
2. `graph.invoke(...)` returns to the caller with the draft under the key `"__interrupt__"`. The
   `run` command prints the run id and exits.
3. The run waits until someone calls `graph.invoke(Command(resume=answer), config)` with the same
   run id. That is the `resume` command, maybe in a new PowerShell window, but within 30
   minutes (see "Runs that wait too long" below). Then `interrupt()` returns `answer`, and the
   node carries on.

`resume <run_id>` shows the saved draft, then the number check line, and asks
`[a]pprove and send, [e]dit, or [r]eject?`. Edit replaces the briefing text with what you type.
Edited text is not number-checked again: it is the reviewer's own.

One trap to know: **on resume, LangGraph runs the node again from its first line.** It does not
continue in the middle of the function. That is why nothing in `human_review` comes before
`interrupt()`: if it sent or logged something there, that would happen twice.

Why a node with `interrupt()` and not `interrupt_before=["send_telegram"]` when compiling: both pause
before sending, but `interrupt()` can also hand a value back (approve, reject, or edited text), and
the pause lives in the graph itself, not in how it is started.

### Conditional edge `route_after_review`
Approve or edit: go to `send_telegram`. Reject or expired: go to `log_run`, nothing is sent.

### 7. `send_telegram`  (n8n: Send a text message)
Posts the briefing through the Telegram Bot API, using `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`
from the environment. Same retry policy as `write_briefing`. For a run started with `run --dry-run`,
it prints the message instead and logs `sent: no`. The dry-run choice is saved with the run, so
`resume` remembers it.

### 8. `log_run`  (n8n: Make log line + Convert to File + Write File to Disk)
Appends one line to `logs/langgraph_runs.csv` with the same columns as `logs/runs.csv`:
run_time, status, newest_interval, flagged, sent, input_tokens, output_tokens, error_node.
Status is `ok`, `error` (see below), or `expired` for a run nobody approved within 30 minutes.
It is a separate file so the n8n log and its daily summary stay unchanged.
`python scripts/summarise_log.py logs/langgraph_runs.csv` summarises it, with expired runs
counted separately.

### When something fails  (n8n: the Error workflow)
The `run` and `resume` commands both wrap the graph in `try/except`. After a failure,
`graph.get_state(config).next` says which node was running when it broke (the checkpointer saved
the step before it). That name goes into the log's `error_node` column and into a Telegram alert,
like "failed at node: send_telegram".

## Where paused runs wait (the SQLite checkpointer)

The first version used `InMemorySaver`, which kept the saved states in memory. They were gone
when the program ended, so the person had to approve in the same program, at the keyboard. Now
`open_checkpoints()` opens a `SqliteSaver`, which writes the same saved states to
`logs/checkpoints.db`. The graph code doesn't change. Only the place the states are kept changes.

- **Run id.** In LangGraph this is the `thread_id`: the name the checkpointer files a run's saved
  states under. `new_run_id()` makes ids like `run-20261202-095006-a3f1`: the start time plus 4
  random characters, so two runs started in the same second can't get the same id.
- **`pending`** goes through every saved state in the file (`checkpointer.list(None)`) and keeps the
  runs whose latest state is paused by `interrupt()`. Quiet, finished and failed runs aren't listed.
- **`resume` never calls Claude again.** It runs only `human_review` and the nodes after it. The
  briefing, the number check and the token counts come out of the file. A test checks this: it
  pauses a run, closes everything, builds a brand-new graph on the same file (like a restart),
  and resumes with a fake Claude that fails the test if it is called.
- **The log line is written when a run ends**, so for a paused run that is at `resume`, with that
  time as `run_time`. A run that is never resumed is never logged.
- **The file is never committed.** It holds the briefings and this PC's folder path. It sits in
  `logs/`, which is git-ignored, and `.gitignore` also ignores `*.db` files anywhere.
- **To start empty**, delete `logs/checkpoints.db`. Runs still waiting for approval are lost.
- **SQLite locks the file while it lists.** `pending_runs()` collects all the run ids first and
  only then reads each run's state. Reading a state inside the listing loop waits forever.

## Runs that wait too long (30-minute expiry)

A briefing is about the newest 30-minute interval. Once the next interval's data is in, it is out
of date, so a paused run can be approved for 30 minutes (`EXPIRE_AFTER`) and no longer.

- **How old is a run?** `waiting_for_approval()` reads `created_at` from the run's saved state:
  the moment it paused, in UTC. It compares that with `utc_now()`. Exactly 30 minutes still counts;
  30 minutes and one second is expired.
- **`resume` refuses an expired run.** It doesn't show the draft or ask anything. It says when the
  run paused and that nothing was sent, then exits with code 1.
- **And marks it expired in the log.** `expire_run()` resumes the run with the answer
  `{"action": "expire"}`. `human_review` turns that into the decision `expired`,
  `route_after_review` sends it to `log_run` like a reject, and `log_run` writes status `expired`,
  with the tokens the draft cost. Because this really ends the run, `pending` stops listing it,
  and a second `resume` says it is not waiting instead of logging it twice.
- **`pending` still lists an expired run until someone resumes it**, marked
  `(expired: resume will refuse it)`. `pending` only reads; it never writes to the log.
- **The tests set the clock.** `utc_now()` is its own function so a test can make it return
  "paused time + 31 minutes" without waiting half an hour.

## How to run it

One-time setup, from the project folder in PowerShell:

```powershell
python -m venv .venv-langgraph
```

```powershell
.venv-langgraph\Scripts\python -m pip install -r langgraph_briefing\requirements.txt
```

The tests need no keys and no network (Claude and Telegram are replaced by fakes):

```powershell
.venv-langgraph\Scripts\python -m unittest discover -s langgraph_briefing -v
```

For a real run, put the keys in the environment **for this PowerShell window only**. They are never
written to a file. The n8n credential can't be read back out of n8n, so use a separate Anthropic key
(for example `langgraph-local`, with a low spend limit):

```powershell
$env:ANTHROPIC_API_KEY = [Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'Anthropic key')).Password
```

Make data where the newest interval is short, then start a dry run. It calls Claude, pauses
before sending, prints a run id and exits:

```powershell
python scripts/make_intraday_data.py --interval 11:00
```

```powershell
.venv-langgraph\Scripts\python langgraph_briefing\briefing_graph.py run --dry-run
```

List the runs waiting for approval, at any time, from any PowerShell window:

```powershell
.venv-langgraph\Scripts\python langgraph_briefing\briefing_graph.py pending
```

Review one: it shows the draft and the number check, then asks approve, edit or reject. Put the
run id from `run` or `pending` in place of `<run_id>`. This doesn't call Claude, so it doesn't
need the Anthropic key. A dry run prints the message instead of sending it. Do it within 30
minutes of `run`: after that the run has expired, and `resume` refuses it.

```powershell
.venv-langgraph\Scripts\python langgraph_briefing\briefing_graph.py resume <run_id>
```

To send for real, also set the Telegram values. Get the chat ID from the Telegram node in n8n, and
the bot token from @BotFather (`/mybots`, your bot, API Token), because n8n doesn't show saved
credentials again.

```powershell
$env:TELEGRAM_BOT_TOKEN = [Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'Telegram bot token')).Password
```

```powershell
$env:TELEGRAM_CHAT_ID = Read-Host 'Telegram chat ID'
```

Check Telegram on its own first. This sends a test message and doesn't call Claude. If it fails,
the last line gives Telegram's reason, for example `Bad Request: chat not found` (a typo in the chat ID):

```powershell
.venv-langgraph\Scripts\python -c "import sys; sys.path.insert(0, 'langgraph_briefing'); import briefing_graph as bg; bg.post_to_telegram('Test from the LangGraph briefing')"
```

Then start a real run, and `resume` it with the run id it prints. The briefing is sent at
`resume`, so that window needs the Telegram values. The `run` window only uses them for the error
alert if something fails:

```powershell
.venv-langgraph\Scripts\python langgraph_briefing\briefing_graph.py run
```

Afterwards, bring back the full-day data file (the tests expect it):

```powershell
python scripts/make_intraday_data.py
```

## n8n and LangGraph side by side

| | n8n | LangGraph |
| --- | --- | --- |
| Building | Drag nodes on a canvas | Write Python functions and connect them in `build_graph()` |
| Seeing a run | Every node's input and output in the UI | Print statements, or LangSmith/LangGraph Studio (not set up here) |
| Data between steps | A list of items per node | One shared state dict |
| Branching | If node | Conditional edge (a function that returns a node name) |
| Retries | "Retry on fail" on the node, every error | `RetryPolicy` on the node, with `retry_on` to pick which errors |
| Checking Claude's numbers | A prompt rule, and reading 3 runs by hand (Stage 3) | `check_numbers` on every run: one retry naming the wrong numbers, then a numbers-only template |
| Human approval | Telegram "send and wait for response" (not built) | `interrupt()` + a SQLite checkpointer: `run` pauses and exits, `resume <run_id>` approves later, even after a restart, within 30 minutes; older runs expire and are logged as `expired` |
| Where a paused run waits | n8n's own database (not built here) | `logs/checkpoints.db`, git-ignored; `pending` lists what is waiting |
| Schedule | Schedule Trigger | Not included, but now possible: a scheduled `run` (Windows Task Scheduler, for example) pauses and exits, and a person runs `pending` and `resume` later |
| Credentials | Stored in n8n | Environment variables for the session |
| Testing | Pinned data, manual runs | Unit tests with fakes, no keys needed |
