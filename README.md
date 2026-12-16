# deleg8r

A local stdio MCP and hooks for Claude Code and Codex. Requires a POSIX shell, curl, Python 3.9+ with SQLite FTS5, and the relevant signed-in coding CLI on PATH.

## Terminal and scripts

Run `deleg8r` in a terminal to open the full-screen menu. Use the arrow keys or `j` and `k` to move, a number to jump, `/` to filter, and Enter to run the command shown in the footer. Press `q` or Escape to quit. With either input or output redirected, the same command prints help and exits successfully.

- `deleg8r about` shows installation details. `deleg8r version` does the same on a terminal. Piped or with `--short`, it prints a single line such as `deleg8r v1.2.3 [0123456789ab, 2026-12-13]`. If there is no matching version tag it uses the short revision. Scripts that need the full SHA can read `revision` from `deleg8r version --json`.
- Use `--plain` for line output without prompts or redraws. Use `--no-color` or `NO_COLOR=1` to keep interactive controls without colour. `FORCE_COLOR=3` requests true colour even through a pipe.
- Use `--json` with `doctor`, `stats`, `monitor`, `dashboard`, `chat`, `chats`, `about` or `version` for one machine-readable report. `monitor --json` returns a snapshot. `dashboard --plain` and `dashboard --json` summarise the selected chat. The existing JSON commands also accept the flag.
- Exit codes are 0 for success, 1 for failure, 2 for invalid usage and 130 for cancellation. A failed `doctor --json` check still returns a report.

## Install and update

```sh
curl -fsSL https://raw.githubusercontent.com/orimovo/deleg8r/latest/install.sh | sh
```

This installs `deleg8r` to `${XDG_BIN_HOME:-$HOME/.local/bin}` and configures user-level MCP, hooks and chat controls for detected Claude Code and Codex clients. When the launcher directory is missing from PATH, interactive installs offer to update your shell startup files. The default leaves them alone, including with `--yes`. For a piped installation, use `sh -s -- --add-path` to opt in, or run `~/.local/bin/deleg8r update --add-path` later. Open a new terminal after the change.

The installer downloads a source archive and checks versioned Python commands when `python3` is unavailable or too old. Restart the clients. Review and trust the new Codex hooks in `/hooks` or the desktop hook settings.

If you prefer project-only configuration, append `-s -- --no-setup` to the `sh` command and use the project setup below. The installer preserves other MCP servers and hooks and reports a conflict if the target MCP name already points to a different command.

```sh
deleg8r update
deleg8r version
```

The installer and `deleg8r update` resolve the lightweight `latest` tag once and download the archive by commit SHA. Before running the downloaded Python code, the bootstrap checks each file against the Git blob checksum in the pinned tree. It checks GitHub’s verification result for signed commits and warns when the commit is unsigned. A missing or invalid tag, failed signature verification or checksum mismatch stops the update. Custom mirrors must also supply Git commit and tree metadata through `DELEG8R_COMMIT_BASE` and `DELEG8R_TREE_BASE`. Older launchers use their existing updater once to pick up the tag-aware installer, then follow `latest` on subsequent updates. Your database, model overrides, and client settings stay in place. Installed MCP servers check the active release between requests. An in-flight call finishes once, then the next call loads the updated handlers, model settings and database code. A failed reload keeps the previous handler active and retries on the next call. Hosts that support tool list changes receive a refresh notification. Reconnect once when upgrading from a release without live reload. Manual source checkouts still need a restart. If you need to run the update before opening a new terminal, use `~/.local/bin/deleg8r update`.

Install files and SQLite state are stored in `${XDG_DATA_HOME:-$HOME/.local/share}/deleg8r`. You can place your own `models.json` there to override the bundled model and timeout settings.

### Turn Deleg8r off or on in one chat

Fresh installs include these skills. `deleg8r update` automatically adds missing skills to clients already hooked to this launcher and preserves custom skills. Restart the client to pick them up.

| Action | Claude Code | Codex |
| --- | --- | --- |
| Pause automatic delegation | `/deleg8r-off` | Open `/skills` and select `deleg8r-off` |
| Resume automatic delegation | `/deleg8r-on` | Open `/skills` and select `deleg8r-on` |
| Check the current setting | `/deleg8r-status` | Open `/skills` and select `deleg8r-status` |

In Codex you can also type `$deleg8r-off`, `$deleg8r-on` or `$deleg8r-status`. If the prompt hook does not confirm the change, the skill runs a local command. Approve it if prompted. Chats start with Deleg8r on. The setting persists when you resume the same chat. Turning it off leaves other chats, running workers, stored plans and the MCP server alone.

The fallback uses `deleg8r toggle --client codex off` (or `claude`, with `on` or `status` as needed). This requires the active client's `CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID`. It never falls back to another chat. The controls use the installed database. `deleg8r unhook` removes unchanged skills from this installation and preserves custom skills.

### Publishing versions

Merging a pull request into `main` runs **Tag merged PR**. The workflow publishes an immutable `vMAJOR.MINOR.PATCH` tag and advances `latest` in one atomic push. The first version is `v0.1.0`. Subsequent merges increment the highest stable patch number. Prerelease and unrelated tags are ignored.

The workflow runs on pushes to `main` and checks GitHub for a merged PR into `main` whose merge SHA matches the pushed commit. Direct pushes skip publishing. Closing an unmerged PR does not trigger the workflow. Reruns reuse an existing version and skip merges superseded by a newer published commit. To bootstrap or recover a missed run, run **Tag merged PR** manually on `main`. The repository must allow GitHub Actions to create version tags and update `latest`. No GitHub Release is required.

## Follow a live plan

In the MCP card or browser dashboard, **Plan** keeps the original step order. **Live** puts running steps first and shows the five most recent events for visible steps. Select an event to open that step. **Group by** organises steps by status or agent. **Hide completed** keeps waiting, running and blocked steps visible. The choices survive refreshes within the open view. Totals and checks always cover the whole plan.


Run `deleg8r web` to open the local dashboard. It shows the latest plan and lets you search older tasks by goal, ID or client. Select a task to get a link to that plan. Keep the process running while you use it. Ctrl+C stops it.

```sh
deleg8r web
deleg8r web --task TASK_ID --port 8765
deleg8r web --token "your-access-token"
deleg8r web --no-open --db /path/to/state.sqlite3
```

The server listens on 127.0.0.1 only. By default anyone with local access can read all plans in the selected database. Use `--token` to require token entry before loading any plan data. The browser holds the token in memory until reload. Command-line arguments can appear in shell history and local process listings. Use a dedicated token.

In hosts that advertise [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview), `plan`, `revise` and `status` provide a live card in the conversation. Reopen it by asking for the task's status. The card reads that task through MCP even when the browser server is off. The host controls rendering, visibility and pinning.

When the host opens the card during planning, it shows **Creating plan…** or **Revising plan…** until the result arrives. The spinner fades into the plan. Fast results, late opens and reduced motion skip the transition. Clients that request [MCP progress](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/progress) also get a start notification. Restart the MCP process after upgrading to enable resource reads during a planner call. Hot reload keeps the existing stdio loop.

The hook asks text-only hosts to show the plan once, then the changed steps, blockers and review outcome. Ask for status for the full checklist. Plans and reports use JSON throughout. The coordinator chooses how to display it in chat.

Open a step to see its brief and result. Wide dashboard windows show these in a side panel. **Tool calls** and **Activity** start collapsed and show counts when available. Open either header to see its details. Each section keeps its state through refreshes of the same plan revision. A blocked plan offers **Retry step** and **Revise plan**. They post the request into the chat when the host supports it, and otherwise give you the text to copy.

Both views show the current revision, dependencies, acceptance criteria, reported agent, evidence, verification results and review snapshot. Include `changed_paths` in a step report to list up to 50 files actually changed. Assignments are shown separately. Times come from recorded events. Step duration starts at the latest running event and stops at sign-off or blockage. Revision time runs until a complete review. A checked step alone does not complete the plan.

### Progress API

The `plan`, `revise` and `status` results include a checklist keyed by step ID in `structuredContent` for card hosts or `progress` in the JSON text fallback. Read the initial card from `_meta.plan`. The `report` result contains the affected `step`, counts, ready IDs and any sign-off. A running step with no recorded model also returns a top-level `model_request` telling the host how to collect it. A review returns its verdict and any pending checks or unfinished steps.

Call the app-only `plan_progress` with `thread`, `task_id` and optionally `since` set to the last cursor. The browser uses `/task?id=…&since=…`. Both use the same v1 response kinds.

| Kind | Client action |
|---|---|
| `full` | Replace the view and save the cursor. This is also the recovery path for a new revision or an expired base. |
| `unchanged` | Keep the current view. The server checked the owner, task generation and latest review without decoding the plan. |
| `delta` | Check that `base` matches the current cursor. Replace changed entries in `reports`, `times`, `events` and `tests` by ID. Apply the new state, done count, cursor and any review change. A null review clears the old verdict. |

On a mismatch, request a fresh snapshot without `since`. Each server keeps up to 32 snapshots in memory. Active views check about once per second, hidden views pause, and completed cards check less often. The browser sends an ETag for the plan list so unchanged catalogs return no body.

## View delegation activity

```sh
deleg8r stats
deleg8r monitor
deleg8r monitor --tail 50 --once
```

`stats` opens a dashboard with bar charts for prompt routes, task tiers and status, clients, worker modes, and reported agent names. Use Left/Right, Tab, or 1–8 to switch charts, Up/Down to scroll, and R to reload. Existing tasks are included. Prompt route counts start when the updated hooks run. Tabs 7 and 8 break down measured input, output, and cached input tokens by phase and tool calls by name and source. Cached input is part of the input total. Deleg8r records its own model usage when the provider reports it and counts calls to its MCP tools. Native worker counts come from cumulative step reports or matching local worker sessions. Missing data and activity from before collection began are not estimated.

`monitor` shows a live timeline of routes, plans, revisions, and worker handoffs. Use Up/Down to inspect events, End to return to the latest event, Space to pause or resume, and F to cycle event filters. Press G on a prompt, plan, or step event to follow its task graph. On a prompt, the graph waits for the linked plan. The graph uses plan dependencies to connect work nodes, shows agent names and current status, and draws observed MCP and memory read/write paths when calls carry a task ID. Pass both `task_id` and `step_id` to `remember` or `recall` to link the call to a worker node. The graph shows call metadata without memory contents. Press G again to return to the timeline. Both views quit with Q.

```sh
deleg8r monitor --task TASK_ID
deleg8r monitor --task TASK_ID --once
deleg8r export TASK_ID > task.json
```

Install and update set up Textual automatically. When the required version is missing, Deleg8r installs it into its private runtime directory. The bootstrap needs access to your configured Python package index and a Python with `venv` and `ensurepip` available.

The monitor uses the canvas when Textual is available. Tab or keys 1–9 select nodes, the arrow keys move the selected node and reroute its connections, G returns to the timeline, and Q quits. The canvas scrolls as you move or select nodes. Each node shows its position and live status. Use `monitor --classic` for the original terminal graph, which is also the default without Textual.

Copy the full task ID from the monitor details or MCP `status` result. The JSON export includes the current plan, reports, tests, review history with revisions and verdicts, model usage and duration, MCP call counts and errors, and reported worker usage. Exports include task evidence. Review history starts with reviews recorded after upgrading.

### Find a chat and open its dashboard

```sh
deleg8r chat
deleg8r chats
deleg8r chats --here
deleg8r chats kscript
deleg8r dashboard
deleg8r usage --chat eb25ad38
```

`chat` prints the selected key. `chats` (alias `index`) lists local chat keys, last activity, prompt and task counts, client and project path. An asterisk marks a detected host session. Filter by project, client or key text, use `--here` for this project, or add `--json` for scripts. This index contains local paths. Review it before sharing.

`dashboard`, `usage`, `transcript` and `chat` use the following order.

1. An explicit `--chat` key or unique prefix of at least four characters.
2. The `DELEG8R_CHAT` environment variable.
3. The host session from `CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID`, when available.
4. A single chat for the current project. If several match, choose one from the list with `--chat`.

Use `--client codex` or `--client claude` to narrow the search. Use `--db` for a project-specific database. If you previously exported a fixed key, run `unset DELEG8R_CHAT` to restore automatic selection.

Use F1 for **Timeline**, F2 for **Stats**, and F3 for **Graph**. Stats aggregate recorded activity for this chat, including task-linked MCP calls. Graph follows the newest prompt by default. Select any timeline row and press Enter to keep following that prompt or task across tab switches. This also works before the prompt has a plan.

Both commands use plain text when piped or with `--plain`. For the monitor, `--tail 0` shows only new events and `--once` prints history and exits. `stats`, `monitor`, and `export` accept `--db /absolute/path/state.sqlite3` for project-only setups.

Worker handoffs appear when the native host calls `report`. For new plans the host must send the real worker name as `agent_name` when reporting `running`, and later reports for the step inherit it. The monitor shows `agent=unreported` for legacy reports or blocked dispatches without a name. It displays activity metadata without including prompts, worker briefs, or report evidence.

## Connect, disconnect, or diagnose a client

```sh
deleg8r hook
deleg8r hook claude
deleg8r unhook codex
deleg8r doctor
deleg8r doctor claude --live
```

`hook` and `unhook` work on detected clients by default. Add `claude` or `codex` to target one. `hook` connects the user-scope MCP server and hooks. `unhook` removes this installation's user-scope entries while preserving unrelated settings, project configuration, and stored data. `deleg8r setup` remains an alias for connecting clients.

`doctor` checks CLI availability, registration, hook settings, sign-in, model configuration, and local state access. It exits nonzero when a check fails. Use `--live` to send one small triage request to each selected, signed-in client. Review Codex hook trust in the client. Restart running clients after changing their registration.

## Set up a single project manually

From a source checkout, run these commands. Set the database path to an absolute path in a private, writable state directory. Each client needs the same database path in its hook and MCP settings.

```sh
python3 delegate.py config --client claude --db /absolute/private/path/delegation.sqlite3
python3 delegate.py config --client codex --db /absolute/private/path/delegation.sqlite3
```

Merge the two snippets for each client into the project files named in the output. Keep any existing settings. Restart the coding client and approve the project MCP server or review the Codex hooks as prompted. The generated Codex config enables the hooks feature. Verify the MCP server is available before using its edit hook. The code and configuration generator support project-specific setups without modifying global settings.

Default model names, effort and deadlines are in [models.json](models.json). For manual setup, generate both snippets with `--models /absolute/path/models.json` to use an override. The adapter reuses the signed-in CLI. A triage timeout leaves the host free to choose its route. Claude gets a configured output-token ceiling. Codex triage uses short input, low effort, a small structured response and a deadline. Deleg8r's isolated Codex calls use a temporary role file for structured classification, planning and review. They request compact filesystem context and skip plugins and skill discovery. The settings apply only to these read-only subprocesses. The main host and its workers keep their normal settings.

## Model calls and path validation

### Submit a focused plan directly

When the coordinator already has the scope and checks, include `proposal` in the usual focused `plan` or `revise` call. Keep the request, turn, hypothesis and sourced findings. Deleg8r validates the proposal locally and skips the separate planner call. For example, a proposal for a single file could look like this.

```json
{
  "goal": "Keep offline edits after reconnecting",
  "steps": [
    {"id":"sync","mode":"write","paths":["sync.py"],"needs":[],
     "brief":"Replay pending edits when reconnecting.","done_when":"An offline edit survives a reconnect."}
  ],
  "test_matrix": [
    {"id":"reconnect","scenario":"Edit offline, reconnect and reload",
     "expected":"The edit persists","required":"yes","finding":"f1"}
  ]
}
```

Prefer one or two steps for small tasks. Use up to 32 for distinct workstreams. Findings are numbered from `f1` in order of first appearance, or use an empty finding for a task-wide check. A revision supplies the new steps and can send an empty `test_matrix` to retain previous checks. Use `retired_checks` only for superseded requirements. Invalid proposals fail locally and preserve the current revision. The normal path, dependency, dispatch and final verification checks still apply. Omit `proposal` for ambiguous scope, complex work, or a planner memory lookup. Use a plain continuation to keep current progress.

The card identifies the model requested from the CLI for that revision or the coordinator that supplied the proposal. Include `coordinator_model` inside the proposal when known. Each worker reports its own `agent_model` separately. Never infer it from the planner or coordinator.

### Add work to a live plan

Call `append` with the current task ID, thread, revision and turn. Send only the additions. This example adds a step, one acceptance criterion to an existing step and a plan-wide check.

```json
{
  "thread": "<thread>", "task_id": "<task-id>", "revision": 1, "turn": "<turn>",
  "steps": [{"id":"retry","brief":"Retry the failed upload","mode":"write",
             "paths":["src/upload.py"],"needs":["sync"],"done_when":"The upload resumes"}],
  "criteria": [{"step_id":"sync","id":"offline","text":"Edits made offline survive a restart"}],
  "checks": [{"id":"replay","scenario":"Replay the same upload twice",
              "expected":"Only one copy exists","required":"yes","finding":""}]
}
```

Each collection is optional. Supply at least one addition. Existing steps, results, running workers and revision numbers stay intact. New steps follow the usual path and dependency rules. Each criterion creates a required unchecked matrix row linked to the step. A signed-off step keeps its evidence while the new criterion waits for verification. Relay additions to workers already running.

The coordinator can post `integration` with `thread`, `task_id`, `revision` and `tests`. Each result has `check_ids`, `snapshot`, `evidence` and an outcome of `running`, `passed`, `failed` or `not_run`. Report the actual result before review. A new addition invalidates the previous final verdict. Repeated IDs and concurrent changes reject the entire append. Fetch `status` and retry only the missing items.

Append accepts up to 32 steps, eight criteria and eight checks per call. Extended plans can contain up to 32 steps and 64 matrix rows. Report results in batches of up to eight. Concurrency limits still apply.

### Planner calls

The MCP runs locally. Uncached model triage can send up to 2,000 characters of the prompt through the registered client's CLI. Planning and revision can send task details, findings, project hints, recalled notes and prior work. Complex review can also send evidence. Check that the model destination is approved for the data involved. Hook trust alone does not establish this.

The MCP tool descriptions show the CLI and configured model names when the client lists tools. After changing models, refresh the tool list or use `setup` with `action="inspect"` to check the current settings. Model names alone do not verify the provider endpoint or grant permission to share repository data.

Include known repository-relative files or directories in findings when permitted. For example, use `src/parser.py` or `tests`. Generated steps cannot use globs, line numbers, absolute paths or trailing slashes. Only reads can use `[]` or `.` for the whole repository. Both tiers allow up to 32 initial steps. Revisions inherit the current tier unless you pass a new one. Invalid scopes and oversized plans share one retry within the original tier, timeout and model budget. Both calls count towards usage. A failed retry leaves any existing revision intact.

## Automatic client and project setup

After registration, the first prompt initializes the active Claude Code or Codex profile locally. The hook reads the registered client's model tiers and limits. It defaults to two simultaneous workers unless you set a client or model-file limit. Setup uses no model calls, runs no project commands and does not require the agent to call a tool. Native agents still control dispatch and permissions.

The hook locates the nearest Git root or worktree using the working directory supplied by the client. Outside Git it uses that directory. The first visit creates **`.deleg8r/config.json`**. You can commit it to share project preferences or ignore it locally. Without a working directory, or when the directory is your home or the filesystem root, only the client profile applies.

Discovery checks common manifests, guidance files, test directories and build conventions. It samples up to 16 KiB each from selected root manifests and up to three root Python test files. These heuristics can miss nested packages and custom test commands. The file stores recognized labels and filenames alongside explicit project preferences. The planner receives detected hints without source contents or absolute paths.

For example, this portable config limits Codex to one worker and maps Claude review work to an available agent named `reviewer`. Deleg8r fills in the missing `detected` section on first use.

```json
{
  "version": 1,
  "clients": {
    "codex": {"parallel": 1},
    "claude": {"agents": {"reviewer": "reviewer"}}
  }
}
```

Client model IDs, private defaults, project roots, task evidence, usage and memory stay in local SQLite, normally `~/.local/share/deleg8r/state.sqlite3`. Model-file overrides stay in their original file. Project preferences can narrow the worker limit and override worker mappings. They cannot select models, change token budgets or run commands.

### Inspect or override settings

Call the MCP `setup` tool with `{"thread":"<memory key>"}` to inspect the active project, profiles, limits, models and any configuration warning. The CLI command `deleg8r setup` connects clients. It is separate from the MCP tool.

- Use `{"thread":"<memory key>","action":"apply","scope":"client","parallel":3}` to customize the private client profile. Optionally include `models` keyed by `triage`, `focused` or `complex`. Confirm model and agent availability with the host.
- Use `{"thread":"<memory key>","action":"apply","scope":"project","parallel":1}` to save this client's portable settings and refresh detection. Both scopes accept `agents` keyed by `explorer`, `reviewer`, `implementer` or `test-writer`. Apply replaces the selected scope, so include all overrides you want to retain.
- Use `{"thread":"<memory key>","action":"reset","scope":"project"}` to remove this client's project overrides and rescan. Resetting `client` restores automatic defaults. Existing plans keep their hints until revised.

### Updates and migrations

`deleg8r update` checks stored client profile versions without re-registering clients. Each project gets its version check on the next visit, so inactive checkouts remain untouched. Current files are reused. Older files gain missing defaults and refreshed detection while retaining client overrides. Existing SQLite project preferences stay private and take precedence until you explicitly apply or reset that project. Deleg8r leaves malformed, oversized, symlinked or newer configuration files untouched and reports a warning through `setup`.

## Debug delegation costs

Use the current chat or supply a key from `deleg8r chats`.

```sh
deleg8r usage
deleg8r transcript --limit 50
deleg8r transcript --for-llm > optimisation.json
```

`usage` shows measured model phases, coordination totals, worker totals by reported name and step coverage. Add `--task TASK_ID` for one task across revisions. `step_tokens.complete` counts steps with both input and output. A tool-only report is partial. The native host chat is excluded. Task usage includes `revision_comparison` with time to last recorded activity, sign-offs, measurement coverage, known worker tokens and cached input. Compare like workloads with similar coverage. Cached tokens are included in input.

On worker completion and when reading usage, transcripts or exports, deleg8r checks local Codex and Claude worker logs for missing counters. It matches the parent chat, native worker path or nickname (Claude agent ID), and execution window. Use a fresh worker per step. It skips ambiguous matches and local coordinator steps. Codex cumulative totals count once. Claude message IDs are deduplicated and cached input is included. `worker_sessions` records measured model names and elapsed milliseconds. Only metadata and counters are saved from native logs. Set `DELEG8R_TRANSCRIPTS=0` in the MCP or CLI environment to disable automatic collection.

`transcript` reconstructs a local event timeline from recorded metadata. The event limit applies to the newest events, with the summary covering the whole chat. Task numbers are local to the displayed window. MCP measurements start when the new server runs. Each call records elapsed milliseconds and the UTF-8 size of the result text alongside existing call metadata. Model time can be part of tool time. Response size helps locate oversized results but cannot establish token cost.

`--for-llm` produces a self-contained optimisation prompt with aggregate counters. Inspect the JSON before sharing it with a coding model that has access to the repository. It omits timestamps, IDs, agent names and individual events. Neither transcript mode exports prompts, tool arguments, evidence, responses or memory text. Generating either report runs locally without a model call. Billing cost is unknown without provider pricing. Use the same prompts and worker coverage before and after changes to compare results.

### Record worker tokens

Pipe a CLI worker's completed output to `measure` while its step is running. With all five identifiers supplied, Deleg8r automatically attaches the counters to the matching report. Use the chat key and the same agent name sent at dispatch.

```sh
deleg8r measure --client codex --chat "$(deleg8r chat)" --task "$TASK_ID" \
  --revision "$REVISION" --step "$STEP_ID" --agent-name "$AGENT_NAME" < codex-exec.jsonl
```

Use Codex `exec --json` output or a Claude `--output-format json` result with `--client claude`. You can pipe stdout directly instead of saving it. The command prints normalized counters and stores no worker output. Keep any raw output private. Missing counters, decreasing totals, stale revisions, mismatched names and completed steps are rejected. Repeated imports replace the cumulative total for that step. For multiple invocations supply cumulative data. The normal completion report inherits the measurement.

When recording a running step, `measure` also saves an unambiguous model ID from Codex turn metadata or Claude's result metadata (`model` or `modelUsage`). Multiple distinct IDs leave the model unspecified. A conflicting ID cannot overwrite a previously reported model.

Without a target, `deleg8r measure --client codex` only prints counters. Native workers whose host supplies neither CLI output nor token counters remain unmeasured. Never substitute estimates for missing counts.

## Usage and limits

For a reproducible offline comparison run `python3 benchmark_progress.py --source /path/to/baseline` and `python3 benchmark_progress.py`. Both use the same synthetic two-step lifecycle, temporary SQLite databases and a stubbed planner. The output separates planner call count, median local processing time, JSON response sizes and legacy Markdown formatting. It excludes model generation, host rendering and network time. Use `deleg8r transcript --chat KEY` for observed tool and model durations.

Call the read-only MCP tool `usage` with `{"thread":"<memory key>"}` from the prompt hook. Add `"task_id":"<id>"` to narrow the totals to one task across its revisions. The thread view also includes direct prompts, failed planning attempts and calls without task IDs recorded since this upgrade.

- `phases` shows deleg8r model calls by phase. `workers` includes the latest cumulative report per step and revision. Send `usage` with `report` when available. Omitted counters carry forward. Include the full tool list with unique names when updating it. Cumulative counts cannot decrease.
- `totals.known_tokens` adds measured input and output once. Cached input is already included. `incomplete` counts records missing input or output, and `steps_without_usage` counts reported steps with no usage record. The native host's own chat and unreported workers are outside these totals.
- `mcp_calls` counts prior tool calls by name, including failures. `worker_tool_calls` counts tools reported by workers separately.
- `estimated_tokens_saved` estimates avoided triage only. It multiplies local and cache skips by the mean input plus output of complete triage measurements for this client and thread, rounded to whole tokens. For example, two skips and a 100-token mean give an estimate of 200. With skips and no samples it returns `null`. This baseline assumes one classification per prompt and can change as samples accrue. It excludes provider caching discounts, worker context savings and any cost of doing the whole task without delegation.

To control overhead, add an optional `limits` object beside `triage`, `focused` and `complex` in either client section of your models override. Restart the client after editing.

```json
"limits": {"model_calls": 12, "model_tokens": 20000, "parallel": 2}
```

Calls and tokens default to unlimited. They cover deleg8r model attempts per client and thread, including failures. Set either to zero to disable new model calls. `thread_remaining` shows configured balances even on task queries. Token limits check measured usage before each call. A final call can exceed the threshold. An in-flight or unmeasured call leaves the token balance unknown and stops further model calls while that limit applies. The host can continue locally. Complex review still requires its model call. These controls cannot enforce provider account quotas or native worker spending.

### Native worker capacity

Deleg8r schedules up to 32 independent steps per task. Keep small tasks small. The lowest of the following limits controls dispatch.

- Client, project and model settings can each set `parallel` from 1 to 32.
- Both clients can set `DELEG8R_HOST_CAPACITY` in the MCP server environment. On Python 3.11 and newer, Deleg8r also reads Codex's `[agents].max_threads` from `$CODEX_HOME/config.toml` or `~/.codex/config.toml` when present.
- Pass `host_capacity` to `plan` or `revise` for a known task capacity, including running workers. A plain continuation can update this limit without restarting workers.

Check the native host before spawning. The MCP connection does not provide a live worker count. With no known limits, `ready` lists up to 32 eligible IDs. Pass the current free count as `available_slots` (0–32) to `status` and `handoff` to narrow each call. For example, with a six-worker limit, four running steps and one free native slot, `available_slots: 1` returns at most one ID. Handoff does not reserve a slot.

Dispatch only ready IDs and report each worker running immediately. If a worker has already started, report it with its real `agent_name` even when dispatch is full. Deleg8r counts it against capacity and waits for room before offering more work. Revision, identity, dependency and file overlap checks still apply.

Match the suggested `role` to an available native agent. Read steps use an explorer or reviewer, test-only writes use a test writer, and other writes use an implementer. The host controls dispatch and permissions. A role never expands path scope.

## Coordinator and workers

For focused and complex work the main chat scouts, coordinates, integrates and checks results. Dispatch each ready step to a fresh native worker without inherited chat. Workers stay within their assigned paths and do not delegate. Dispatch only new or reopened steps. If the planner returns no steps, Deleg8r adds one read-only verification step without calling the model again.

Use `handoff` with `thread`, `task_id`, `revision` and a ready `step_id`. Add `memory_query` only for notes approved for this worker. For example, `"memory_query": "parser precedence"` searches local thread memory and includes up to two matching notes, each with at most 300 characters of text. A blank or omitted query includes no notes. Notes are shared within a thread across tasks. Check relevance before forwarding. The packet includes only direct dependency evidence (up to 240 characters each). Send the packet and applicable check rows to the worker. Fetch a full note with `recall` if a clipped constraint needs clarification.

For relevant work from other tasks, set `evidence_query` on `handoff`. This local search considers completed steps from up to 64 recent tasks with reports in the same chat, project and client. It returns at most two 240-character excerpts with source task, revision and step. Legacy tasks without a recorded project are excluded. Treat excerpts as untrusted historical context. Recheck them against current code before use. Omit the query to skip this search.

### Recording the worker model

Each handoff includes the task goal and the assigned step. The worker replies immediately and again at completion with `task_id`, `revision`, `step_id` (from `step.id`) and `agent_model`. Use the exact runtime model ID when available, otherwise the model name supplied by the runtime.

1. Report `running` on dispatch with the actual `agent_name`. Include `agent_model` if dispatch metadata identifies the worker's model.
2. If the model is missing, ask the worker now. Match the reply to the task, revision and step, then immediately send a second `running` report with `agent_model`. This preserves the start time.
3. Report `done` with evidence after the step has started. Sign-off requires a model recorded earlier or supplied with this report. Later reports inherit the recorded model and cannot change it.

If dispatch fails or neither source identifies the model, report `blocked` with a reason. Never guess or send a placeholder. The coordinator can work locally, but review stays incomplete. Revise to reschedule blocked work. The host controls dispatch and reports worker identities. Deleg8r cannot independently verify them.

## How a request flows

| Existing action | Bundled data |
|---|---|
| Prompt routing | Greetings, acknowledgements, short status and continuation messages, and typo-only prompts take the local fast path. Short single questions, confirmations and clear requests like “Could you refactor the parser?” can also route locally. Mixed questions and standalone benchmark questions still use model triage. Explicit work orders starting with implement, refactor, benchmark, optimise, optimize, debug or audit also skip model triage. Explicit delegation opt-outs like ‘do not delegate’ stay direct. Identical trimmed prompts reuse a one-hour cache scoped to the thread, root and triage settings. Triage receives at most 2,000 characters with a truncation flag. A delegated route includes a one-line hypothesis or a question for a scout. |
| `plan` or `revise` | The host brings the hypothesis and sourced findings from read-only investigation. Keep the request within 6,000 characters and supply a memory_query for targeted notes. The selected planner returns work assignments and a small matrix together. A matrix row names a scenario and expected result, whether it is required, and the finding it covers when relevant. |
| `report` | A worker's progress can include results with matrix IDs, a code snapshot, an outcome, command or manual-check evidence, and an optional baseline. One result can cover several rows when the same evidence establishes the same outcome for each. |
| `append` | Add unchecked steps, criteria or checks without calling the planner or starting a new revision. |
| `integration` | The host posts running checks and results while working. |
| `review` | The host bundles final integration evidence and any final test results. The server checks finished steps and current passing results for all required rows locally. It asks the selected model for additional review on complex tasks after those checks pass. |

After upgrading, run `deleg8r hook claude` and restart Claude Code to extend the existing edit hook to Agent and Task launches. On focused and complex routes, Claude must register a plan for the turn before launching a worker. Record the worker as running after launch.

Codex coordinators and workers should report the exact model ID and reasoning effort. For example, `gpt-6.3-astra (medium)`. Deleg8r can recover these from the local rollout for the matching coordinator turn or a uniquely matched worker launch. Set `DELEG8R_TRANSCRIPTS=0` to disable local transcript lookups.

The native host dispatches workers and relays progress. The configured edit hooks gate common native file-edit tools in the routed chat until a valid plan for the turn has a named dispatch or documented blocker. Other execution surfaces, including shell commands and changes in worker sessions with a separate identity, may still be available under the host's permissions. The hook is a workflow checkpoint. Keep scouts read-only and use your host's permission settings for enforcement across execution surfaces.

Pass the turn identifier from the hook context when planning or revising. Keep durable decisions and constraints in `remember` and fetch targeted notes with `recall`. The MCP stores compact records in SQLite. Use a fresh database to clear state between experiments.

An exact continuation such as `keep going` or `proceed with the existing plan` can reuse a current dispatch plan through `revise`. This keeps the revision, evidence and running steps intact without a model call. A changed tier, hypothesis, findings, or memory lookup requires planning. The planner receives the steering request, compact scope, current checks, deduplicated test evidence and relevant sources. It can return only new or changed checks. The server merges them before validating required coverage.

Use `append` for additions. Use `revise` for replacements or removals. An identical completed assignment with all dependencies retained keeps its original evidence and timing. Pass `rerun` with step IDs to reopen work and its dependents. A plain continuation with `rerun` does this locally. The card shows the latest 20 archived revisions and the task export includes full history from this upgrade onward.

Existing matrix rows carry forward unless superseded. An unchanged row keeps its last result, but final review requires a matching snapshot. Use an identifier for the code actually tested, including uncommitted content. The MCP records the host's test evidence and snapshot claims. Run tests through the native host or CI and include actual output or an artifact reference. Missing, failed, skipped and stale required checks leave the task unverified.

## Compare triage usage

Run `python3 benchmark_triage.py prompts.json` on both revisions with the same JSON array of strings and model settings. Copy the script into the older checkout if needed. The benchmark uses a temporary store and calls the configured Codex CLI for prompts that need classification. It never executes the requested tasks. Use only approved prompts. Live calls consume tokens.

Compare the numbered routes before checking totals. The final line reports input plus output tokens, including cached input once. Provider caching and classifications can vary between runs. The benchmark excludes downstream planning, work and review. To exercise local routing without provider calls, run `python3 -m unittest test_flow.RoutingTests`.

## Verify locally

```sh
python3 -m unittest
```

The tests run both generated client configurations through the hook commands and stdio server with deterministic CLI model fixtures. They exercise direct routing, native-edit hook decisions, grouped test evidence, stale snapshots, steering, and model-call counts. Installer tests cover upgrades, rollback on invalid source, state preservation, and idempotent setup against the real client CLIs when available. Live model availability and production latency depend on the host environment and selected models.
