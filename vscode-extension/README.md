# Antigravity Hub Sync & Context (`welet-chao.agy-hub-sync`)

IDE status bar extension backed by `agy-hub-sync check --json`.

- **Hub status item**: displays online/offline state, active agent runs, and drifted session count; click to inspect or trigger safe reload (`agy-hub-sync reload`).
- **Context status item**: tracks active workspace session (or pinned session) context window usage, cache hit ratio, `.db` size, and `CHECKPOINT` compaction count; click to switch sessions, open `brain/<id>` artifacts or `transcript.jsonl`, or copy UUID.
