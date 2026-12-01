# agy-hub-sync

Host CLI and Antigravity IDE status bar extension for **session drift inspection**, **safe Hub cache reload**, **Context Window monitoring**, and **quick artifact access**.

当同一台宿主机上同时使用 **Antigravity App 2.0 / 网页端 (`antigravity-hub-server`)** 与 **Antigravity IDE (`antigravity-ide-server`)** 时，两者读写同一份 `~/.gemini/antigravity/` 磁盘数据但各自持有内存状态。`agy-hub-sync` 提供：
- 宿主机纯 Python 标准库 CLI（`agy-hub-sync check` / `reload` / `rollback`）；
- Antigravity IDE 状态栏扩展（`welet-chao.agy-hub-sync`），无需第三方依赖。

---

## Features

1. **Session Drift Inspection (`check`)**
   - Compares disk session `.db` step counts, `trajectory_id`, and `transcript.jsonl` mtimes against live `ConversationService/ListConversations` and `conversation_summaries.db`.
   - Reports running agent sessions across all projects and warns when multiple `language_server` instances are active concurrently.
2. **Safe Hub Reload & Atomic Rollback (`reload` / `rollback`)**
   - Pre-checks both the persistent Hub (`daemon/ls_*.json`) and any live secondary backend (`daemon/hub_*.json`) so `reload` refuses to run while any agent session is active (unless `--force` is passed).
   - Keeps Antigravity IDE windows open (only restarts `antigravity-hub-server` + its `agy-keeper`, never `antigravity-ide-server`).
   - Creates a timestamped backup with `PRAGMA integrity_check`, deletes stale rows in `conversation_summaries.db`, and removes stale entries in `agyhub_summaries_proto.pb` using lossless wire-format Protobuf editing so the Hub rebuilds from disk on reconnect.
3. **Context Window & Bloat Monitoring (CLI + IDE Status Bar)**
   - Reads the latest `PLANNER_RESPONSE` (`model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, cache hit ratio) and `CHECKPOINT` compaction count from `brain/<id>/.system_generated/logs/transcript.jsonl`.
   - Tracks `.db` file sizes, total `conversations/` + `brain/` storage usage, and highlights configurable warning/critical context percentages in the IDE status bar.
4. **Quick Actions in Antigravity IDE**
   - Auto-follows the most recent session in the current workspace or lets you pin any session via QuickPick.
   - Open `brain/<id>` markdown artifacts, open `transcript.jsonl`, copy session UUID, or trigger a confirmed `reload` in the integrated terminal.

---

## Quick Install

Requirements: Python 3.9+ (stdlib only) and Node.js (for running IDE extension unit tests or Antigravity IDE host).

```bash
git clone https://github.com/WeLET-chao/agy-hub-sync.git
cd agy-hub-sync
./install.sh
```

What `./install.sh` does:
1. Symlinks `agy_hub_sync.py` to `~/.local/bin/agy-hub-sync` (or `~/bin/agy-hub-sync` if `~/bin` is already on `PATH`).
2. Builds `vscode-extension/welet-chao.agy-hub-sync-0.1.0.vsix` using `vscode-extension/build_vsix.py`.
3. Installs the `.vsix` into the latest `~/.antigravity-ide-server/bin/*/bin/antigravity-ide-server` if present (pass `--no-ide` to install only the CLI).

Reload your Antigravity IDE window (`Developer: Reload Window`) to activate the two right-hand status bar items (`Hub` and `Context`).

---

## CLI Usage

```bash
# Inspect sync drift, running tasks, context window, and storage (exit codes: 0=synced, 2=drifted, 1=error)
agy-hub-sync check
agy-hub-sync check --json --workspace /path/to/workspace

# Dry-run reload verification without stopping processes or writing disk
agy-hub-sync reload --dry-run

# Safely back up, stop antigravity-hub-server, and clear stale summary caches for drifted sessions
agy-hub-sync reload
agy-hub-sync reload --ids <uuid1>,<uuid2> --yes

# Roll back from a timestamped backup directory (while Hub language_server is stopped)
agy-hub-sync rollback ~/.gemini/antigravity_backup_<YYYYMMDD_HHMMSS>
```

---

## IDE Extension Settings

| Setting | Default | Description |
| :--- | :--- | :--- |
| `agyHubSync.cliPath` | `"agy-hub-sync"` | Path or command name for `agy-hub-sync` (supports `~/` expansion and auto-fallback to `~/.local/bin` / `~/bin`). |
| `agyHubSync.pollIntervalSeconds` | `30` | Background polling interval in seconds (minimum `10`). |
| `agyHubSync.contextLimits` | `{"gemini-4-": 1000000, ...}` | Model prefix to max context window size mapping used to compute percentages. |
| `agyHubSync.warnPercent` | `70` | Status bar warning threshold (%). |
| `agyHubSync.criticalPercent` | `85` | Status bar critical threshold (%). |

---

## Tests

```bash
python3 -m unittest discover -s tests -v
node --check vscode-extension/extension.js
node vscode-extension/tests/test_extension.js
```

---

## Limitations & Non-Goals

- **No zero-downtime hot reload**: `language_server` does not expose an RPC to reload an already-cached trajectory from disk, so `reload` restarts `antigravity-hub-server` (causing a brief reconnect on App 2.0 / Web Remote Control).
- **No concurrent branch merge**: Editing the same session simultaneously in two windows can fork linear step indices; `agy-hub-sync` detects drift rather than merging diverged turns.
- **No `antigravity-cli` cross-sync**: `~/.gemini/antigravity-cli` remains separate from `~/.gemini/antigravity`.
- **Protobuf schema guard**: `agyhub_summaries_proto.pb` parsing was verified against `language_server 2.36.0`; `filter_agyhub_pb` enforces lossless `encode_wire(parse_wire(pb)) == pb` before writing and aborts on any mismatch.

---

## License

[MIT](LICENSE)
