"use strict";
// 只从本次运行报告生成视图。请求记录为空时，不用估算值补齐用量。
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

function reportTable(headings, rows) {
  const wrap = node("div", "table-scroll"), table = node("table", "data-table");
  const head = node("thead"), body = node("tbody"), labels = node("tr");
  for (const label of headings) labels.append(node("th", "", label));
  head.append(labels);
  for (const fields of rows) {
    const tr = node("tr");
    for (const field of fields) tr.append(node("td", "", field ?? "—"));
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
  text("stat-calls", result?.model_calls ?? "—");
  text("stat-tools", result?.tool_calls ?? "—");
  text("stat-tokens", tokenText(result));
  if (!value || demo) {
    view.append(node("p", "empty-note", demo ? "演练仅记录审批事件，不计入模型运行对比。" : "选择一次模型运行，查看验收结果、调用明细和基准对比。"));
    return;
  }
  const title = node("h3", "", "验收记录");
  view.append(title);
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
    view.append(node("p", "muted", specs.length ? "尚无检查结果。" : "没有配置验收条件。"));
  }
  if (!result) {
    view.append(node("p", "muted", value.status === "interrupted" ? "运行中断，未生成终态报告。" : "运行结束后可查看请求耗时和用量。"));
    return;
  }
  view.append(node("h3", "", "请求与用量"));
  const requests = result.model_requests;
  if (requests?.length) {
    const covered = result.usage_coverage.total_tokens;
    view.append(node("p", "muted", "供应商返回总 Token 的请求占 " + covered + " / " + requests.length +
      "，已知合计 " + (result.usage.total_tokens ?? "—") + "。缺失值不计为零。"));
    view.append(reportTable(["轮次 / 尝试", "类型", "输入", "输出", "总量", "耗时 ms"],
      requests.map(r => [r.turn + " / " + r.attempt, (r.purpose === "summary" ? "摘要" : "任务") +
        (r.status === "error" ? " · 失败" : r.status === "interrupted" ? " · 中断" : ""),
        r.usage.prompt_tokens, r.usage.completion_tokens, r.usage.total_tokens, r.elapsed_ms])));
    for (const r of requests.filter(row => row.code)) {
      view.append(node("p", "muted", "请求 " + r.model_call + " · " + (reasons[r.code] || r.code)));
    }
  } else {
    view.append(node("p", "muted", result.model_calls ? "该记录没有逐次用量，无法确认覆盖率。" : "未记录模型请求。"));
  }
  if (result.operations?.length) {
    view.append(node("h3", "", "工具执行"),
      reportTable(["轮次", "工具", "结果", "耗时 ms"], result.operations.map(row =>
        [row.turn, row.name, row.ok == null ? "未知" : row.ok ? "成功" : row.error || "失败", row.elapsed_ms])),
      node("p", "muted", "工具耗时包括等待审批或回答的时间。被整批拒绝的调用占预算，未进入执行明细。"));
  }
}

function renderComparison(data) {
  const {baseline, current, delta} = data;
  const view = $("comparison");
  const rows = [["模型", baseline.model, current.model, null],
    ["终态", statuses[baseline.status], statuses[current.status], null]];
  for (const [key, label] of Object.entries(metricLabels)) {
    rows.push([label, baseline.metrics[key], current.metrics[key], delta[key] > 0 ? "+" + delta[key] : delta[key]]);
  }
  view.replaceChildren(reportTable(["指标", "基准", "本次", "变化"], rows));
  for (const [label, names] of [["条件不同", data.changed_conditions], ["无法核对", data.unknown_conditions]]) {
    if (names.length) view.append(node("p", "comparison-note", label + " · " + names.map(k => conditionLabels[k]).join("、")));
  }
  view.append(node("p", "muted", "变化为本次减去基准。用量覆盖不全或文件扫描未完成时，对应差值留空。单次对比无法证明因果关系。"));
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
