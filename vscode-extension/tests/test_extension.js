"use strict";

const assert = require("assert");
const Module = require("module");

// Mock minimal vscode API so extension.js can be unit-tested in plain Node.js
const registeredCommands = {};
const statusBarItems = [];
const mockVscode = {
  StatusBarAlignment: { Left: 1, Right: 2 },
  ThemeColor: class ThemeColor {
    constructor(id) {
      this.id = id;
    }
  },
  MarkdownString: class MarkdownString {
    constructor(value) {
      this.value = value;
    }
  },
  Uri: {
    file: (p) => ({ fsPath: p }),
  },
  window: {
    terminals: [],
    createStatusBarItem: (alignment, priority) => {
      const item = { alignment, priority, text: "", tooltip: undefined, command: "", shown: false, show() { this.shown = true; }, dispose() {} };
      statusBarItems.push(item);
      return item;
    },
    showQuickPick: async () => undefined,
    showInformationMessage: () => {},
    showWarningMessage: async () => undefined,
    showErrorMessage: () => {},
    createTerminal: () => ({ show() {}, sendText() {} }),
    openTextDocument: async (uri) => uri,
    showTextDocument: async () => {},
  },
  workspace: {
    workspaceFolders: [],
    getConfiguration: () => ({
      get: (_k, def) => def,
    }),
    onDidChangeConfiguration: () => ({ dispose() {} }),
  },
  commands: {
    registerCommand: (id, fn) => {
      registeredCommands[id] = fn;
      return { dispose() {} };
    },
  },
  env: {
    clipboard: { writeText: async () => {} },
  },
};

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "vscode") {
    return mockVscode;
  }
  return origLoad.apply(this, arguments);
};

const ext = require("../extension.js");

const os = require("os");
const path = require("path");

// 0. resolveCliPath (home expansion & fallback)
assert.strictEqual(ext.resolveCliPath("~/custom/agy-hub-sync"), path.join(os.homedir(), "custom/agy-hub-sync"));
assert.strictEqual(ext.resolveCliPath("/opt/bin/agy-hub-sync"), "/opt/bin/agy-hub-sync");
const resolvedDefault = ext.resolveCliPath("");
assert.ok(resolvedDefault.endsWith("agy-hub-sync"));

// 1. formatCompactTokens
assert.strictEqual(ext.formatCompactTokens(512), "512");
assert.strictEqual(ext.formatCompactTokens(181557), "182k");
assert.strictEqual(ext.formatCompactTokens(1000000), "1M");
assert.strictEqual(ext.formatCompactTokens(1500000), "1.5M");

// 1b. renderProgressBar
assert.strictEqual(ext.renderProgressBar(0), "░░░░░░░░░░");
assert.strictEqual(ext.renderProgressBar(35), "████░░░░░░");
assert.strictEqual(ext.renderProgressBar(120), "██████████");

// 2. resolveContextLimit (longest prefix wins)
const limits = { "gemini-4-": 1000000, "claude-": 200000 };
assert.strictEqual(ext.resolveContextLimit("gemini-4-hydrogen-high", limits), 1000000);
assert.strictEqual(ext.resolveContextLimit("claude-opus-5-5-high", limits), 200000);
assert.strictEqual(ext.resolveContextLimit("unknown-model", limits), null);

// 3. selectFocusedSession (pinned -> workspace_match -> first)
const sampleSessions = [
  { id: "s1", workspace_match: false, title: "Other" },
  { id: "s2", workspace_match: true, title: "Workspace Chat" },
];
assert.strictEqual(ext.selectFocusedSession({ sessions: sampleSessions }, "").id, "s2");
assert.strictEqual(ext.selectFocusedSession({ sessions: sampleSessions }, "s1").id, "s1");
assert.strictEqual(ext.selectFocusedSession({ sessions: sampleSessions }, "missing").id, "s2");

// 4. buildHubStatus
const syncedHub = ext.buildHubStatus({
  hub: { alive: true, pid: 100, ls_version: "2.36.0", uptime: "10:00", concurrent_ls_count: 1, live_side_hub_count: 0 },
  running_sessions: [],
  drifted_sessions: [],
  storage: { conversations_bytes: 10485760, brain_bytes: 5242880 },
}, null);
assert.strictEqual(syncedHub.text, "$(sync) Hub OK");
assert.strictEqual(syncedHub.severity, "ok");
assert.ok(syncedHub.tooltip.includes("| Process | `PID 100`"));
assert.ok(syncedHub.tooltip.includes("| Storage |"));

const driftedHub = ext.buildHubStatus({
  hub: { alive: true, pid: 100, concurrent_ls_count: 2, multi_ls_warning: true },
  running_sessions: [],
  drifted_sessions: [{
    id: "a",
    title: "Chat A",
    project: "p",
    disk_steps: 50,
    summary_steps: 20,
    transcript_mtime: "2026-12-01 18:15:59",
    summary_time: "2026-12-01 17:14:32",
    drift_reasons: ["disk_steps_ahead", "trajectory_id_mismatch"],
  }],
  storage: {},
}, null);
assert.strictEqual(driftedHub.text, "$(warning) Hub · 1 滞后");
assert.strictEqual(driftedHub.severity, "warn");
assert.ok(driftedHub.tooltip.includes("磁盘领先 (1)"));
assert.ok(driftedHub.tooltip.includes("磁盘 50 步 (2026-12-01 18:15:59) vs 摘要 20 步 / Hub 2026-12-01 17:14:32 [trajectory_id 分叉]"));

// 4b. formatDriftDetail when IDE already updated shared summary DB step_count to match disk_steps
const sameStepDrift = ext.formatDriftDetail({
  disk_steps: 791,
  summary_steps: 791,
  transcript_mtime: "2026-12-01 18:15:59",
  summary_time: "2026-12-01 17:14:32",
  drift_reasons: ["transcript_newer_than_hub"],
});
assert.ok(sameStepDrift.includes("Hub 内存 2026-12-01 17:14:32"));
assert.ok(!sameStepDrift.includes("vs Hub 791 步"));

const offlineHub = ext.buildHubStatus({ hub: { alive: false } }, null);
assert.strictEqual(offlineHub.severity, "error");

// 5. buildContextStatus thresholds
const cfg = { contextLimits: limits, warnPercent: 70, criticalPercent: 85 };
const warnCtx = ext.buildContextStatus({
  id: "s2",
  title: "Workspace Chat",
  project: "p",
  model: "gemini-4-neon-high",
  context_tokens: 720000,
  input_tokens: 20000,
  cache_read_tokens: 700000,
  output_tokens: 1000,
  cache_hit_ratio: 0.972,
  disk_steps: 100,
  db_size_bytes: 2097152,
  compaction_count: 1,
}, cfg, "s2");
assert.strictEqual(warnCtx.severity, "warn");
assert.ok(warnCtx.text.includes("720k / 1M (72%)"));
assert.ok(warnCtx.tooltip.includes("`███████░░░` **72%**"));
assert.ok(warnCtx.tooltip.includes("| Model | `gemini-4-neon-high` |"));
assert.ok(warnCtx.tooltip.includes("| Size | `100` steps · `2.0 MB` · `×1` |"));

const critCtx = ext.buildContextStatus({
  id: "s2",
  title: "Workspace Chat",
  project: "p",
  model: "claude-opus-5-5-high",
  context_tokens: 180000,
}, cfg, "");
assert.strictEqual(critCtx.severity, "error");
assert.ok(critCtx.text.includes("180k / 200k (90%)"));

// 6. activate() registers commands & status bar items, then clean up timer
const subs = [];
ext.activate({
  subscriptions: subs,
  workspaceState: { get: () => "", update: async () => {} },
});
assert.strictEqual(statusBarItems.length, 2);
assert.ok(registeredCommands["agyHubSync.refresh"]);
assert.ok(registeredCommands["agyHubSync.showHubMenu"]);
assert.ok(registeredCommands["agyHubSync.showContextMenu"]);
for (const d of subs) {
  if (d && typeof d.dispose === "function") d.dispose();
}

console.log("ALL_EXTENSION_TESTS_PASSED");
