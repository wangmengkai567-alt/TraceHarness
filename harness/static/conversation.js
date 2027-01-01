"use strict";

const diffMessages = {
  diff_snapshot_missing: "没有保存修改前的文本，无法比较。",
  diff_binary: "文件不是 UTF-8 文本，无法显示逐行差异。",
  diff_size: "文件超过差异预览上限（256 KB 或 3,000 行）。",
  artifact_changed: "文件内容已经变化，无法核对记录中的版本。",
  input_file_missing: "此版本缺少原始快照或最终文件。"
};

function lineCounts(parent, data) {
  if (data.added == null) return;
  parent.append(node("span", "diff-plus", "+" + data.added), node("span", "diff-minus", "−" + data.removed));
}

function drawDiff(parent, data) {
  parent.replaceChildren();
  if (data.unavailable || !data.hunks) {
    parent.append(node("p", "muted", data.display_truncated ? "该次写入的详情较长，可在最终文件变更中查看。" :
      diffMessages[data.unavailable] || "无法读取此版本的文件。"));
    return;
  }
  if (!data.hunks.length) {
    parent.append(node("p", "muted", "没有文本行变化。"));
    return;
  }
  const grid = node("div", "diff-grid");
  for (const [index, hunk] of data.hunks.entries()) {
    if (index) grid.append(node("div", "diff-gap", "⋯"));
    for (const [oldLine, newLine, content] of hunk) {
      const kind = oldLine == null ? "insert" : newLine == null ? "remove" : "same";
      const row = node("div", "diff-line " + kind);
      const code = node("span", "diff-code", content.replace(/[\r\n]+$/, "").replace(/^\ufeff/, "⟨BOM⟩"));
      if (kind !== "same" && !content.endsWith("\n")) code.append(node("small", "", " 行尾无换行"));
      if (kind !== "same" && content.endsWith("\r\n")) code.append(node("small", "", " CRLF"));
      row.append(node("span", "", oldLine ?? ""), node("span", "", newLine ?? ""),
        node("b", "", kind === "insert" ? "+" : kind === "remove" ? "−" : ""), code);
      grid.append(row);
    }
  }
  parent.append(grid);
}

function revealChange(details) {
  if (!details.open || !details.isConnected) return;
  const bounds = details.getBoundingClientRect();
  const bottom = document.querySelector(".compose-area").getBoundingClientRect().top;
  const top = document.querySelector(".app-header").getBoundingClientRect().bottom;
  const offset = Math.min(bounds.bottom - Math.min(bottom, innerHeight) + 12, bounds.top - top - 12);
  if (offset > 0) window.scrollBy(0, offset);
}

function fileComparison(run, file) {
  const details = node("details", "file-comparison");
  const label = node("summary"), view = node("div", "diff-view");
  const change = {added: "新增", modified: "修改", deleted: "删除"}[file.change];
  label.append(node("span", "diff-path", file.path), node("span", "change-kind", change));
  details.append(label, view);
  let loaded = false;
  details.addEventListener("toggle", async () => {
    if (!details.open) return;
    if (loaded) return revealChange(details);
    loaded = true;
    view.textContent = "正在核对文件版本…";
    try {
      const data = await api("/api/runs/" + run + "/diff?path=" + encodeURIComponent(file.path));
      lineCounts(label, data);
      drawDiff(view, data);
    } catch {
      loaded = false;
      view.textContent = "读取差异失败，请重新展开。";
    }
    revealChange(details);
  });
  return details;
}

function createConversation() {
  const details = $("activity-details"), turns = $("turns"), tools = new Map();
  const status = $("live-status"), draft = $("live-text");
  let request, live = false, call = 0, lastText, lastCheck, actions = 0, artifactRun = "";
  function disconnect() {
    request?.abort();
    request = null;
  }
  function reset() {
    disconnect();
    turns.replaceChildren();
    tools.clear();
    lastCheck = lastText = null;
    live = false;
    call = actions = 0;
    artifactRun = "";
    $("activity").hidden = $("changed-files").hidden = true;
    $("changes-list").replaceChildren();
    details.hidden = draft.hidden = status.hidden = true;
    details.open = false;
    draft.textContent = "";
    $("answer").hidden = false;
  }
  function follow() {
    if (!live || activeTab !== "answer" || currentPage !== "studio" ||
        document.documentElement.scrollHeight - window.scrollY - window.innerHeight > 100) return;
    requestAnimationFrame(() => {
      if (live && activeTab === "answer" && currentPage === "studio") window.scrollTo(0, document.documentElement.scrollHeight);
    });
  }
  function busy(label) {
    if (!live) return;
    status.hidden = !label;
    status.textContent = label;
  }
  function sync() {
    const visible = [...turns.children].some(item => !item.hidden);
    details.hidden = !visible;
    $("activity").hidden = !visible && !live;
    text("activity-toggle", (live ? "执行中" : "执行过程") + (actions ? " · " + actions + " 次操作" : ""));
  }
  function operation(label, data, state = "pending") {
    const row = node("details", "step-row"), heading = node("summary");
    const tag = node("span", "step-state"), body = node("div", "step-body");
    heading.append(node("span", "step-icon"), node("span", "step-label", label), tag);
    row.append(heading, body);
    if (data != null) body.append(node("pre", "", typeof data === "string" ? data : pretty(data)));
    row.dataset.state = state;
    turns.append(row);
    return {row, tag, body, heading};
  }
  function event({type, data}) {
    follow();
    if (type === "model_requested") {
      call = data.model_call;
      draft.hidden = true;
      draft.textContent = "";
      busy("正在生成回复…");
    } else if (type === "model_responded" || type === "model_error") {
      draft.hidden = true;
      draft.textContent = "";
      call = 0;
      if (type === "model_error") {
        operation("模型请求未完成", reasons[data.code] || data.code, "failed");
      } else {
        const content = data.message?.content;
        if (content?.trim() && content !== snapshot?.result?.answer) {
          const row = node("div");
          renderMarkdown(row, content);
          turns.append(row);
          lastText = {row, content};
        }
        busy(data.message?.tool_calls?.length ? "正在准备工具…" : "正在整理结果…");
      }
    } else if (type === "tool_requested") {
      let args;
      try { args = JSON.parse(data.arguments) ?? {}; } catch { args = {}; }
      const target = args.path || args.query || args.url || args.command || "";
      const label = (toolLabels[data.name] || data.name || "工具调用") + (target ? "  " + clipped(target, 92) : "");
      const item = operation(label, data.display_truncated ? data.preview : args);
      tools.set(data.call_id, item);
      actions++;
      busy("");
    } else if (type === "file_edited") {
      const item = tools.get(data.call_id);
      if (item) {
        lineCounts(item.heading, data);
        const view = node("div", "diff-view");
        item.body.replaceChildren(view);
        drawDiff(view, data);
        item.row.addEventListener("toggle", () => revealChange(item.row));
      }
    } else if (type === "tool_responded") {
      const item = tools.get(data.call_id);
      if (!item) return;
      const result = data.result || {};
      item.row.dataset.state = result.ok ? "passed" : "failed";
      item.tag.textContent = result.ok ? "" : toolErrors[result.error] || result.error || "未成功";
      if (data.name !== "write_file" || !result.ok) item.body.append(node("pre", "", data.preview || pretty(result)));
      busy("正在继续…");
    } else if (type === "verification_started") {
      lastCheck = operation("验收 · 第 " + data.attempt + " 次");
      busy("正在核对结果…");
    } else if (type === "verification_finished") {
      const item = lastCheck || operation("验收结果");
      item.row.dataset.state = data.passed ? "passed" : "failed";
      item.tag.textContent = data.passed ? "通过" : "未通过";
      for (const check of data.checks || []) item.body.append(node("p", "", check.id + " · " +
        (check.passed ? "通过" : checkReasons[check.error] || check.error || "未通过")));
      busy("正在整理结果…");
    } else if (type === "summary_requested") {
      busy("正在压缩较早的对话…");
    } else if (["summary_updated", "summary_failed", "approval_decided", "approval_expired", "model_retry_scheduled",
                "model_repair_requested", "tool_dispatch_blocked", "model_concise_answer_requested"].includes(type)) {
      const failed = ["summary_failed", "approval_expired", "tool_dispatch_blocked"].includes(type) || data.decision === "reject";
      const item = operation(eventNames[type] || type, data, failed ? "failed" : "note");
      if (data.decision) item.tag.textContent = data.decision === "approve" ? "已批准" : "已拒绝";
      if (type === "summary_updated") item.tag.textContent = data.input_tokens_before_estimate + " → " + data.input_tokens_after_estimate;
    }
    sync();
  }
  async function connect() {
    if (request || !live) return;
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch("/api/runs/" + selected + "/live?after=" + cursor, {
        headers: {"X-Harness-Token": token}, cache: "no-store", signal: controller.signal});
      if (!response.ok) throw Error("live_stream_error");
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let rest = "";
      while (request === controller) {
        const {done, value} = await reader.read();
        if (done || request !== controller) break;
        const lines = (rest + value).split("\n");
        rest = lines.pop();
        for (const line of lines) {
          const packet = JSON.parse(line);
          if (packet.events) {
            for (const e of packet.events) appendEvent(e);
            cursor = packet.cursor;
          } else if (packet.call === call) {
            follow();
            draft.textContent = packet.append ? draft.textContent + packet.text : packet.text;
            draft.hidden = !draft.textContent;
            if (!draft.hidden) busy("");
          }
        }
      }
    } catch {
      if (request === controller) busy("实时连接中断，正在重新连接…");
    } finally {
      if (request === controller) request = null;
    }
  }
  function render(value) {
    const active = activeStatuses.has(value.status);
    if (active && !live) {
      live = true;
      details.open = true;
      busy("正在处理…");
    }
    $("answer").hidden = active;
    if (active) {
      if (value.status === "cancelling") busy("正在停止…");
      if (value.status === "awaiting_user" || value.status === "awaiting_approval") busy("");
      void connect();
    } else {
      follow();
      live = false;
      disconnect();
      if (lastText && lastText.content === value.result?.answer) lastText.row.hidden = true;
      status.hidden = draft.hidden = true;
      if (value.result && artifactRun !== value.run_id) {
        artifactRun = value.run_id;
        $("changed-files").hidden = !value.artifacts.length;
        text("changes-label", "文件变更 · " + value.artifacts.length);
        $("changes-list").replaceChildren(...value.artifacts.map(file => fileComparison(value.run_id, file)));
      }
    }
    sync();
  }
  function finish() {
    if (lastText && lastText.content === snapshot?.result?.answer) lastText.row.hidden = true;
    for (const item of [...tools.values(), lastCheck]) {
      if (item?.row.dataset.state === "pending") {
        item.row.dataset.state = "note";
        item.tag.textContent = "结果未确认";
      }
    }
    sync();
  }
  return {reset, render, event, finish};
}

function createMeter() {
  const dialog = $("context-dialog"), button = $("context-meter");
  let session, generation = 0, running = false;
  const messages = {
    session_nothing_to_compact: "暂无可压缩的完整交互。",
    session_summary_conflict: "会话已更新，请重新打开后核对。",
    session_memory_changed: "关联的长期记忆已变更，请先发送新问题以更新上下文。",
    session_run_active: "会话还有运行中或未确认的操作，暂时不能压缩。",
    session_compacting: "另一个页面正在压缩上下文。",
    another_run_is_active: "请等当前任务完成后再压缩。",
    model_key_required: "请先在模型配置中保存自己的 API 密钥。",
    model_endpoint_denied: "该接口已停用，请在模型配置中更换接口。",
    model_profile_changed: "模型配置已变化，请先核对当前模型。",
    session_missing_or_expired: "此会话已过期，无法压缩。运行记录仍可查看。",
    summary_not_reduced: "新摘要没有缩小历史输入，已保留原上下文。",
    summary_invalid_response: "摘要格式不符合要求，已保留原上下文。"
  };
  function sessionId() {
    return currentSession?.session_id || resumeId;
  }
  function ratio(used, limit) {
    const n = used / limit * 100;
    return n > 0 && n < .1 ? "<0.1%" : Number(n.toFixed(1)) + "%";
  }
  function update() {
    const data = snapshot?.context;
    const count = data?.input_tokens_estimate, limit = data?.model_context_window;
    const valid = count != null && limit > 0 && data.threshold_tokens > 0;
    const label = valid ? ratio(count, limit) : "上下文";
    text("meter-label", label);
    button.title = valid ? "上下文 · 最近一次请求估算占用 " + label : "查看上下文与会话压缩";
    button.dataset.measured = String(valid);
    const model = $("switch-model").dataset;
    const near = valid && data.threshold_tokens === Number(model.threshold) && limit === Number(model.window) &&
      !(session?.summary.version > data.summary_version) && count >= Math.ceil(data.threshold_tokens * .75);
    button.dataset.warning = String(near);
    const warning = $("context-warning");
    warning.hidden = !near;
    const message = !near ? "" : count < data.threshold_tokens ?
      "最近一次输入已达自动压缩阈值的 " + ratio(count, data.threshold_tokens) +
      "，还差 " + (data.threshold_tokens - count).toLocaleString() + " Token。" :
      "最近一次输入已达压缩阈值，仅压缩较早的完整交互。";
    if (warning.textContent !== message) warning.textContent = message;
    button.setAttribute("aria-label", button.title);
    $("meter-arc").setAttribute("stroke-dasharray", (valid ? Math.min(100, count / limit * 100) : 0) + " 100");
    $("last-measurement").hidden = !valid;
    text("active-threshold", "当前模型窗口 " + Number(model.window).toLocaleString() +
      " Token，自动压缩阈值 " + Number(model.threshold).toLocaleString() + " Token。");
    text("meter-caption", valid ? "以下为该轮最后一次请求的估算输入量，包含提示词和工具定义。" +
      (data.threshold_tokens !== Number(model.threshold) ? "该轮使用的是当时的压缩阈值。" : "") :
      selected ? "此记录暂无模型输入计量。" : "发送问题后可查看窗口占用量。");
    if (valid) {
      text("window-remaining", "剩余约 " + Math.max(0, limit - count).toLocaleString() + " Token");
      for (const [name, total] of [["window", limit], ["threshold", data.threshold_tokens]]) {
        $(name + "-bar").max = total;
        $(name + "-bar").value = count;
        text(name + "-count", count.toLocaleString() + " / " + total.toLocaleString() + " · " + ratio(count, total));
      }
    }
  }
  function summary(value) {
    $("summary-items").hidden = !value?.version;
    $("summary-list").replaceChildren();
    if (!value?.version) return;
    text("summary-label", "查看摘要 · 第 " + value.version + " 版，覆盖前 " + value.covered_group_seq + " 组");
    let items;
    try {
      items = JSON.parse(value.text).items;
      if (!Array.isArray(items) || !items.every(item => typeof item?.text === "string" && Array.isArray(item.sources))) throw Error();
    } catch {
      $("summary-list").append(node("li", "", "无法解析保存的摘要。"));
      return;
    }
    for (const item of items) {
      const row = node("li", "", item.text);
      row.append(node("small", "", "来源组 " + item.sources.join("、")));
      $("summary-list").append(row);
    }
  }
  function draw(info) {
    session = info;
    update();
    summary(info.summary);
    const retained = info.group_count - info.summary.covered_group_seq;
    text("history-usage", "追问时带入约 " + info.history_tokens.toLocaleString() + " Token · " + retained + " 组未摘要交互");
    const blocked = info.busy || activeStatuses.has(snapshot?.status) || runs.some(row => activeStatuses.has(row.status));
    $("compress").disabled = blocked || !info.eligible;
    text("compress-note", blocked ? messages.session_run_active : info.eligible ?
      "将用当前模型压缩较早的 " + info.eligible + " 组，保留最近 " + info.recent + " 组。会产生一次模型请求，可能收费。运行记录保留原文。" :
      "保留最近 " + info.recent + " 组交互，暂无可压缩的历史。历史网页内容按摘录计入。");
  }
  function feedback(message, failed) {
    $("compress-result").hidden = !message;
    $("compress-result").dataset.failed = String(failed);
    text("compress-result", message);
  }
  async function show() {
    if (posting) return;
    const id = sessionId(), version = ++generation;
    update();
    dialog.showModal();
    $("summary-items").open = false;
    $("compress").disabled = true;
    feedback("");
    summary(snapshot?.summary);
    text("compress-note", "");
    if (!id || activeStatuses.has(snapshot?.status)) {
      text("history-usage", activeStatuses.has(snapshot?.status) ? "任务完成后可以压缩历史。" :
        selected ? "没有可续接的会话，无法压缩。" : "还没有会话历史。");
      return;
    }
    text("history-usage", "正在读取会话…");
    try {
      const info = await api("/api/sessions/" + id + "/context");
      if (version === generation && sessionId() === id) draw(info);
    } catch (e) {
      if (generation === version) text("history-usage", messages[e.message] || reasons[e.message] || "无法读取会话信息。");
    }
  }
  button.addEventListener("click", show);
  $("close-context").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", e => { if (running) e.preventDefault(); });
  dialog.addEventListener("close", () => { generation++; });
  $("compress").addEventListener("click", async () => {
    if (!session?.eligible || posting || !sessionId()) return;
    const version = generation;
    running = posting = true;
    controls();
    $("compress").disabled = $("close-context").disabled = true;
    feedback("正在生成并校验摘要…");
    try {
      const info = await api("/api/sessions/" + sessionId() + "/compact",
        {revision: session.revision, model_profile: $("switch-model").dataset.profile});
      if (version !== generation) return;
      draw(info);
      feedback("压缩完成 · 历史估算 " + info.before_tokens.toLocaleString() + " → " +
        info.history_tokens.toLocaleString() + " Token，减少 " + ratio(info.before_tokens - info.history_tokens, info.before_tokens) + "。");
      $("summary-items").open = true;
    } catch (e) {
      feedback(messages[e.message] || reasons[e.message] || "未确认压缩成功，请重新打开核对。", true);
    } finally {
      running = posting = false;
      $("close-context").disabled = false;
      controls();
    }
  });
  return {update, reset() { generation++; session = null; if (dialog.open) dialog.close(); update(); }};
}
