"use strict";
// 只展示当前运行报告和事件中的证据，缺失用量不计作零。
const checkReasons = {
  shell_timeout: "命令超时，已停止重试", shell_oom_killed: "容器内存耗尽，已停止重试",
  approval_reject: "审批被拒绝", side_effect_uncertain_no_replay: "上次执行结果未知，已阻止重放",
  verification_script_changed: "冻结的验收脚本已变化，已阻止执行",
  verification_script_missing: "缺少验收脚本", verification_script_unavailable: "无法读取冻结的验收脚本",
  docker_execution_uncertain: "容器执行结果未知，已停止重试",
  not_a_regular_file: "未找到普通文件", required_text_missing: "缺少指定文本",
  json_pointer_missing: "找不到字段", invalid_json_document: "JSON 格式无效或有重复键",
  json_value_mismatch: "字段值或类型不符", check_interrupted: "检查中断",
};
const conditionLabels = {task: "任务", workspace: "工作目录", inputs: "材料指纹", checks: "验收条件",
  model: "模型", provider: "服务地址", session: "会话", history_groups: "历史组数", memory: "长期记忆", settings: "运行配置"};
const metricLabels = {elapsed_seconds: "耗时（秒）", turns: "交互轮数", model_calls: "模型请求", summary_calls: "摘要请求",
  tool_calls: "工具调用", verification_attempts: "验收次数", total_tokens: "总 Token", artifacts: "文件变更数"};

const toolLabels = {
  list_files: "列出文件", read_file: "读取文件", write_file: "写入文件", update_plan: "更新计划",
  update_memory: "更新记忆", run_command: "执行命令", ask_user: "询问用户",
  web_search: "搜索网页", read_webpage: "读取网页", add_integers: "整数相加", multiply_integers: "整数相乘",
};
const toolErrors = {
  ...checkReasons, plan_required: "需先制定计划", invalid_search_arguments: "搜索参数有误",
  shell_command_failed: "命令执行失败", tool_timeout: "工具超时", network_timeout: "网络超时",
  unknown_tool: "工具不存在", tool_execution_error: "工具执行出错", file_not_found: "文件不存在",
  invalid_state_arguments: "状态更新参数有误", invalid_json_arguments: "参数不是有效的 JSON",
  invalid_integer_arguments: "整数参数有误", invalid_question_arguments: "提问参数有误",
  arguments_must_be_object: "参数应为对象", file_access_error: "无法访问文件",
  approval_previously_rejected: "此前已拒绝审批", side_effect_uncertain_read_required: "需先读取文件确认结果",
  invalid_arguments: "参数有误", invalid_plan: "计划格式有误", invalid_path: "文件路径有误",
};

// 事件间隔包含日志写入等开销，与执行器记录的耗时分开显示。
const toolEvents = new Map();
function recordToolEvent({type, data, timestamp}) {
  if (type === "model_responded") {
    const calls = data.message?.tool_calls;
    if (!Array.isArray(calls)) return;
    for (const call of calls) {
      if (!call?.id) continue;
      toolEvents.set(call.id, toolEvents.has(call.id) ? null : {turn: data.turn, name: call.function?.name});
    }
    return;
  }
  const id = data.call_id;
  if (!id || !["tool_requested", "tool_responded"].includes(type)) return;
  const entry = toolEvents.get(id);
  if (entry === null) return;
  if (entry && (entry.name !== data.name || (type === "tool_requested" && entry.start != null))) {
    toolEvents.set(id, null);
    return;
  }
  // ISO 时间戳保留到微秒，先计算差值再取整，避免两端各截一次。
  const fraction = typeof timestamp === "string" && timestamp.match(/\.\d{3}(\d+)/);
  const at = Date.parse(timestamp) + (fraction ? Number("0." + fraction[1]) : 0);
  if (type === "tool_requested") {
    toolEvents.set(id, {...entry, name: data.name, start: at});
  } else if (entry && at >= entry.start) {
    entry.interval = Math.round(at - entry.start);
  }
}

function resultLabel(row) {
  const state = row.ok == null ? "unknown" : row.ok ? "ok" : "failed";
  const label = row.ok == null ? "结果未知" : row.ok ? "成功" : toolErrors[row.error] || row.error || "失败";
  const badge = node("span", "outcome " + state, label);
  if (row.error) badge.title = row.error;
  return badge;
}

function renderOperations(result) {
  const panel = $("operation-report");
  const rows = result.operations.map(op => {
    const event = toolEvents.get(op.call_id);
    const match = event?.name === op.name ? event : null;
    return {...op, turn: op.turn ?? match?.turn, interval: match?.interval};
  });
  const showTurn = rows.some(row => row.turn != null);
  const measured = rows.some(row => row.elapsed_ms != null);
  const intervals = !measured && rows.some(row => row.interval != null);
  const title = node("div", "section-heading report-heading");
  const counts = node("div", "result-counts");
  const passed = rows.filter(row => row.ok === true).length;
  const failed = rows.filter(row => row.ok === false).length;
  if (passed) counts.append(node("span", "ok", passed + " 次成功"));
  if (failed) counts.append(node("span", "failed", failed + " 次失败"));
  if (passed + failed < rows.length) counts.append(node("span", "unknown", (rows.length - passed - failed) + " 次结果未知"));
  title.append(node("h3", "", "工具执行"), counts);
  const headings = ["工具", "结果"];
  if (showTurn) headings.unshift("轮次");
  if (measured || intervals) headings.push(measured ? "执行耗时" : "事件间隔");
  const table = reportTable(headings, rows.map(row => {
    const name = node("div", "tool-name");
    name.append(node("strong", "", toolLabels[row.name] || row.name));
    if (toolLabels[row.name]) name.append(node("code", "", row.name));
    const cells = [name, resultLabel(row)];
    if (showTurn) {
      const phase = row.purpose === "verification" ? "验收" : "未记录";
      cells.unshift(row.turn == null ? phase : "第 " + row.turn + " 轮");
    }
    const ms = measured ? row.elapsed_ms : row.interval;
    if (measured || intervals) cells.push(ms == null ? null : ms.toLocaleString("zh-CN") + " ms");
    return cells;
  }));
  table.className = "table-scroll operation-table";
  if (measured || intervals) table.dataset.timing = measured ? "执行耗时" : "事件间隔";
  panel.replaceChildren(title, table);
  if (intervals) panel.append(node("p", "muted", "本次未记录执行耗时。事件间隔按工具请求和返回的日志时间计算，包含日志写入等开销。"));
  if (measured && rows.some(row => ["run_command", "ask_user"].includes(row.name))) {
    panel.append(node("p", "muted", "执行耗时包含等待审批或用户回答的时间。"));
  }
  if (result.tool_calls > rows.length) panel.append(node("p", "muted", "工具调用次数包含占用预算但未进入执行明细的请求。"));
}

function reportTable(headings, rows) {
  const wrap = node("div", "table-scroll"), table = node("table", "data-table");
  const head = node("thead"), body = node("tbody"), labels = node("tr");
  for (const label of headings) labels.append(node("th", "", label));
  head.append(labels);
  for (const fields of rows) {
    const tr = node("tr");
    for (const [index, field] of fields.entries()) {
      const cell = node("td");
      cell.dataset.label = headings[index];
      if (field?.tagName) cell.append(field);
      else cell.textContent = field ?? "未记录";
      tr.append(cell);
    }
    body.append(tr);
  }
  table.append(head, body);
  wrap.append(table);
  return wrap;
}

function tokenText(result) {
  const total = result?.usage?.total_tokens;
  if (total == null) return "—";
  return result.usage_coverage?.total_tokens === result.model_calls && result.model_calls
    ? total.toLocaleString("zh-CN") : "部分已知";
}

function renderReview(value) {
  const view = $("review"), result = value?.result;
  const demo = value?.metadata?.mode === "approval_demo";
  const specs = value?.metadata?.config?.checks || [];
  view.replaceChildren();
  $("compare-box").hidden = !result || demo;
  const running = value && activeStatuses.has(value.status);
  text("stat-calls", result?.model_calls ?? (running ? observedCalls : "未记录"));
  text("stat-tools", result?.tool_calls ?? (running ? observedTools : "未记录"));
  const total = result?.usage?.total_tokens;
  const covered = result?.usage_coverage?.total_tokens;
  const tokenLabel = total == null ? (running ? "统计中" : "未记录") : tokenText(result);
  text("stat-tokens", tokenLabel === "部分已知" ? total.toLocaleString("zh-CN") : tokenLabel);
  text("token-coverage", tokenLabel === "部分已知" ? "已知 Token" : "总 Token");
  $("operation-report").hidden = demo || !result?.operations?.length;
  if (!$("operation-report").hidden) renderOperations(result);
  if (!value || demo) {
    view.append(node("p", "empty-note", demo ? "演练仅记录审批事件，不计入模型运行对比。" : "选择一次模型运行，查看验收结果、调用明细和基准对比。"));
    return;
  }
  const hasChecks = specs.length || result?.verification_history?.length || result?.checks?.length;
  if (hasChecks) view.append(node("h3", "", "验收记录"));
  if (["verified_file_changed", "workspace_collection_incomplete"].includes(result?.reason)) {
    view.append(node("p", "muted", reasons[result.reason] + " 以下记录仅反映各轮检查时的状态。"));
  }
  if (specs.length) {
    for (const spec of specs) {
      const detail = node("details", "spec-row");
      const label = spec.type === "shell" ? "命令退出码" : spec.path + (spec.pointer || "");
      detail.append(node("summary", "", spec.id + " · " + label),
        node("pre", "", spec.type === "shell" ? spec.command :
          (spec.type === "json_value" ? "JSON 值等于 " : "文本包含 ") + spec.text));
      view.append(detail);
    }
  }
  if (result?.verification_history?.length) {
    for (const batch of result.verification_history) {
      const block = node("section", "batch");
      block.dataset.result = String(batch.passed);
      const state = batch.passed == null ? "中断" : batch.passed ? "通过" : "未通过";
      block.append(node("strong", "", "第 " + batch.attempt + " 次 · " + state),
        node("small", "", "第 " + batch.turn + " 轮 · " + batch.elapsed_ms + " ms"));
      for (const check of batch.checks) {
        const label = check.passed ? "通过" : checkReasons[check.error] || check.error || "未通过";
        block.append(node("p", "", check.id + " · " + label));
      }
      view.append(block);
    }
  } else if (result?.checks?.length) {
    view.append(reportTable(["末次检查", "结果"], result.checks.map(c => [c.id, c.passed ? "通过" : c.error || "未通过"])));
  } else {
    view.append(node("p", "review-note", specs.length ? "尚无检查结果。" : "本次未配置验收条件，回答未经自动验证。"));
  }
  if (!result) {
    view.append(node("p", "muted", value.status === "interrupted" ? "运行中断，未生成终态报告。" : "运行结束后可查看请求耗时和用量。"));
    return;
  }
  const requests = result.model_requests;
  const usage = result.usage || {};
  const metrics = [["输入", usage.prompt_tokens], ["输出", usage.completion_tokens], ["合计", total]]
    .filter(([, count]) => count != null);
  const section = node("section", "usage-section");
  section.append(node("h3", "", "模型用量"));
  if (metrics.length) {
    const summary = node("div", "usage-totals");
    for (const [name, count] of metrics) {
      const label = node("span", "", name + " ");
      label.append(node("strong", "", count.toLocaleString("zh-CN")), node("span", "", " Token"));
      summary.append(label);
    }
    section.append(summary);
  }
  if (requests?.length) {
    if (covered !== requests.length) section.append(node("p", "muted", "仅统计已返回的用量，缺失部分未计入。"));
    const details = node("details", "usage-details");
    details.append(node("summary", "", "逐次请求 · " + (covered == null ? "覆盖率未知" : covered + " / " + requests.length + " 次返回总用量")));
    details.append(reportTable(["轮次 / 尝试", "类型", "输入", "输出", "总量", "耗时 (ms)"],
      requests.map(r => [r.turn + " / " + r.attempt, (r.purpose === "summary" ? "摘要" : "任务") +
        (r.status === "error" ? " · 失败" : r.status === "interrupted" ? " · 中断" : ""),
        r.usage?.prompt_tokens, r.usage?.completion_tokens, r.usage?.total_tokens, r.elapsed_ms])));
    for (const r of requests.filter(row => row.code)) {
      details.append(node("p", "muted", "请求 " + r.model_call + " · " + (reasons[r.code] || r.code)));
    }
    section.append(details);
  } else {
    section.append(node("p", "muted", result.model_calls ? "未记录逐次用量，无法确认是否覆盖全部请求。" : "未记录模型请求。"));
  }
  view.append(section);
}

function renderComparison(data) {
  const {baseline, current, delta} = data;
  const view = $("comparison");
  const difference = (before, after) => before == null || after == null ? "无法核对" : before === after ? "相同" : "不同";
  const rows = [["模型", baseline.model, current.model, difference(baseline.model, current.model)],
    ["终态", statuses[baseline.status], statuses[current.status], difference(baseline.status, current.status)]];
  const unavailable = [];
  for (const [key, label] of Object.entries(metricLabels)) {
    if (baseline.metrics[key] == null && current.metrics[key] == null) {
      unavailable.push(label);
      continue;
    }
    rows.push([label, baseline.metrics[key], current.metrics[key], delta[key] > 0 ? "+" + delta[key] : delta[key] ?? "无法计算"]);
  }
  view.replaceChildren(reportTable(["指标", "基准", "本次", "变化"], rows));
  if (unavailable.length) view.append(node("p", "muted", "两次运行均缺少可比较的" + unavailable.join("、") + "。"));
  for (const [label, names] of [["条件不同", data.changed_conditions], ["无法核对", data.unknown_conditions]]) {
    if (names.length) view.append(node("p", "comparison-note", label + " · " + names.map(k => conditionLabels[k]).join("、")));
  }
  view.append(node("p", "muted", "变化为本次减去基准。用量覆盖不全或文件扫描未完成时，无法计算对应差值。单次对比无法证明因果关系。"));
}

async function compareSelected() {
  const generation = epoch, id = $("baseline").value;
  const current = () => generation === epoch && id === $("baseline").value;
  text("comparison", id ? "读取基准运行…" : "");
  if (!id) return;
  try {
    const data = await api("/api/runs/" + selected + "/compare/" + id);
    if (current()) renderComparison(data);
  } catch (e) {
    if (current()) text("comparison", "无法对比 · " + e.message);
  }
}
