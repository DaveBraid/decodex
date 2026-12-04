# DeCodex 2.0

> **Decode Codex**: Use your preferred conversational AI agent (Antigravity, Claude Code, etc.) as a human-readable translation, orchestration, and low-token dispatch layer over GPT/Codex.

[简体中文](./README.zh-CN.md)

## Why DeCodex?

Codex is great at grinding through real engineering work—editing repos, running experiments, and executing commands across local and remote SSH workstations—but its raw output is often verbose and hard for humans to scan quickly.

**DeCodex** splits responsibilities cleanly:
- **Your conversational agent** handles discussion, plan convergence, dispatching, mid-flight steering/queueing, and translating Codex's dense output into concise, first-hand verified summaries.
- **Codex (`app-server` daemon)** does the actual heavy lifting on your local machine or unattended remote SSH workstations, with every session natively visible and resumable in the **Codex / ChatGPT Desktop App**.

## Key Features

- **Zero external dependencies**: Single-file Python 3 stdlib CLI (`bin/decodex`) speaking RFC 6455 WebSocket JSON-RPC directly to Codex's shared `app-server` daemon.
- **Native Codex Desktop App visibility**: Reuses your existing local & remote Codex project folders and creates threads directly on the same `app-server` daemon (default title prefix `✦`). You do **not** need the GUI app open while jobs run—open it anytime to inspect full tool calls or take over manually.
- **Zero-token event-driven waiting**: No `sleep` polling, no giant log dumps. `decodex start` / `watch` blocks silently and wakes your orchestrator agent with a `< 2 KB` structured JSON envelope only on actionable events:
  - `MID_TURN_QUESTION` — Early non-blocking wakeup when Codex asks an async or commentary question while continuing other executable steps in the background.
  - `GUARDIAN_DENIED` — Captures Codex Guardian (`auto_review`) rejections with full rationale and supports native approval override via `decodex approve`.
  - `TURN_DONE` / `FAILED` — Returns concise final summary, `git status --short`, and local path to the full first-hand message.
  - `DISCONNECTED` — Safe recovery after laptop sleep or SSH drops (remote turns keep running inside the remote `codex app-server daemon`).
- **First-class mid-turn controls**:
  - `decodex steer` — Real-time non-interrupting guidance (`turn/steer`, auto-falls back to `turn/start` if the turn just completed).
  - `decodex queue` — Native next-turn queueing (`codex queue`).
  - `decodex approve` — Native Guardian denial override (`thread/approveGuardianDeniedAction`) + automatic continuation.
- **Autonomous model & effort selection (`decodex models --iq`)**: Reads available local models from `models_cache.json` and optionally attaches live [CodexRadar IQ scores](https://codexradar.com/#iq) (with a 6-hour local cache), letting your orchestrator pick the optimal `--model` and `--effort` per task and override them on follow-up turns via `decodex steer --model ... --effort ...`.
- **Upgrade-proof self-check**: `decodex doctor` verifies local/remote daemon version alignment and checks live RPC contract compatibility against `codex app-server generate-json-schema`.

## Architecture

```mermaid
flowchart LR
    U["You"] <-->|"Readable chat, decisions & steering"| A["Orchestrator Agent<br/>(Antigravity / Claude Code / ...)"]
    U <-->|"Live threads, files & projects"| P["Antigravity Sidecar"]
    A -->|"Single CLI entry"| D["decodex"]
    P -->|"Shared app-server transport"| D
    D <-->|"Unix WebSocket"| LD["Local codex app-server daemon"]
    D <-->|"SSH + codex app-server proxy"| RD["Remote codex app-server daemon<br/>(survives laptop sleep)"]
    LD <--> APP["Codex / ChatGPT Desktop App<br/>(optional GUI, always in sync)"]
    RD <--> APP
```

## Quick Start

### Requirements
- Python 3.9+
- Codex CLI (`0.169+` recommended, or macOS ChatGPT.app with bundled Codex CLI)
- For remote hosts: passwordless SSH alias in `~/.ssh/config` with `codex` installed on the remote machine
- For Sidecar media and file transfers over SSH, install `python3` on the remote host as well.

### Install

```bash
git clone https://github.com/DaveBraid/decodex.git
cd decodex
./install.sh
```

Verify your local daemon and protocol compatibility:

```bash
decodex doctor --fix
# Include remote SSH hosts:
decodex doctor --hosts local,my-gpu-box
```

### Install the Agent Skill (Optional)

The [public Agent Skill](skills/decodex/SKILL.md) asks the orchestrator to
specify the objective, read-only boundaries, acceptance checks, and evidence
in each prompt. Codex handles investigation and verification. For long
orchestration chats, the Skill recommends `/compact` near 100k context tokens
or reattaching to the same Codex thread with `decodex watch` from a fresh chat.

Copy or register `skills/decodex` in your agent's skill directory (or via your skill manager):

```bash
# Example: generic skills folder
cp -r skills/decodex ~/.gemini/config/skills/decodex
```

## Antigravity Sidecar

The native **DeCodex** panel in Antigravity 2.37 adapts the MIT-licensed
[Codex WebUI](https://github.com/lezi-fun/codex-webui) for local and SSH
threads. The panel connects directly to existing Codex daemons. Panel
activity consumes no Gemini tokens. Sending, guiding, and queueing work can
start or extend Codex inference.

1. From this checkout run `bash install.sh --sidecar`. The installer stages a
   self-contained plugin at `~/.gemini/config/plugins/decodex-panel`.
2. In Antigravity, open **Customizations → Installed** and enable **DeCodex**.
   Enable the DeCodex Sidecar in the host if it shows a separate switch.
   Restart Antigravity if the new plugin directory has yet to be discovered.
3. In a conversation, select **DeCodex** from the side pane **+** menu.
   Builds with a sidebar entrypoint can also open it under **Plugins** on the
   left. Run the install command again to update a copy installed by the script.

- **Multi-host overview.** Search and filter by the local host or an SSH host
  registered in Codex. Recent pins running threads and shows four idle threads
  by default. Internal Guardian review threads are filtered automatically.
  Use the back arrow to return to the overview in a narrow pane. The list and
  detail appear side by side at 760 CSS pixels and above.
- **Native projects.** Threads are grouped by host and closest enclosing
  project root. The panel reads Codex's project catalog and writes additions,
  renames, icon changes, and removals back to it through SQLite or atomic JSON
  updates. Removing a project entry preserves its directory and threads.
  Restart an already-running Codex Desktop to reload its in-memory catalog.
- **Live thread controls.** Open the conversation, unified diff, or native
  queue. Use **引导** to guide a running turn and the square **停止** icon to
  interrupt it. The lightning button defaults to off and shows Fast when the
  daemon confirms it. Approval requests, Guardian denials, and questions are
  read-only in the panel. Handle them in the main conversation.
- **Media and files.** Images load on scroll and open in a zoomable viewer.
  Local videos play directly and SSH videos load on click. Both support
  seeking. File links download through the system browser in Antigravity.
  The panel reads files under the working directory or explicitly referenced
  by the thread, with credential paths excluded. SSH files cached in
  `~/.decodex/cache/media` remain available offline. The default budget is
  500 MiB across hosts, with limits of 20 MiB per image and 200 MiB per video
  or other file.
- **Account quota.** The summary bar and compact entry open a detailed card
  with remaining usage and reset times by account and host. Quota updates stream live.
- **Sidecar visuals in v2.1.0.** Controls and view transitions honor reduced
  motion. Running titles shimmer, and new streamed text fades in. Hover over a
  title to see its thread ID by the pointer. Durations shown in seconds use
  whole seconds.

See the [plugin's third-party notices](plugins/decodex-panel/THIRD_PARTY_NOTICES.md).

For a loopback preview, run
`python3 -B plugins/decodex-panel/sidecars/decodex_panel/main.py --preview --local-only`
and open the full URL printed by the process. Native snapshots are saved in
the host's Sidecar data directory. Following a reconnect, the panel recovers
persisted history and active requests. Transient output during the gap may be
unavailable.

## Usage

```bash
# 1. Discover existing local & remote Codex App projects & available models
decodex projects
decodex projects --host my-gpu-box --query training
decodex models --iq

# 2. Start a task in an existing project and wait silently for events
decodex start \
  --host my-gpu-box \
  --project training \
  --model gpt-6.2-sol \
  --effort xhigh \
  --title "Run ablation baseline" \
  --prompt-file /tmp/plan.md

# 3. Inject mid-turn guidance without interrupting active work (or switch model/effort on next turn)
decodex steer --host my-gpu-box --thread <thread-id> --prompt "Switch lr to 3e-4"

# 4. Queue a follow-up task for after the current turn finishes
decodex queue --host my-gpu-box --thread <thread-id> --prompt "Generate comparison table next"

# 5. Approve a Guardian-denied action after human review
decodex approve --host my-gpu-box --thread <thread-id>

# 6. Check status or inspect full saved message / recent items
decodex status --host my-gpu-box --thread <thread-id>
decodex inspect --host my-gpu-box --thread <thread-id> --saved
decodex inspect --host my-gpu-box --thread <thread-id> --limit 10
```

### Fast mode

`decodex start` creates threads at Standard speed by default, even when the target daemon defaults to Fast. Enable Fast when the user explicitly requests it or the task is especially urgent. `steer` preserves the existing thread tier when no tier flags are given.

- Add `--fast` to `start` or `steer` to set the thread default. `--service-tier default` switches the thread to standard speed while sending your prompt.
- Add `--fast-once` to `start` or to `steer` when the thread is idle. This sets `serviceTierForTurn` for the new turn. With only `--fast-once`, `start` uses Fast for the first turn and Standard for subsequent turns. Use `--turn-service-tier default` for one standard-speed turn on a Fast thread. If `steer` finds an active turn, it reports an error before sending the prompt.
- Use `decodex fast` to change the thread default during an active turn. The command sends no prompt and the running turn continues with its existing settings.

```bash
decodex fast --host local --thread <thread-id> --on
decodex fast --host local --thread <thread-id> --off
```

The explicit tier flags (`--service-tier`, `--turn-service-tier`, and `fast --tier`) accept `default`, `fast`, or `priority`. DeCodex sends `priority` for Fast and `default` for standard speed. `start`, `steer`, and `status` report the thread's `serviceTier`. When a turn has a CLI override, the matching result also reports `turnServiceTier`. The cached `meta.json` associates the last override with `turnServiceTierTurnId`. The native settings RPC was tested with Codex 0.171.

## Configuration (Environment Variables)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DECODEX_TITLE_PREFIX` | `✦` | Prefix automatically added to thread titles in Codex App |
| `DECODEX_HOME` | `~/.decodex` | Local cache directory for thread metadata, `last_message.md`, and pending Guardian payloads |
| `CODEX_HOME` | `~/.codex` | Codex state directory (`state_5.sqlite`, `.codex-global-state.json`, daemon socket) |
| `DECODEX_CODEX_BIN` | auto-detected | Explicit path to the `codex` binary |
| `DECODEX_DOCTOR_HOSTS` | `local` | Comma-separated default host list for `decodex doctor` |

## Keeping Up with Codex Updates

Whenever you update Codex CLI or the macOS ChatGPT Desktop App, run:

```bash
decodex doctor --fix --hosts local,my-gpu-box
```

`decodex doctor` checks:
1. Whether your running local/remote `app-server` daemon matches the installed CLI version (`--fix` updates the local daemon automatically via `app-server daemon update --from-cli --yes`).
2. Whether all RPC methods, notifications, and payload fields used by `decodex` still match the latest `codex app-server generate-json-schema`.

## License

[MIT](./LICENSE)
