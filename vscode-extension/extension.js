"use strict";

const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

const PIN_KEY = "agyHubSync.pinnedSessionId";

function resolveCliPath(configuredPath) {
  const raw = (configuredPath || "").trim();
  if (raw && raw !== "agy-hub-sync") {
    if (raw === "~") {
      return os.homedir();
    }
    if (raw.startsWith("~/")) {
      return path.join(os.homedir(), raw.slice(2));
    }
    return raw;
  }
  const home = os.homedir();
  for (const rel of [".local/bin/agy-hub-sync", "bin/agy-hub-sync"]) {
    const candidate = path.join(home, rel);
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return "agy-hub-sync";
}

function formatCompactTokens(n) {
  const num = Number(n) || 0;
  if (num >= 1000000) {
    const m = num / 1000000;
    return Number.isInteger(m) ? `${m}M` : `${m.toFixed(2).replace(/\.?0+$/, "")}M`;
  }
  if (num >= 1000) {
    return `${Math.round(num / 1000)}k`;
  }
  return String(num);
}

function formatMb(bytes) {
  return `${((Number(bytes) || 0) / (1024 * 1024)).toFixed(1)} MB`;
}

function resolveContextLimit(model, limitsMap) {
  if (!model || !limitsMap || typeof limitsMap !== "object") {
    return null;
  }
  const lower = String(model).toLowerCase();
  const entries = Object.entries(limitsMap).sort((a, b) => b[0].length - a[0].length);
  for (const [prefix, limit] of entries) {
    if (prefix && lower.startsWith(String(prefix).toLowerCase()) && Number(limit) > 0) {
      return Number(limit);
    }
  }
  return null;
}

function selectFocusedSession(state, pinnedId) {
  const sessions = (state && Array.isArray(state.sessions)) ? state.sessions : [];
  if (sessions.length === 0) {
    return null;
  }
  if (pinnedId) {
    const pinned = sessions.find((s) => s.id === pinnedId);
    if (pinned) {
      return pinned;
    }
  }
  const wsMatched = sessions.find((s) => s.workspace_match);
  return wsMatched || sessions[0];
}

function formatDriftDetail(d) {
  const diskTime = d.transcript_mtime || d.db_mtime || "-";
  const hubTime = d.summary_time || "-";
  const hasStepDiff = d.summary_steps !== null && d.summary_steps !== undefined && d.disk_steps !== d.summary_steps;
  let detail = hasStepDiff
    ? `磁盘 ${d.disk_steps} 步 (${diskTime}) vs 摘要 ${d.summary_steps} 步 / Hub ${hubTime}`
    : `磁盘 ${diskTime} (${d.disk_steps} 步) vs Hub 内存 ${hubTime}`;
  if (Array.isArray(d.drift_reasons) && d.drift_reasons.includes("trajectory_id_mismatch")) {
    detail += " [trajectory_id 分叉]";
  }
  return detail;
}

function renderProgressBar(pct, width = 10) {
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  const filled = Math.round((clamped / 100) * width);
  return "█".repeat(filled) + "░".repeat(width - filled);
}

function buildHubStatus(state, cliError) {
  if (cliError) {
    return {
      text: "$(error) Hub 检查失败",
      tooltip: `**Antigravity Hub** · $(error) 检查失败\n\n---\n\n\`${cliError}\``,
      severity: "error",
    };
  }
  const hub = state.hub || {};
  const running = state.running_sessions || [];
  const drifted = state.drifted_sessions || [];
  const storage = state.storage || {};
  const totalMb = (((storage.conversations_bytes || 0) + (storage.brain_bytes || 0)) / (1024 * 1024)).toFixed(1);

  const statusBadge = hub.alive ? "$(check) 在线" : "$(debug-disconnect) 离线";
  const procVal = hub.alive
    ? `\`PID ${hub.pid}\` · \`v${hub.ls_version || "?"}\` · \`${hub.uptime || "?"}\``
    : "离线";
  const instWarn = hub.multi_ls_warning ? " $(warning)" : "";
  const instVal = `\`LS ${hub.concurrent_ls_count || 0}\` · \`IDE ${hub.live_side_hub_count || 0}\`${instWarn}`;
  const storVal = `\`${totalMb} MB\` (\`${formatMb(storage.conversations_bytes)}\` DB + \`${formatMb(storage.brain_bytes)}\` brain)`;

  const sections = [
    `**Antigravity Hub** · ${statusBadge}`,
    "---",
    [
      "| | |",
      "| :--- | :--- |",
      `| Process | ${procVal} |`,
      `| Instances | ${instVal} |`,
      `| Storage | ${storVal} |`,
    ].join("\n"),
  ];

  if (hub.multi_ls_warning) {
    sections.push("$(warning) 检测到多个后端实例并存，请避免多窗口改写同一会话。");
  }
  if (hub.rpc_error) {
    sections.push(`$(error) Hub RPC 查询异常: \`${hub.rpc_error}\``);
  }
  if (running.length > 0) {
    const items = running
      .map((r) => `- **${r.title || r.id.slice(0, 8)}** · \`${r.project}\` \`${r.run_state}\``)
      .join("\n");
    sections.push("---", `**运行中 (${running.length})**\n\n${items}`);
  }
  if (drifted.length > 0) {
    const items = drifted
      .map((d) => `- **${d.title || d.id.slice(0, 8)}** · \`${d.project}\`  \n  ${formatDriftDetail(d)}`)
      .join("\n");
    sections.push("---", `**磁盘领先 (${drifted.length})**\n\n${items}`);
  }

  let text = "$(sync) Hub OK";
  let severity = "ok";
  if (!hub.alive) {
    text = "$(debug-disconnect) Hub 离线";
    severity = "error";
  } else if (drifted.length > 0) {
    text = `$(warning) Hub · ${drifted.length} 滞后`;
    severity = "warn";
  } else if (running.length > 0) {
    text = `$(sync~spin) Hub · ${running.length} running`;
  }

  return { text, tooltip: sections.join("\n\n"), severity };
}

function buildContextStatus(session, cfg, pinnedId) {
  if (!session) {
    return {
      text: "$(pulse) Context: -",
      tooltip: "**Context** · 无可用会话",
      severity: "ok",
    };
  }
  const limits = (cfg && cfg.contextLimits) || {};
  const warnPct = Number((cfg && cfg.warnPercent) ?? 70);
  const critPct = Number((cfg && cfg.criticalPercent) ?? 85);

  const ctx = Number(session.context_tokens) || 0;
  const limit = resolveContextLimit(session.model, limits);
  const pct = limit ? Math.round((ctx / limit) * 100) : null;
  const isPinned = Boolean(pinnedId && pinnedId === session.id);
  const pinBadge = isPinned ? "$(pin) " : "";

  let text = `$(pulse) ${pinBadge}${formatCompactTokens(ctx)}`;
  if (limit) {
    text = `$(pulse) ${pinBadge}${formatCompactTokens(ctx)} / ${formatCompactTokens(limit)} (${pct}%)`;
  }

  let severity = "ok";
  if (pct !== null && pct >= critPct) {
    severity = "error";
  } else if (pct !== null && pct >= warnPct) {
    severity = "warn";
  }

  const hitPct = ((Number(session.cache_hit_ratio) || 0) * 100).toFixed(1);
  const syncLabel = session.drifted
    ? "$(warning) 滞后"
    : (session.is_running ? "$(sync~spin) 运行中" : "$(check) 已同步");
  const ctxLine = limit
    ? `**Context** \`${renderProgressBar(pct)}\` **${pct}%** (${ctx.toLocaleString()} / ${limit.toLocaleString()})`
    : `**Context** **${ctx.toLocaleString()}** tokens`;

  const tooltip = [
    `**${session.title || session.id}** · \`${session.project}\`${isPinned ? " $(pin)" : ""}`,
    "---",
    ctxLine,
    [
      "| | |",
      "| :--- | :--- |",
      `| Model | \`${session.model || "unknown"}\` |`,
      `| Tokens | \`${Number(session.input_tokens || 0).toLocaleString()}\` in · \`${Number(session.cache_read_tokens || 0).toLocaleString()}\` cache (${hitPct}%) · \`${Number(session.output_tokens || 0).toLocaleString()}\` out |`,
      `| Size | \`${session.disk_steps}\` steps · \`${formatMb(session.db_size_bytes)}\` · \`×${session.compaction_count || 0}\` |`,
      `| Sync | ${syncLabel} · \`${session.last_activity || "-"}\` |`,
      `| ID | \`${session.id}\` |`,
    ].join("\n"),
  ].join("\n\n");

  return { text, tooltip, severity };
}

function applySeverity(item, severity) {
  if (severity === "error") {
    item.backgroundColor = new vscode.ThemeColor("statusBarItem.errorBackground");
  } else if (severity === "warn") {
    item.backgroundColor = new vscode.ThemeColor("statusBarItem.warningBackground");
  } else {
    item.backgroundColor = undefined;
  }
}

function makeMarkdown(text) {
  const md = new vscode.MarkdownString(text);
  md.supportThemeIcons = true;
  md.isTrusted = false;
  return md;
}

function runCliCheck(cliPath, workspacePath) {
  return new Promise((resolve) => {
    const args = ["check", "--json"];
    if (workspacePath) {
      args.push("--workspace", workspacePath);
    }
    execFile(cliPath, args, { timeout: 10000, maxBuffer: 4 * 1024 * 1024 }, (err, stdout, stderr) => {
      if (err && err.code !== 2) {
        const msg = (stderr || err.message || String(err)).trim();
        resolve({ state: null, error: msg });
        return;
      }
      try {
        const parsed = JSON.parse(stdout);
        resolve({ state: parsed, error: null });
      } catch (parseErr) {
        resolve({ state: null, error: `JSON 解析失败: ${parseErr.message}` });
      }
    });
  });
}

function runInTerminal(name, commandLine) {
  const existing = vscode.window.terminals.find((t) => t.name === name);
  const term = existing || vscode.window.createTerminal({ name });
  term.show(true);
  term.sendText(commandLine, true);
}

function shellQuote(arg) {
  return "'" + String(arg).replace(/'/g, "'\\''") + "'";
}

function activate(context) {
  const hubItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 102);
  hubItem.command = "agyHubSync.showHubMenu";
  hubItem.text = "$(sync) Hub ...";
  hubItem.show();

  const ctxItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 101);
  ctxItem.command = "agyHubSync.showContextMenu";
  ctxItem.text = "$(pulse) Context ...";
  ctxItem.show();

  context.subscriptions.push(hubItem, ctxItem);

  let latestState = null;
  let latestError = null;
  let isRefreshing = false;
  let pollTimer = null;

  function getConfig() {
    const c = vscode.workspace.getConfiguration("agyHubSync");
    return {
      cliPath: resolveCliPath(c.get("cliPath", "agy-hub-sync")),
      pollIntervalSeconds: Math.max(10, Number(c.get("pollIntervalSeconds", 30)) || 30),
      contextLimits: c.get("contextLimits", {}),
      warnPercent: Number(c.get("warnPercent", 70)),
      criticalPercent: Number(c.get("criticalPercent", 85)),
    };
  }

  function render() {
    const cfg = getConfig();
    const pinnedId = context.workspaceState.get(PIN_KEY, "");
    const hubInfo = buildHubStatus(latestState || {}, latestError);
    hubItem.text = hubInfo.text;
    hubItem.tooltip = makeMarkdown(hubInfo.tooltip);
    applySeverity(hubItem, hubInfo.severity);

    if (latestState) {
      const focused = selectFocusedSession(latestState, pinnedId);
      const ctxInfo = buildContextStatus(focused, cfg, pinnedId);
      ctxItem.text = ctxInfo.text;
      ctxItem.tooltip = makeMarkdown(ctxInfo.tooltip);
      applySeverity(ctxItem, ctxInfo.severity);
    } else {
      ctxItem.text = "$(pulse) Context: -";
      ctxItem.tooltip = latestError ? makeMarkdown(latestError) : "等待状态刷新...";
      applySeverity(ctxItem, "ok");
    }
  }

  async function refresh() {
    if (isRefreshing) {
      return;
    }
    isRefreshing = true;
    try {
      const cfg = getConfig();
      const wsFolder = vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0];
      const wsPath = wsFolder && wsFolder.uri && wsFolder.uri.fsPath ? wsFolder.uri.fsPath : "";
      const { state, error } = await runCliCheck(cfg.cliPath, wsPath);
      latestState = state;
      latestError = error;
      render();
    } finally {
      isRefreshing = false;
    }
  }

  function resetPolling() {
    if (pollTimer) {
      clearInterval(pollTimer);
    }
    const cfg = getConfig();
    pollTimer = setInterval(() => {
      refresh();
    }, cfg.pollIntervalSeconds * 1000);
  }

  async function openSessionActions(session) {
    const pinnedId = context.workspaceState.get(PIN_KEY, "");
    const actions = [
      {
        label: pinnedId === session.id ? "$(pinned) 取消固定 (恢复自动追踪)" : "$(pin) 固定到状态栏监控",
        description: session.title,
        action: "togglePin",
      },
      {
        label: "$(copy) 复制 Session UUID",
        description: session.id,
        action: "copyId",
      },
    ];
    if (session.transcript_path) {
      actions.push({
        label: "$(output) 打开对话日志 (transcript.jsonl)",
        description: session.transcript_path,
        action: "openFile",
        path: session.transcript_path,
      });
    }
    for (const art of (session.artifacts || []).slice(0, 6)) {
      actions.push({
        label: `$(markdown) 打开产物: ${art.name}`,
        description: `${(art.size / 1024).toFixed(1)} KB`,
        action: "openFile",
        path: art.path,
      });
    }

    const picked = await vscode.window.showQuickPick(actions, {
      placeHolder: `${session.title} (${session.project})`,
    });
    if (!picked) {
      return;
    }
    if (picked.action === "togglePin") {
      await context.workspaceState.update(PIN_KEY, pinnedId === session.id ? "" : session.id);
      render();
    } else if (picked.action === "copyId") {
      await vscode.env.clipboard.writeText(session.id);
      vscode.window.showInformationMessage(`已复制 UUID: ${session.id}`);
    } else if (picked.action === "openFile" && picked.path) {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(picked.path));
      await vscode.window.showTextDocument(doc, { preview: true });
    }
  }

  context.subscriptions.push(
    vscode.commands.registerCommand("agyHubSync.refresh", refresh),
    vscode.commands.registerCommand("agyHubSync.showHubMenu", async () => {
      await refresh();
      const cfg = getConfig();
      const drifted = (latestState && latestState.drifted_sessions) || [];
      const running = (latestState && latestState.running_sessions) || [];
      const items = [
        {
          label: "$(refresh) 立即刷新状态",
          description: latestState ? `最近检查: ${latestState.checked_at}` : "",
          action: "refresh",
        },
        {
          label: drifted.length > 0
            ? `$(debug-restart) 安全重载滞后会话 (${drifted.length} 个)`
            : "$(debug-restart) 安全重载 Hub 缓存 (当前无滞后)",
          description: running.length > 0 ? `⚠️ 当前有 ${running.length} 个运行中任务` : "先备份、清理旧摘要并重启 antigravity-hub-server",
          action: "reload",
        },
        {
          label: "$(terminal) 在终端运行详细巡检 (agy-hub-sync check)",
          description: cfg.cliPath,
          action: "checkTerm",
        },
      ];
      const picked = await vscode.window.showQuickPick(items, {
        placeHolder: "Antigravity Hub 同步与后端控制",
      });
      if (!picked) {
        return;
      }
      if (picked.action === "refresh") {
        await refresh();
      } else if (picked.action === "checkTerm") {
        runInTerminal("Agy Hub Sync", `${shellQuote(cfg.cliPath)} check`);
      } else if (picked.action === "reload") {
        if (drifted.length === 0) {
          vscode.window.showInformationMessage("当前所有会话均已同步，无需重载。");
          return;
        }
        const names = drifted.map((d) => `${d.title} (${formatDriftDetail(d)})`).join("、");
        const choice = await vscode.window.showWarningMessage(
          `将重启 antigravity-hub-server 并重载 ${drifted.length} 个滞后会话：${names}。IDE 窗口不会关闭，App/网页端会短暂重连。`,
          { modal: true },
          "确认重载"
        );
        if (choice === "确认重载") {
          runInTerminal("Agy Hub Sync", `${shellQuote(cfg.cliPath)} reload --yes`);
        }
      }
    }),
    vscode.commands.registerCommand("agyHubSync.showContextMenu", async () => {
      await refresh();
      if (!latestState) {
        vscode.window.showErrorMessage(`无法获取会话列表: ${latestError || "未知错误"}`);
        return;
      }
      const cfg = getConfig();
      const pinnedId = context.workspaceState.get(PIN_KEY, "");
      const sessions = latestState.sessions || [];
      const items = sessions.map((s) => {
        const limit = resolveContextLimit(s.model, cfg.contextLimits);
        const pct = limit ? `${Math.round((s.context_tokens / limit) * 100)}%` : "";
        const ctxStr = limit
          ? `${formatCompactTokens(s.context_tokens)}/${formatCompactTokens(limit)} (${pct})`
          : formatCompactTokens(s.context_tokens);
        const badges = [];
        if (s.id === pinnedId) badges.push("$(pin)");
        if (s.drifted) badges.push("$(warning)滞后");
        if (s.is_running) badges.push("$(sync~spin)运行中");
        return {
          label: `${badges.length ? badges.join(" ") + " " : ""}${s.title}`,
          description: `${s.project}${s.workspace_match ? " ★" : ""} · ${ctxStr}`,
          detail: `${s.disk_steps} steps · ${formatMb(s.db_size_bytes)} · 压缩 x${s.compaction_count || 0} · ${s.model || "-"} · ${s.last_activity}`,
          session: s,
        };
      });
      if (pinnedId) {
        items.unshift({
          label: "$(clear-all) 恢复自动追踪当前工作区会话",
          description: `当前固定: ${pinnedId}`,
          action: "unpin",
        });
      }
      const picked = await vscode.window.showQuickPick(items, {
        placeHolder: "选择会话以切换监控、查看产物/日志或复制 UUID",
        matchOnDescription: true,
        matchOnDetail: true,
      });
      if (!picked) {
        return;
      }
      if (picked.action === "unpin") {
        await context.workspaceState.update(PIN_KEY, "");
        render();
        return;
      }
      if (picked.session) {
        await openSessionActions(picked.session);
      }
    }),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration("agyHubSync")) {
        resetPolling();
        refresh();
      }
    }),
    {
      dispose: () => {
        if (pollTimer) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
      },
    }
  );

  resetPolling();
  refresh();
}

function deactivate() {}

module.exports = {
  activate,
  deactivate,
  resolveCliPath,
  formatCompactTokens,
  formatDriftDetail,
  renderProgressBar,
  resolveContextLimit,
  selectFocusedSession,
  buildHubStatus,
  buildContextStatus,
};
