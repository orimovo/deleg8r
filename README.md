# deleg8r

A local stdio MCP and hooks for Claude Code and Codex. Requires a POSIX shell, curl, Python 3.9+ with SQLite FTS5, and the relevant signed-in coding CLI on PATH.

## Install and update

```sh
curl -fsSL https://raw.githubusercontent.com/orimovo/deleg8r/main/install.sh | sh
```

This installs `deleg8r` to `~/.local/bin` and configures the MCP and hooks at user scope for Claude Code and Codex when their CLIs are present. The installer adds the launcher directory to the startup files for your default shell (Zsh, Bash, Fish, or a POSIX shell such as sh, dash, or ksh). Open a new terminal to use `deleg8r` from PATH. The installer downloads a source archive and checks versioned Python commands when `python3` is unavailable or too old. Restart the clients. Review and trust the new Codex hooks in `/hooks` or the desktop hook settings.

If you prefer project-only configuration, append `-s -- --no-setup` to the `sh` command and use the project setup below. The installer preserves other MCP servers and hooks and reports a conflict if the target MCP name already points to a different command.

```sh
deleg8r update
deleg8r version
```

`update` fetches the current revision of `main` and switches the launcher to it after validation. Your database, model overrides, and client settings stay in place. Restart active clients to reload the MCP process. Updates also configure PATH. If you need to run the update before opening a new terminal, use `~/.local/bin/deleg8r update`.

Install files and SQLite state are stored in `${XDG_DATA_HOME:-$HOME/.local/share}/deleg8r`. You can place your own `models.json` there to override the bundled model and timeout settings.

## View delegation activity

```sh
deleg8r stats
deleg8r monitor
deleg8r monitor --tail 50 --once
```

`stats` opens a dashboard with bar charts for prompt routes, task tiers and status, clients, worker modes, and reported agent names. Use Left/Right, Tab, or 1–8 to switch charts, Up/Down to scroll, and R to reload. Existing tasks are included. Prompt route counts start when the updated hooks run. Tabs 7 and 8 break down measured input, output, and cached input tokens by phase and tool calls by name and source. Cached input is part of the input total. Deleg8r records its own model usage when the provider reports it and counts calls to its MCP tools. Native worker counts appear when a worker or host includes cumulative `usage` in a step report. Missing data and activity from before collection began are not estimated.

`monitor` shows a live timeline of routes, plans, revisions, and worker handoffs. Use Up/Down to inspect events, End to return to the latest event, Space to pause or resume, and F to cycle event filters. Press G on a prompt, plan, or step event to follow its task graph. On a prompt, the graph waits for the linked plan. The graph uses plan dependencies to connect work nodes, shows agent names and current status, and draws observed MCP and memory read/write paths when calls carry a task ID. Pass both `task_id` and `step_id` to `remember` or `recall` to link the call to a worker node. The graph shows call metadata without memory contents. Press G again to return to the timeline. Both views quit with Q.

```sh
deleg8r monitor --task TASK_ID
deleg8r monitor --task TASK_ID --once
deleg8r export TASK_ID > task.json
```

Install and update set up Textual automatically. When the required version is missing, Deleg8r installs it into its private runtime directory. The bootstrap needs access to your configured Python package index and a Python with `venv` and `ensurepip` available.

The monitor uses the canvas when Textual is available. Tab or keys 1–9 select nodes, the arrow keys move the selected node and reroute its connections, G returns to the timeline, and Q quits. The canvas scrolls as you move or select nodes. Each node shows its position and live status. Use `monitor --classic` for the original terminal graph, which is also the default without Textual.

Copy the full task ID from the monitor details or MCP `status` result. The JSON export includes the current plan, reports, tests, review history with revisions and verdicts, model usage and duration, MCP call counts and errors, and reported worker usage. Exports include task evidence. Review history starts with reviews recorded after upgrading.

### Dashboard for one chat

```sh
deleg8r dashboard --chat CHAT_KEY
```

Use the main-thread memory key from the chat's Deleg8r routing context. You can also set `DELEG8R_CHAT` and run `deleg8r dashboard` without arguments. The dashboard accepts the same `--db` option as the monitor.

Use F1 for **Timeline**, F2 for **Stats**, and F3 for **Graph**. Stats aggregate recorded activity for this chat, including task-linked MCP calls. Graph follows the newest prompt by default. Select any timeline row and press Enter to keep following that prompt or task across tab switches. This also works before the prompt has a plan.

Both commands use plain text when piped or with `--plain`. For the monitor, `--tail 0` shows only new events and `--once` prints history and exits. `stats`, `monitor`, and `export` accept `--db /absolute/path/state.sqlite3` for project-only setups. Restart active clients after updating so their MCP process can record new events.

Worker handoffs appear when the native host calls `report`. The host can send the real worker name as `agent_name` when reporting `running`, and later reports for the step inherit it. The monitor shows `agent=unreported` when no name was supplied. It displays activity metadata without including prompts, worker briefs, or report evidence.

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

Default model names, effort and deadlines are in [models.json](models.json). For manual setup, generate both snippets with `--models /absolute/path/models.json` to use an override. The adapter reuses the signed-in CLI. A triage timeout leaves the host free to choose its route. Claude gets a configured output-token ceiling. Codex triage uses short input, low effort, a small structured response and a deadline.

## Configure the host and project from a chat

Once the MCP is connected, ask Claude Code or Codex to call `task_delegation.setup` with the thread key from the hook. The CLI command `deleg8r setup` handles registration. The MCP tool tunes an existing connection without launching a model, running project commands or changing client files.

1. Inspect with `{"thread":"<memory key>"}`. Check the detected client, project root, effective tier models, worker mappings, limits and `next_scope`. The registration's `--client` selects the adapter. The tool cannot see your account entitlement or enumerate native workers.
2. Apply the client profile first. For example, if the host advertises a read-only worker named `explorer`, call `{"thread":"<memory key>","action":"apply","scope":"client","agents":{"explorer":"explorer"},"parallel":2}`. Map any of `explorer`, `reviewer`, `implementer` and `test-writer` to confirmed native types. An optional `models` object overrides selected `triage`, `focused` or `complex` model IDs for this client. Omit it to inherit the models file. Confirm availability before overriding a model. A client profile applies to all of that client's projects in this database.
3. Verify the root, then apply `{"thread":"<memory key>","action":"apply","scope":"project","parallel":1}`. The hook uses its absolute working directory and finds the nearest Git repository or worktree, falling back to the directory itself. Project setup checks a fixed list of filenames for guidance, build and test markers. The planner receives matching names without file contents or the root path. Project worker mappings override individual client mappings. The lowest configured parallel limit wins. Project scope cannot change models or raise budgets.

The prompt hook suggests setup when a profile is missing on a delegated request or when triage is unavailable. The suggestion leaves profiles unchanged. Only an explicit `apply` saves a profile. The default database is `~/.local/share/deleg8r/state.sqlite3` unless you override the data directory or database path. Deleg8r creates no `.deleg8r` directory in your project.

`deleg8r update` preserves profiles and skips both client registration and profile setup. After restarting the client, existing hooks load saved settings automatically. Run `deleg8r hook` if you need to connect a new client. Reapply the project profile to refresh its detected filenames.

Settings take effect on the next call or prompt. Existing plans keep their worker hints until revised. Apply replaces the selected scope, so include settings you want to retain. Use `{"thread":"<memory key>","action":"reset","scope":"project"}` to remove that override, or select `client` to reset only the client defaults. Other projects and hosts retain their profiles. If no working directory is available, client setup still works. Setup is optional.

## Usage and limits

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

`parallel` limits running steps per task (1–4, default 4). Dispatch only the returned `ready` IDs and report each as running. Match the suggested `role` to an available native agent. Read steps use an explorer or reviewer, test-only writes use a test writer, and other writes use an implementer. The host controls dispatch and permissions. A role never expands path scope.

## How a request flows

| Existing action | Bundled data |
|---|---|
| Prompt routing | Greetings, acknowledgements, short status and continuation messages, and typo-only prompts take the local fast path. Identical trimmed prompts reuse a one-hour cache scoped to the thread, root and triage settings. Triage receives at most 2,000 characters with a truncation flag. A delegated route includes a one-line hypothesis or a question for a scout. |
| `plan` or `revise` | The host brings the hypothesis and sourced findings from read-only investigation. Keep the request within 6,000 characters and supply a memory_query for targeted notes. The selected planner returns work assignments and a small matrix together. A matrix row names a scenario and expected result, whether it is required, and the finding it covers when relevant. |
| `report` | A worker's progress can include results with matrix IDs, a code snapshot, an outcome, command or manual-check evidence, and an optional baseline. One result can cover several rows when the same evidence establishes the same outcome for each. |
| `review` | The host bundles final integration evidence and any final test results. The server checks finished steps and current passing results for all required rows locally. It asks the selected model for additional review on complex tasks after those checks pass. |

The native host dispatches workers and relays progress. The configured edit hooks gate common native file-edit tools in the routed chat until a valid plan for the turn is stored. Other execution surfaces, including shell commands and changes in worker sessions with a separate identity, may still be available under the host's permissions. The hook is a workflow checkpoint. Keep scouts read-only and use your host's permission settings for enforcement across execution surfaces.

Pass the turn identifier from the hook context when planning or revising. Keep durable decisions and constraints in `remember` and fetch targeted notes with `recall`. The MCP stores compact records in SQLite. Use a fresh database to clear state between experiments.

When requirements change, revise the plan. Existing matrix rows carry forward unless superseded. An unchanged row keeps its last result, but final review requires a matching snapshot. Use an identifier for the code actually tested, including uncommitted content. The MCP records the host's test evidence and snapshot claims. Run tests through the native host or CI and include actual output or an artifact reference. Missing, failed, skipped and stale required checks leave the task unverified.

## Verify locally

```sh
python3 -m unittest
```

The tests run both generated client configurations through the hook commands and stdio server with deterministic CLI model fixtures. They exercise direct routing, native-edit hook decisions, grouped test evidence, stale snapshots, steering, and model-call counts. Installer tests cover upgrades, rollback on invalid source, state preservation, and idempotent setup against the real client CLIs when available. Live model availability and production latency depend on the host environment and selected models.
