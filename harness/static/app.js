"use strict";
const $ = (id) => document.getElementById(id);
const MAX_VISIBLE_EVENTS = 300;
let token = "", selected = "", cursor = 0, epoch = 0, loading = false, posting = false;
let snapshot = null, runs = [], nextHistory = 0, activeTab = "answer";
let lastNetworkKey = "";
let lastRulesContent = null;
let currentSession = null, pendingRunRequest = null;
let editingMemory = null, memoryBusy = false, memoryGeneration = 0;
let lastReportKey = "";
let displayedLogs = 0, observedTurn = 0, lastAnswerKey = "", lastPlanKey = "", lastHistoryKey = "", prefilledRun = "", formDirty = false;
const seen = new Set();
const statuses = {running: "运行中", verifying: "正在检查", awaiting_approval: "等待审批", cancelling: "正在取消", cancelled: "已取消", completed: "指定检查通过", verification_failed: "检查失败", unverified: "已结束 · 未验证", failed: "执行失败", budget_exceeded: "预算耗尽", interrupted: "运行已中断"};
const activeStatuses = new Set(["running", "verifying", "awaiting_approval", "cancelling"]);
statuses.awaiting_user = "等待你的回答";
activeStatuses.add("awaiting_user");
const reasons = {configured_checks_failed: "配置检查未全部通过，详见检查证据。", repeated_tool_failure: "连续相同工具失败达到上限，已停止派发。", tool_call_limit: "剩余工具预算不足，已阻止整批调用。", process_termination_unconfirmed: "Docker 客户端或容器清理未确认；已停止后续操作，请核查 sandbox.json 中的资源。", turn_limit: "已达到模型交互轮数上限，未收到有效的最终答复。请查看执行轨迹；需要继续时可调整 max_turns 后发起新任务。", model_call_limit: "已达到模型请求次数上限（包含重试），未收到最终答复。", total_timeout: "已达到本次运行的总时长上限。", input_char_limit: "模型输入超过上下文字符预算。", model_request_timeout: "模型请求超时，有限重试后仍未成功。"};
Object.assign(reasons, {
  session_pending_mismatch: "工具反馈与待处理的调用不一致，已保留原记录并停止运行。",
  workspace_collection_incomplete: "产物扫描未完成，无法确认最终结果。请查看工作区清单。",
  verified_file_changed: "受检文件在验收后发生变化或被删除，最终产物未通过核对。",
  model_completion_token_limit: "模型生成达到单次 token 上限，响应被截断。",
  completion_token_limit: "模型生成达到单次 token 上限，未取得完整答复。可调整 max_completion_tokens 后重新运行。",
  model_incomplete_response: "模型返回了未完成的响应，请查看错误事件与配置。",
  model_content_filtered: "模型服务过滤了响应，未取得可用答复。",
});
const eventNames = {verified_file_changed: "受检文件已变化", workspace_prepared: "材料已复制", workspace_collected: "产物差异已采集", workspace_selected: "已选择工作副本", verification_started: "开始检查", verification_finished: "检查结束", check_started: "执行检查项", check_finished: "检查项结果", model_repair_requested: "请求修正模型格式", run_started: "运行开始", rules_loaded: "规范已加载", plan_updated: "计划变更", memory_updated: "记忆更新", model_requested: "请求模型", model_responded: "模型回复", tool_requested: "调用工具", tool_responded: "工具反馈", model_error: "模型错误", model_retry_scheduled: "请求重试", context_history_limited: "历史裁剪", final_response_requested: "请求最终答复", tool_dispatch_blocked: "已阻止工具调用", cancel_requested: "请求取消", approval_requested: "等待审批", approval_decided: "审批决定", approval_cancelled: "审批已取消", approval_expired: "审批已过期", simulated_action_completed: "模拟操作完成", run_finished: "运行结束"};
Object.assign(eventNames, {network_request: "发送网络请求", network_response: "收到网络响应", network_error: "网络错误",
  network_retry_scheduled: "网络请求重试", network_operation: "联网工具结束", model_concise_answer_requested: "请求精简收尾"});
Object.assign(eventNames, {user_question_requested: "等待用户回答", user_answer_received: "已接收回答",
  user_answer_used: "回答已进入模型请求", user_question_expired: "问题已过期", user_question_cancelled: "问题已取消",
  tool_batch_rejected: "整批工具已拒绝"});
reasons.user_wait_timeout = "等待用户回答超过时限，任务已结束。";
Object.assign(eventNames, {session_loaded: "会话已加载", session_group_saved: "会话交互已保存",
  session_run_finished: "会话运行状态已保存", session_error: "会话存储错误"});
Object.assign(reasons, {redis_unavailable: "Redis 不可达，任务已停止。", session_missing_or_expired: "会话不存在或已过期，请明确新建会话。",
  session_version_unsupported: "此会话使用旧版协议，请新建会话；历史运行记录仍可查看。",
  session_data_corrupt: "会话数据损坏，已停止，未重建或替换。", session_group_limit: "会话达到交互组上限，请新建会话。",
  session_byte_limit: "会话达到容量上限，已停止追加。"});
Object.assign(eventNames, {context_measured: "上下文计量", summary_requested: "请求累计摘要",
  summary_responded: "收到摘要回复", summary_updated: "累计摘要已保存", summary_failed: "摘要失败并停止",
  summary_model_error: "摘要模型错误", summary_retry_scheduled: "摘要请求重试"});
Object.assign(reasons, {summary_model_call_reserve: "模型调用预算不足以生成摘要并保留最终回答，任务已停止。",
  summary_invalid_response: "摘要结构、长度或来源校验失败，覆盖范围未推进。", summary_not_reduced: "摘要未减少输入占用，任务已停止。",
  summary_request_timeout: "摘要请求超时，任务已停止。", summary_input_char_limit: "摘要请求超过字符预算，任务已停止。",
  summary_input_still_exceeded: "摘要后输入仍超过字符预算，任务已停止。",
  summary_input_token_limit: "摘要请求或摘要后输入超过可用 token 窗口，任务已停止。",
  input_token_limit: "模型输入与输出预留超过可用 token 窗口。", tokenizer_unavailable: "配置的 tokenizer 不可用，任务已停止。"});
function text(id, value) { if ($(id).textContent !== String(value ?? "")) $(id).textContent = value ?? ""; }
function pretty(value) { return JSON.stringify(value, null, 2); }
function node(tag, className, content) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (content !== undefined) element.textContent = content;
  return element;
}
function error(message = "") { text("error", message); $("error").hidden = !message; }
function dateText(value, timeOnly = false) {
  if (!value || !Number.isFinite(new Date(value).getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", timeOnly ? {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false} :
    {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false}).format(new Date(value));
}
function duration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const value = Math.max(0, Math.round(seconds));
  return value < 60 ? value + " 秒" : Math.floor(value / 60) + " 分 " + value % 60 + " 秒";
}
function clipped(value, length = 160) { const s = String(value ?? ""); return s.length > length ? s.slice(0, length) + "…" : s; }
async function api(path, body) {
  const options = {headers: {"X-Harness-Token": token}, cache: "no-store"};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || "HTTP " + response.status);
  return value;
}
function controls() {
  const active = runs.some((run) => activeStatuses.has(run.status)) || (snapshot && activeStatuses.has(snapshot.status));
  $("start").disabled = posting || active || !currentSession;
  $("new-session").disabled = posting || active;
  $("continue-session").disabled = posting || active || !snapshot?.metadata?.session_id;
  $("demo").disabled = posting || active;
  $("reset-task").disabled = posting;
  $("workspace").disabled = posting;
  $("history").disabled = posting;
  $("cancel").disabled = posting || !snapshot || !activeStatuses.has(snapshot.status) || snapshot.finalizing || snapshot.status === "cancelling";
  const pending = snapshot && snapshot.approval && snapshot.approval.status === "pending" && snapshot.status === "awaiting_approval";
  $("approve").disabled = posting || !pending;
  $("reject").disabled = posting || !pending;
  const questionPending = snapshot?.status === "awaiting_user" && snapshot?.question?.status === "pending";
  $("user-answer").disabled = posting || !questionPending;
  $("submit-answer").disabled = posting || !questionPending || !$("user-answer").value?.trim();
  $("copy-answer").disabled = !snapshot?.result?.answer;
  $("memory-save").disabled = posting || memoryBusy || active;
  $("memory-refresh").disabled = memoryBusy;
  $("memory-reset").disabled = memoryBusy;
}

Object.assign(eventNames, {long_term_memory_selected: "已检索长期记忆",
  long_term_memory_invalidated: "旧记忆依赖已失效", long_term_memory_error: "长期记忆错误"});
Object.assign(reasons, {memory_unavailable: "SQLite 长期记忆不可用，任务已停止。",
  memory_changed_during_run: "本次依赖的长期条目已变化或失效，任务已停止，请核对后发起新任务。"});
function memoryScope() {
  return {workspace: $("workspace").value, scope: $("memory-scope").value,
    global_authorized: $("memory-scope").value === "global" && $("memory-global-consent").checked};
}
function memoryContext() {
  return {generation: memoryGeneration, scope: memoryScope()};
}
function memoryContextCurrent(context) {
  return context.generation === memoryGeneration && pretty(context.scope) === pretty(memoryScope());
}
function resetMemory() {
  editingMemory = null;
  for (const id of ["memory-topic", "memory-content", "memory-source", "memory-expiry"]) $(id).value = "";
  text("memory-editing", "新增条目"); text("memory-save", "明确保存");
}
function invalidateMemoryScope() {
  memoryGeneration++;
  resetMemory(); $("memory-list").replaceChildren();
  text("memory-status", "范围已变化，请重新查看条目。");
}
function setWorkspace(value) {
  if ($("workspace").value === value) return;
  $("workspace").value = value;
  invalidateMemoryScope();
}
async function loadMemories(context) {
  if (!memoryContextCurrent(context)) return;
  const {scope} = context;
  let value;
  try {
    value = await api("/api/memory/list", scope);
  } catch (e) {
    if (memoryContextCurrent(context)) text("memory-status", "读取条目失败：" + e.message + "。请在当前范围重新刷新。");
    return;
  }
  if (!memoryContextCurrent(context)) return;
  const list = $("memory-list"); list.replaceChildren();
  for (const entry of value.entries) {
    const item = node("article", "saved-memory-entry");
    item.append(node("strong", "", entry.topic), node("p", "", entry.content),
      node("p", "muted", entry.kind + " · v" + entry.version + " · " + entry.scope),
      node("p", "muted", "来源：" + entry.source + " · 更新：" + dateText(entry.updated_at)),
      node("p", "muted", "条目：" + entry.id + (entry.valid_until ? " · 失效：" + dateText(entry.valid_until) : "")));
    const edit = node("button", "outline compact", "修改此条目"); edit.type = "button";
    edit.addEventListener("click", () => {
      if (memoryBusy || !memoryContextCurrent(context)) return;
      editingMemory = {id: entry.id, version: entry.version, context};
      $("memory-topic").value = entry.topic; $("memory-content").value = entry.content;
      $("memory-source").value = entry.source; $("memory-kind").value = entry.kind;
      if (entry.valid_until) {
        const date = new Date(entry.valid_until);
        $("memory-expiry").value = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      } else $("memory-expiry").value = "";
      text("memory-editing", "正在修改 " + entry.id + " · v" + entry.version);
      text("memory-save", "明确更新此条目");
    });
    const remove = node("button", "outline compact", "删除此条目"); remove.type = "button";
    remove.addEventListener("click", () => {
      if (!memoryContextCurrent(context)) return;
      void memoryOperation(() => mutateMemory("delete", context, {id: entry.id, version: entry.version}));
    });
    const actions = node("div", "actions"); actions.append(edit, remove); item.append(actions); list.append(item);
  }
  text("memory-status", value.entries.length + " 条 · " + (scope.scope === "global" ? "全局偏好" : scope.workspace));
}
async function mutateMemory(action, context, fields) {
  if (!memoryContextCurrent(context)) return;
  const {scope} = context;
  const label = scope.scope === "global" ? "全局偏好" : "项目 " + scope.workspace;
  const verb = {create: "新增", update: "更新", delete: "删除"}[action];
  // A submitted write keeps its original scope, even if the user switches projects while waiting.
  $("memory-operation-status").hidden = false;
  text("memory-operation-status", label + "：正在" + verb + "条目。");
  try {
    await api("/api/memory/" + action, {...scope, ...fields});
  } catch (e) {
    text("memory-operation-status", label + "：" + verb + "未确认：" + e.message + "。请在该范围刷新核对后再操作。");
    return;
  }
  text("memory-operation-status", label + "：已" + verb + "条目；后续输入按最新条目状态检索，原始审计记录保留。");
  if (!memoryContextCurrent(context)) return;
  resetMemory(); await loadMemories(context);
}
async function memoryOperation(operation) {
  if (memoryBusy) return;
  const context = memoryContext();
  memoryBusy = true; controls();
  try { await operation(context); }
  catch (e) {
    if (memoryContextCurrent(context)) text("memory-status", "操作未确认：" + e.message + "。请刷新核对版本后再操作。");
  }
  finally { memoryBusy = false; controls(); }
}
$("memory-refresh").addEventListener("click", () => void memoryOperation(loadMemories));
$("memory-reset").addEventListener("click", resetMemory);
for (const id of ["memory-scope", "memory-global-consent"]) {
  $(id).addEventListener("change", invalidateMemoryScope);
}
$("memory-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void memoryOperation(async (context) => {
    if (editingMemory && !memoryContextCurrent(editingMemory.context)) throw new Error("作用范围已变化，请重新查看条目");
    const fields = {topic: $("memory-topic").value, content: $("memory-content").value,
      kind: $("memory-kind").value, source: $("memory-source").value,
      valid_until: $("memory-expiry").value ? new Date($("memory-expiry").value).toISOString() : null};
    if (editingMemory) Object.assign(fields, {id: editingMemory.id, version: editingMemory.version});
    await mutateMemory(editingMemory ? "update" : "create", context, fields);
  });
});
const tabs = ["answer", "review", "files", "trace", "tools", "context"];
let serviceChecks = [], checkRows = [], finishedReading = false;
let observedCalls = 0, observedTools = 0;

function countInputs() {
  text("input-count", $("input-files").value.split(/\r?\n/).filter(line => line.trim()).length);
}
function countChecks() {
  const count = serviceChecks.length + checkRows.length;
  text("check-count", count);
  $("add-check").disabled = count >= 20;
}
function addCheck(spec = {}) {
  if (serviceChecks.length + checkRows.length >= 20) return;
  const box = node("div", "check-editor"), type = node("select"), path = node("input");
  const pointer = node("input"), expected = node("textarea"), remove = node("button", "text-button", "移除");
  const top = node("div", "actions");
  for (const [value, label] of [["file_contains", "文本包含"], ["json_value", "JSON 字段值"]]) {
    const option = node("option", "", label); option.value = value; type.append(option);
  }
  type.value = spec.type || "file_contains";
  type.setAttribute("aria-label", "检查类型");
  path.value = spec.path || ""; path.placeholder = "文件相对路径"; path.required = true;
  pointer.value = spec.pointer || ""; pointer.placeholder = "指针，如 /items/0/price"; pointer.maxLength = 512;
  expected.value = spec.text || ""; expected.maxLength = 4000; expected.required = true; expected.rows = 2;
  path.setAttribute("aria-label", "验收文件相对路径");
  pointer.setAttribute("aria-label", "JSON 指针，留空表示根节点");
  expected.setAttribute("aria-label", "预期值");
  function switchType() {
    pointer.hidden = type.value !== "json_value";
    expected.placeholder = pointer.hidden ? "应包含的文本" : 'JSON 标量，如 315、true 或 "完成"';
  }
  switchType();
  type.addEventListener("change", switchType);
  box.addEventListener("input", () => { formDirty = true; });
  const row = {type, path, pointer, expected};
  remove.type = "button";
  remove.addEventListener("click", () => {
    checkRows = checkRows.filter(item => item !== row);
    formDirty = true; box.remove(); countChecks();
  });
  top.append(type, remove); box.append(top, path, pointer, expected);
  $("check-list").append(box); checkRows.push(row); countChecks();
}
function taskChecks() {
  let id = 0;
  return checkRows.map(row => {
    do { id++; } while (serviceChecks.includes("task-" + id));
    const item = {id: "task-" + id, type: row.type.value, path: row.path.value.trim(), text: row.expected.value};
    if (item.type === "json_value") item.pointer = row.pointer.value;
    return item;
  });
}
function setExample(kind) {
  const order = kind === "json";
  const checks = order
    ? [["/quantity", "105"], ["/unit_price", "3"], ["/total", "315"]].map(
        ([pointer, text]) => ({type: "json_value", path: "order.json", pointer, text}))
    : ["## 已完成", "## 待跟进", "已完成订单导入", "待跟进异常订单复核"].map(
        text => ({path: "handoff.md", text}));
  if (serviceChecks.length + checks.length > 20) return error("服务配置已占用检查名额，无法载入完整示例。");
  if (($("task").value || checkRows.length || $("input-files").value) && !window.confirm("用示例替换当前目标、文件列表和任务验收条件？")) return;
  formDirty = true;
  $("task").value = order
    ? "先记录计划。用加法工具算出 47 和 58 两批订单的总件数，再用乘法工具将结果乘以单价 3。把件数 quantity、单价 unit_price 和总金额 total 以数字写入 order.json，最后简要报告结果。"
    : "在 handoff.md 中编写项目交接清单，使用二级标题「已完成」和「待跟进」。在对应章节分别原样写入「已完成订单导入」和「待跟进异常订单复核」。最后概括文件内容。";
  $("input-files").value = ""; countInputs();
  text("task-count", $("task").value.length + " 字");
  $("check-list").replaceChildren(); checkRows = [];
  checks.forEach(addCheck); $("check-options").open = true;
  $("task").focus();
}
$("input-files").addEventListener("input", () => { formDirty = true; countInputs(); });
$("add-check").addEventListener("click", () => { formDirty = true; addCheck(); });
$("example-json").addEventListener("click", () => setExample("json"));
$("example-text").addEventListener("click", () => setExample("text"));
$("baseline").addEventListener("change", () => void compareSelected());
$("open-review").addEventListener("click", () => setTab("review", true));
$("history-search").addEventListener("input", renderHistory);
$("reset-task").addEventListener("click", () => {
  if (formDirty && ($("task").value || checkRows.length || $("input-files").value) && !window.confirm("清空当前任务草稿并开始新任务？运行记录会保留。")) return;
  $("task").value = ""; $("input-files").value = ""; text("task-count", "0 字");
  $("check-list").replaceChildren(); checkRows = []; countChecks(); countInputs();
  $("check-options").open = false; $("material-options").open = false;
  currentSession = null; pendingRunRequest = null; formDirty = false; prefilledRun = "";
  text("session-state", "先新建会话，或从历史任务继续。");
  select(""); $("workspace").focus();
});

function setTab(name, focus = false) {
  if (!tabs.includes(name)) return;
  activeTab = name;
  for (const key of tabs) {
    $("tab-" + key).setAttribute("aria-selected", String(key === name));
    $("tab-" + key).tabIndex = key === name ? 0 : -1;
    $("panel-" + key).hidden = key !== name;
  }
  if (focus) $("tab-" + name).focus();
}
function inlineContent(target, value) {
  const tick = String.fromCharCode(96);
  const tokens = String(value).split(new RegExp("(\\[[^\\]\\n]+\\]\\(https?://[^\\s)]+\\)|\\*\\*[^*]+\\*\\*|" + tick + "[^" + tick + "]+" + tick + ")", "g"));
  for (const part of tokens) {
    const link = part.match(/^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/);
    if (link) target.append(sourceLink(link[1], link[2]));
    else if (part.startsWith("**") && part.endsWith("**") && part.length > 4) target.append(node("strong", "", part.slice(2, -2)));
    else if (part.startsWith(tick) && part.endsWith(tick) && part.length > 2) target.append(node("code", "", part.slice(1, -1)));
    else target.append(document.createTextNode(part));
  }
}
function sourceLink(label, url) {
  try {
    const parsed = new URL(url);
    if (!["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password || /[\s\\\u0000-\u001f]/.test(url)) throw new Error();
    const link = node("a", "", label);
    link.href = parsed.href; link.target = "_blank"; link.rel = "noopener noreferrer";
    return link;
  } catch { return node("span", "", label + " · 无效来源链接"); }
}
function renderSources(network, citations) {
  const key = pretty({network, citations});
  if (key === lastNetworkKey) return;
  lastNetworkKey = key;
  const target = $("web-sources"); target.replaceChildren();
  target.append(node("h3", "", "网络来源"));
  target.append(node("p", "muted", network?.available ? "联网已启用 · 搜索请求 " + (network.requests?.search || 0) + " · 正文提取 " + (network.requests?.extract || 0) :
    network?.unavailable_reason === "network_key_missing" ? "联网不可用：缺少 Tavily 密钥" : "本次运行未启用联网"));
  for (const source of network?.sources || []) {
    const details = node("details", "context-details"), summary = node("summary");
    summary.append(document.createTextNode(source.source_id + " · "), sourceLink(source.title || source.url, source.url));
    details.append(summary, node("p", "muted", "记录时间：" + dateText(source.fetched_at || source.observed_at)));
    if (source.document_id) {
      details.append(node("p", "", "已保存提取正文 " + source.stored_chars + " 字符；已读范围：" +
        (source.read_ranges || []).map((range) => range.join("–")).join("、") + "。" +
        (source.saved_body_fully_read ? "已读完保存的正文。" : "尚未读完保存的正文。") +
        (source.storage_truncated ? "正文超过存储上限，保存内容已截断。" : "") + "无法保证提取结果等于原网页完整内容。"));
    } else details.append(node("p", "", "仅取得搜索摘要，尚未读取正文。"));
    const raw = node("details"); raw.append(node("summary", "", "来源记录详情"), node("pre", "", pretty(source)));
    details.append(raw);
    target.append(details);
  }
  if (citations?.unknown?.length) target.append(node("p", "", "回答包含未知来源编号：" + citations.unknown.join("、")));
}
function renderMarkdown(target, value, className = "answer-content") {
  value = String(value ?? "");
  target.replaceChildren();
  const tick = String.fromCharCode(96), fence = tick.repeat(3);
  if (!/(^#{1,6} |^\s*[-*]\s|^\s*\d+\.\s|\*\*|^\||\[[^\]]+\]\(https?:\/\/)/m.test(value) && !value.includes(tick)) {
    target.textContent = value; target.className = className + " plain-line"; return;
  }
  target.className = className;
  const lines = value.replace(/\r\n/g, "\n").split("\n");
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index++; continue; }
    if (line.trimStart().startsWith(fence)) {
      const content = []; index++;
      while (index < lines.length && !lines[index].trimStart().startsWith(fence)) content.push(lines[index++]);
      if (index < lines.length) index++;
      const pre = node("pre"); pre.append(node("code", "", content.join("\n"))); target.append(pre); continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      const h = node("h" + Math.min(heading[1].length, 3)); inlineContent(h, heading[2]); target.append(h); index++; continue;
    }
    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) { target.append(node("hr")); index++; continue; }
    if (line.trim().startsWith("|") && index + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[index + 1])) {
      const table = node("table"), head = node("thead"), body = node("tbody");
      const cells = (s) => s.trim().replace(/^\||\|$/g, "").split("|");
      const row = node("tr");
      for (const cell of cells(line)) { const th = node("th"); inlineContent(th, cell.trim()); row.append(th); }
      head.append(row); index += 2;
      while (index < lines.length && lines[index].trim().startsWith("|")) {
        const tr = node("tr");
        for (const cell of cells(lines[index++])) { const td = node("td"); inlineContent(td, cell.trim()); tr.append(td); }
        body.append(tr);
      }
      table.append(head, body); const scroll = node("div", "table-scroll"); scroll.append(table); target.append(scroll); continue;
    }
    const bullet = line.match(/^\s*(?:[-*]\s+|\d+\.\s+)(.+)$/);
    if (bullet) {
      const ordered = /^\s*\d+\./.test(line), list = node(ordered ? "ol" : "ul");
      while (index < lines.length) {
        const item = lines[index].match(ordered ? /^\s*\d+\.\s+(.+)$/ : /^\s*[-*]\s+(.+)$/);
        if (!item) break;
        const li = node("li"); inlineContent(li, item[1]); list.append(li); index++;
      }
      target.append(list); continue;
    }
    if (line.startsWith("> ")) {
      const quote = node("blockquote"); inlineContent(quote, line.slice(2)); target.append(quote); index++; continue;
    }
    const p = node("p", "plain-line"); inlineContent(p, line); target.append(p); index++;
  }
}
function renderAnswer(value) {
  renderMarkdown($("answer"), value);
}
function emptyAnswer(title, description) {
  $("answer").replaceChildren();
  $("answer").className = "answer-content";
  const empty = node("div", "answer-empty");
  empty.append(node("span", "empty-orbit", "⌁"), node("h2", "", title), node("p", "", description));
  $("answer").append(empty);
}
function render(value) {
  snapshot = value;
  $("examples").hidden = true; $("answer-toolbar").hidden = false; $("verification-note").hidden = false;
  text("result-heading", value.metadata?.mode === "approval_demo" ? "审批演练" : "任务结果");
  renderReview(value);
  const metadata = value.metadata || {}, result = value.result, config = metadata.config || {};
  renderSources(value.network || result?.network, result?.citation_check);
  text("status", statuses[value.status] || value.status);
  text("overview-badge", value.finalizing ? "正在保存结果" : value.status === "unverified" ? "未验证" : statuses[value.status] || value.status);
  $("overview-badge").dataset.status = value.status;
  $("status-symbol").dataset.state = value.status;
  text("status-symbol", value.status === "completed" ? "✓" : ["failed", "verification_failed", "budget_exceeded"].includes(value.status) ? "!" : activeStatuses.has(value.status) ? "◌" : "○");
  text("result-subtitle", metadata.task || "选择示例或填写任务目标");
  $("result-subtitle").title = metadata.task || "";
  text("run-meta", displayRunId(value.run_id)); $("run-meta").title = value.run_id;
  text("metadata", pretty({metadata, sandbox: value.sandbox}));
  const seconds = result?.elapsed_seconds ?? (metadata.started_at && activeStatuses.has(value.status) ? (Date.now() - new Date(metadata.started_at).getTime()) / 1000 : undefined);
  const plan = value.state?.plan || [], completed = plan.filter((step) => step.status === "completed").length;
  text("result-duration", "耗时 " + duration(seconds) + (plan.length ? " · " + completed + "/" + plan.length + " 步" : ""));
  text("started-at", dateText(metadata.started_at)); text("finished-at", dateText(result?.finished_at)); text("elapsed", duration(seconds));
  const usedTurns = result?.turns ?? observedTurn;
  text("turn-progress", usedTurns + " / " + (config.max_turns ?? "—"));
  text("overview-workspace", metadata.workspace || "—"); $("overview-workspace").title = metadata.workspace || "";
  text("overview-model", config.model || metadata.mode || "—"); $("overview-model").title = config.model || "";
  const finalPolicy = metadata.final_response_policy === "reserve_last_turn" ? "最后一轮仅用于最终答复。" : "该历史运行未启用收尾轮次预留。";
  text("run-limits", metadata.mode === "approval_demo" ? "审批演练，不调用模型。" :
    "模型交互轮数：" + (result?.turns ?? "待统计") + " / " + (config.max_turns ?? "未知") + "；单次请求时限：" + (config.request_timeout_seconds ?? "未知") + " 秒；总时限：" + (config.total_timeout_seconds ?? "未知") + " 秒。" + finalPolicy);
  text("plan-progress", plan.length ? completed + " / " + plan.length + " 已完成" : "尚未建立计划");
  $("plan-progress-bar").value = plan.length ? completed / plan.length * 100 : 0;
  const planKey = value.run_id + pretty(plan);
  if (planKey !== lastPlanKey) {
    lastPlanKey = planKey; const list = $("plan"); list.replaceChildren();
    for (const [index, step] of plan.entries()) {
      const li = node("li", "plan-step"); li.dataset.status = step.status;
      const info = node("div");
      info.append(node("div", "step-title", step.goal), node("p", "step-condition", step.completion_condition));
      li.append(node("span", "step-number", step.status === "completed" ? "✓" : String(index + 1)), info);
      li.title = ({"completed": "已完成", "in_progress": "进行中", "pending": "待开始", "blocked": "已阻塞"}[step.status] || step.status) + "：" + step.goal + "\n完成条件：" + step.completion_condition;
      list.append(li);
    }
    if (!plan.length) list.append(node("li", "empty-note", "尚无计划，简单问答可直接回答"));
  }
  text("memory", pretty(value.state?.memory || {}));
  text("summary-version", value.summary?.version ? "版本 " + value.summary.version + " · 覆盖至完整交互组 " + value.summary.covered_group_seq : "尚无累计摘要");
  text("context-summary", value.summary?.text || "尚未达到摘要触发条件");
  text("long-term-used", pretty(value.long_term_memory || {entries: [], references: []}));
  text("context-usage", value.context ? "输入估算 " + value.context.input_tokens_estimate + " tokens；压缩阈值 "
    + value.context.threshold_tokens + " tokens；模型窗口 " + value.context.model_context_window + " tokens；实际输入 "
    + value.context.input_chars + " 字符；保留 " + value.context.retained_groups + " 个完整组。供应商实际用量见模型与摘要事件。" : "尚无输入计量记录");
  const rules = value.rules;
  text("rules-version", rules ? (rules.present ? "版本 SHA256 " + rules.sha256 : "根目录无 AGENTS.md") : "本次尚未加载规范");
  const rulesContent = rules ? rules.content || "暂无规范内容" : "暂无记录";
  if (rulesContent !== lastRulesContent) {
    renderMarkdown($("rules"), rulesContent, "answer-content context-markdown");
    text("rules-raw", rules ? rules.content : "暂无记录");
    lastRulesContent = rulesContent;
  }
  const answer = result ? (result.answer || reasons[result.reason] || "运行结束：" + result.reason) : null;
  const answerKey = value.run_id + value.status + (answer || "");
  if (answerKey !== lastAnswerKey) {
    lastAnswerKey = answerKey;
    if (answer) renderAnswer(answer);
    else if (value.status === "interrupted") emptyAnswer("运行已中断", "未生成最终报告，可以查看已保存的执行轨迹。");
    else emptyAnswer(value.status === "awaiting_user" ? "需要补充信息" : value.status === "awaiting_approval" ? "等待你的决定" : "任务正在执行", "可以查看最新进展，最终回答将在这里呈现。");
  }
  text("answer-label", result ? "本次任务的最终回复" : "等待任务结果");
  text("verification", value.checks.verified ? "仅所配置检查项通过；其他需求仍需核对。" : value.checks.note);
  const attention = $("attention");
  const issues = [];
  if (result?.answer && !result.verified && reasons[result.reason]) issues.push(reasons[result.reason]);
  const failed = result?.operations?.filter(row => row.ok === false) || [];
  if (failed.length) issues.push("工具失败 " + failed.length + " 次，涉及 " + [...new Set(failed.map(row => row.name))].join("、"));
  if (result?.unfinished_steps?.length) issues.push("计划中仍有 " + result.unfinished_steps.length + " 步未标记完成");
  if (result?.unresolved?.length) issues.push("待确认事项 " + result.unresolved.length + " 项");
  attention.hidden = !issues.length;
  text("attention", issues.join(" · "));
  const report = $("completion-report");
  const reportData = result && (result.checks || result.operations) ? {
      status: statuses[value.status] || value.status, reason: result.reason,
      checks: result.checks || [], operations: result.operations || [], artifacts: result.artifacts || [],
      unfinished_steps: result.unfinished_steps || [], unresolved: result.unresolved || [], scope: result.completion_scope, sandbox: value.sandbox,
  } : null;
  const reportKey = value.run_id + pretty(reportData);
  if (reportKey !== lastReportKey) {
    const wasOpen = report.dataset.runId === value.run_id && Boolean(report.firstElementChild?.open);
    report.replaceChildren();
    report.dataset.runId = value.run_id;
    if (reportData) {
      const details = node("details", "context-details");
      details.open = wasOpen;
      details.append(node("summary", "", "检查证据、操作与未完成事项"), node("pre", "", pretty(reportData)));
      report.append(details);
    }
    lastReportKey = reportKey;
  }
  const artifacts = $("artifacts"); artifacts.replaceChildren();
  for (const artifact of value.artifacts) {
    const li = node("li");
    const label = {added: "新增", modified: "修改", deleted: "删除"}[artifact.change];
    li.append(node("strong", "", artifact.path), node("span", "", label + (artifact.bytes == null ? "" : " · " + artifact.bytes + " 字节")));
    if (artifact.sha256) li.append(node("small", "", "SHA256 " + artifact.sha256));
    if (artifact.change !== "deleted" && value.result) {
      const actions = node("div", "actions"), preview = node("pre");
      preview.hidden = true;
      const run = value.run_id;
      async function loadArtifact() {
        const response = await fetch("/api/runs/" + run + "/artifact?path=" + encodeURIComponent(artifact.path),
          {headers: {"X-Harness-Token": token}});
        if (!response.ok) throw new Error("文件已变化、不可读取或超限");
        return response.blob();
      }
      const button = node("button", "", "取回文件");
      button.addEventListener("click", async () => {
        try {
          const blob = await loadArtifact();
          if (selected !== run) return;
          const url = URL.createObjectURL(blob);
          const link = node("a"); link.href = url; link.download = artifact.path.split("/").pop(); link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (e) { if (selected === run) error(e.message); }
      });
      actions.append(button);
      if (artifact.bytes <= 65536) {
        const toggle = node("button", "", "预览文本");
        toggle.addEventListener("click", async () => {
          if (!preview.hidden) {
            preview.hidden = true; toggle.textContent = "预览文本"; return;
          }
          toggle.disabled = true;
          try {
            const blob = await loadArtifact();
            const content = new TextDecoder("utf-8", {fatal: true}).decode(await blob.arrayBuffer());
            if (content.includes("\0")) throw new TypeError();
            preview.textContent = content || "（空文件）";
          } catch (e) {
            preview.textContent = e instanceof TypeError ? "无法预览为 UTF-8 文本。" : e.message;
          } finally {
            toggle.disabled = false; preview.hidden = false; toggle.textContent = "收起预览";
          }
        });
        actions.append(toggle);
      }
      li.append(actions, preview);
    }
    artifacts.append(li);
  }
  if (!value.artifacts.length) artifacts.append(node("li", "empty-note", "本次运行没有生成文件，问答类任务可直接返回回答。"));
  text("file-count", value.artifacts.length);
  text("manifest-status", value.workspace_manifest?.complete ? "差异采集完整；工作副本：" + value.workspace_manifest.workspace : "差异尚未采集完整：" + (value.workspace_manifest?.errors || []).join(", "));
  $("approval-section").hidden = !value.approval;
  text("approval", value.approval ? pretty(value.approval) : "");
  text("approve", value.approval?.type === "shell" ? "批准执行此命令" : "批准模拟操作");
  const question = value.question;
  $("question-section").hidden = !question;
  const questionKey = value.run_id + ":" + (question?.question_id || "");
  if ($("question-section").dataset.questionKey !== questionKey) {
    $("question-section").dataset.questionKey = questionKey;
    $("user-answer").value = "";
  }
  text("user-question", question?.question || "");
  $("user-answer").maxLength = question?.max_answer_chars || 4000;
  text("question-state", question?.status === "answered" ? "回答已接收，正在继续原任务。" :
    question?.status === "expired" ? "问题已过期。" : question?.status === "cancelled" ? "问题已取消。" :
    "等待上限 " + duration(question?.wait_timeout_seconds) + "，计入任务总时限。回答仅补充任务信息。");
  if (prefilledRun !== value.run_id && !formDirty && metadata.mode !== "approval_demo") {
    setWorkspace(metadata.workspace || $("workspace").value);
    $("check-list").replaceChildren(); checkRows = [];
    if (serviceChecks.length + (metadata.task_checks?.length || 0) > 20) {
      error("当前固定检查过多，未载入历史任务条件，请重新配置。");
    } else {
      for (const spec of metadata.task_checks || []) addCheck(spec);
    }
    countChecks();
    $("input-files").value = (metadata.input_files || []).join("\n");
    countInputs();
    $("task").value = metadata.task || "";
    text("task-count", $("task").value.length + " 字"); prefilledRun = value.run_id;
  }
  controls();
}
function eventHint(event) {
  const data = event.data;
  let hint = data.name || data.reason || data.code || data.decision || "";
  if (event.type === "model_responded") hint = data.message?.content?.trim().split(/\r?\n/)[0] || "工具调用响应";
  if (event.type === "tool_requested") {
    try { const args = JSON.parse(data.arguments); hint += " · " + (args.path || args.query || args.url || args.document_id || ""); } catch {}
  }
  if (event.type === "tool_responded" && data.result) hint += " · " + (data.result.ok ? "成功" : "失败") + (data.result.error ? " · " + data.result.error : "");
  if (event.type === "network_operation") hint = data.name + " · " + data.elapsed_seconds + " 秒 · " + (data.error || "成功");
  if (event.type === "plan_updated") hint = data.reason || "";
  if (event.type === "tool_dispatch_blocked" && data.reason === "tool_call_limit") {
    hint = (data.purpose === "verification" ? "验收" : "任务") + "需要 " + data.requested + " 次调用，剩余 " + data.remaining + " 次";
  }
  if (event.type === "model_retry_scheduled") hint = data.delay_seconds + " 秒后重试";
  if (event.type === "model_error") hint = reasons[data.code] || data.code;
  if (event.type === "context_history_limited") hint = "保留近期交互，省略 " + data.omitted_turns + " 轮旧历史";
  if (event.type === "summary_updated") hint = "版本 " + data.version + " · 覆盖 " + data.from_group_seq + "–" + data.covered_group_seq
    + " 组 · 估算 " + data.input_tokens_before_estimate + " → " + data.input_tokens_after_estimate + " tokens";
  if (event.type === "context_measured") hint = "估算 " + data.input_tokens_estimate + " / 阈值 " + data.threshold_tokens + " tokens";
  if (data.display_truncated) hint = "长详情已截断";
  return clipped(hint);
}
function eventDetails(event) {
  const details = node("details"); details.dataset.sequence = String(event.sequence);
  const summary = node("summary");
  const hint = eventHint(event).replace(/^\s{0,3}#{1,6}\s+/gm, "");
  summary.append(node("span", "event-sequence", String(event.sequence)),
    node("span", "event-title", (eventNames[event.type] || event.type) + (hint ? " · " + hint : "")));
  details.append(summary);
  const data = event.data;
  let content = data.content || data.message?.content || data.result?.data?.content || data.answer;
  if (event.type === "tool_requested" && data.name === "write_file") {
    try { content = JSON.parse(data.arguments).content; } catch {}
  }
  if (typeof content === "string" && content.trim()) {
    const preview = node("div");
    renderMarkdown(preview, content.slice(0, 24000), "answer-content context-markdown event-content");
    details.append(preview);
    if (content.length > 24000) details.append(node("p", "muted", "正文预览已截断，完整内容见本地事件日志。"));
  }
  const raw = pretty(event.data);
  const rawContent = node("pre", "", raw.length > 24000 ? raw.slice(0, 24000) + "\n[页面详情已截断，完整内容见本地事件日志]" : raw);
  if (typeof content === "string" && content.trim()) {
    const original = node("details", "raw-details");
    original.append(node("summary", "", "原始事件数据"), rawContent);
    details.append(original);
  } else details.append(rawContent);
  return details;
}
function appendBounded(container, child) {
  container.append(child);
  while (container.children.length > MAX_VISIBLE_EVENTS) container.removeChild(container.firstElementChild);
}
function appendEvent(event) {
  if (seen.has(event.sequence)) return;
  seen.add(event.sequence);
  appendBounded($("events"), eventDetails(event));
  if (["tool_requested", "tool_responded", "tool_dispatch_blocked"].includes(event.type)) {
    appendBounded($("tool-events"), eventDetails(event)); $("tools-empty").hidden = true;
  }
  if (["model_requested", "summary_requested"].includes(event.type)) observedCalls++;
  if (event.type === "tool_requested") observedTools++;
  if (event.type === "tool_batch_rejected") observedTools += event.data.call_ids?.length || 0;
  if (event.type === "model_requested") observedTurn = Math.max(observedTurn, event.data.turn || 0);
  if (!displayedLogs) $("logs").replaceChildren();
  let level = event.type === "plan_updated" ? "STEP" : event.type.startsWith("tool_") ? "TOOL" : "INFO";
  if (event.type === "model_error" || event.data.result?.ok === false) level = "ERROR";
  else if (["context_history_limited", "model_retry_scheduled", "tool_dispatch_blocked", "approval_expired"].includes(event.type)) level = "WARN";
  else if (event.type === "run_finished") level = ["failed", "verification_failed", "budget_exceeded"].includes(event.data.status) ? "WARN" : "END";
  const row = node("div", "log-row"); row.dataset.sequence = String(event.sequence);
  const tag = node("span", "log-level", level); tag.dataset.level = level;
  let logHint = eventHint(event);
  if (event.type === "model_responded") logHint = event.data.message?.content ? "收到文本回复 · " + event.data.message.content.length + " 字" : "模型选择工具";
  if (event.type === "model_requested") logHint = "第 " + (event.data.turn || "—") + " 轮交互";
  if (event.type === "plan_updated") logHint = "已保存步骤与完成条件";
  if (event.type === "run_finished") logHint = statuses[event.data.status] || event.data.reason || "";
  row.append(node("span", "log-time", dateText(event.timestamp, true)), tag,
    node("span", "log-message", (eventNames[event.type] || event.type) + (logHint ? " · " + clipped(logHint, 110) : "")));
  appendBounded($("logs"), row);
  displayedLogs = Math.min(displayedLogs + 1, MAX_VISIBLE_EVENTS);
  text("event-count", seen.size + " 条事件");
  text("log-count", displayedLogs + " 条日志" + (seen.size > displayedLogs ? " · 全部 " + seen.size + " 条" : ""));
  if ($("follow-logs").checked) $("logs").scrollTop = $("logs").scrollHeight;
}
function clearLogs() {
  $("logs").replaceChildren(node("p", "console-empty", "显示已清空，等待新事件。完整轨迹仍保留。"));
  displayedLogs = 0; text("log-count", "显示已清空 · 全部 " + seen.size + " 条");
}
function validRunId(value) {
  return /^(?:[0-9]{8}[0-9]{3,}|[0-9a-f]{32})$/.test(value);
}
function displayRunId(value) {
  return value.length <= 16 ? value : value.slice(0, 8) + "…" + value.slice(-6);
}
function renderHistory() {
  const query = ($("history-search").value || "").trim().toLowerCase();
  const historyKey = pretty([runs, selected, query]);
  if (historyKey === lastHistoryKey) return;
  lastHistoryKey = historyKey;
  const list = $("history"); list.replaceChildren();
  const empty = node("option", "", "选择历史运行"); empty.value = ""; list.append(empty);
  for (const run of runs) {
    const option = node("option", "", displayRunId(run.run_id) + " · " + (statuses[run.status] || run.status) + " · " + run.task.slice(0, 32));
    option.value = run.run_id; list.append(option);
  }
  list.value = selected;
  const recent = $("recent-runs"); recent.replaceChildren();
  const matches = runs.filter(run => [run.run_id, run.task, run.model, statuses[run.status]].join(" ").toLowerCase().includes(query));
  const baseline = $("baseline"), previous = baseline.value;
  const prompt = node("option", "", "选择基准运行"); prompt.value = ""; baseline.replaceChildren(prompt);
  for (const run of runs) {
    if (run.run_id === selected || activeStatuses.has(run.status) || run.status === "interrupted" || run.mode === "approval_demo") continue;
    const option = node("option", "", run.run_id + " · " + clipped(run.task, 38));
    option.value = run.run_id; baseline.append(option);
  }
  baseline.value = previous || "";
  if (!baseline.value) $("comparison").replaceChildren();
  baseline.disabled = baseline.children.length === 1;
  if (baseline.disabled) prompt.textContent = "暂无其他已结束的模型运行";
  for (const run of matches) {
    const button = node("button", "recent-run"); button.type = "button"; button.setAttribute("aria-current", String(run.run_id === selected));
    const detail = node("span", "recent-run-text");
    detail.append(node("strong", "", run.task || "未命名任务"), node("small", "", (statuses[run.status] || run.status) + " · " + displayRunId(run.run_id)));
    const state = node("span", "recent-state"); state.dataset.state = run.status;
    button.append(node("span", "recent-run-icon", "▤"), detail, state);
    button.addEventListener("click", () => select(run.run_id)); recent.append(button);
  }
  if (!matches.length) recent.append(node("p", "empty-note", query ? "没有匹配的任务" : "任务开始后会保存在这里"));
  text("history-count", matches.length + " 项");
}
async function loadHistory() {
  const value = await api("/api/runs"); runs = value.runs; renderHistory(); controls();
}
async function poll() {
  if (loading) return;
  loading = true;
  const generation = epoch, run = selected;
  try {
    if (Date.now() >= nextHistory) { await loadHistory(); nextHistory = Date.now() + 3000; }
    if (!run || finishedReading || generation !== epoch) return;
    const value = await api("/api/runs/" + run);
    if (generation !== epoch) return;
    render(value);
    let more = true;
    while (more && generation === epoch) {
      const page = await api("/api/runs/" + run + "/events?after=" + cursor);
      if (generation !== epoch) return;
      for (const event of page.events) appendEvent(event);
      cursor = page.cursor; more = page.has_more;
    }
    if (generation !== epoch) return;
    if (!activeStatuses.has(value.status)) {
      finishedReading = true;
      nextHistory = 0;
    } else {
      text("stat-calls", observedCalls); text("stat-tools", observedTools);
      text("turn-progress", observedTurn + " / " + (value.metadata.config?.max_turns ?? "—"));
    }
  } catch (e) { if (generation === epoch) error("读取失败：" + e.message + "。请检查服务状态或刷新页面；不会自动重新提交任务。"); }
  finally { loading = false; }
}
function select(run) {
  finishedReading = false; observedCalls = 0; observedTools = 0;
  $("baseline").value = ""; $("comparison").replaceChildren();
  $("examples").hidden = !!run; $("answer-toolbar").hidden = true; $("verification-note").hidden = true;
  text("result-heading", "运行工作区"); text("answer-label", "运行结果");
  lastNetworkKey = ""; $("web-sources").replaceChildren(); renderReview(null);
  epoch++; selected = run; cursor = 0; snapshot = null; seen.clear();
  observedTurn = 0; displayedLogs = 0; lastAnswerKey = ""; lastPlanKey = ""; lastReportKey = "";
  lastRulesContent = null;
  $("events").replaceChildren(); $("tool-events").replaceChildren(); $("tools-empty").hidden = false;
  $("logs").replaceChildren(node("p", "console-empty", "等待任务事件…"));
  text("event-count", "0 条事件"); text("log-count", "0 条日志");
  for (const id of ["started-at", "finished-at", "elapsed", "turn-progress", "overview-workspace", "overview-model", "run-meta"]) { text(id, "—"); $(id).title = ""; }
  text("status", run ? "读取运行记录…" : "准备就绪"); text("overview-badge", "待运行");
  $("overview-badge").dataset.status = "idle"; $("status-symbol").dataset.state = "idle"; text("status-symbol", "○");
  text("result-subtitle", "选择示例或填写任务目标"); text("result-duration", "等待开始新的任务");
  $("result-subtitle").title = ""; text("verification", "回答与模型自检会如实记录；未配置通用结果验证器。");
  text("plan-progress", "等待规划"); $("plan-progress-bar").value = 0;
  $("plan").replaceChildren(node("li", "empty-note", "尚无计划，简单问答可直接回答"));
  $("artifacts").replaceChildren(node("li", "empty-note", "暂无产物")); text("file-count", "0");
  text("rules-version", "尚未加载"); renderMarkdown($("rules"), "暂无记录", "answer-content context-markdown"); text("rules-raw", "暂无记录"); text("memory", "{}"); text("metadata", "暂无记录"); text("run-limits", "");
  text("summary-version", "尚无累计摘要"); text("context-usage", "尚无输入计量记录"); text("context-summary", "尚未达到摘要触发条件");
  text("long-term-used", "尚无长期记忆注入记录");
  $("approval-section").hidden = true;
  $("question-section").hidden = true; $("user-answer").value = "";
  $("completion-report").replaceChildren(); $("attention").hidden = true;
  emptyAnswer(run ? "正在读取运行记录" : "让想法成为结果", run ? "正在恢复本次回答与执行轨迹。" : "从下方示例开始，或在任务配置中定义交付物。");
  localStorage.setItem("harness.run", run);
  window.history.replaceState(null, "", run ? "#" + run : location.pathname);
  $("history").value = run;
  renderHistory(); setTab("answer");
  error(); controls(); void poll();
}
async function submit(mode) {
  if (posting) return;
  posting = true; controls(); error();
  try {
    const body = {task: mode === "approval_demo" ? "模拟审批演练" : $("task").value,
      workspace: $("workspace").value, input_files: $("input-files").value.split(/\r?\n/).map(s => s.trim()).filter(Boolean), mode};
    if (mode === "model") {
      if (!currentSession) throw new Error("请先新建会话或在历史会话继续");
      body.checks = taskChecks();
      body.session_id = currentSession.session_id;
      const key = pretty(body);
      if (pendingRunRequest?.key !== key) pendingRunRequest = {key, id: crypto.randomUUID().replaceAll("-", "")};
      body.request_id = pendingRunRequest.id;
    }
    const value = await api("/api/runs", body);
    pendingRunRequest = null;
    nextHistory = 0; select(value.run_id);
  } catch (e) {
    if (e.message === "invalid_task_checks") {
      $("check-options").open = true;
      error("请检查文件相对路径、JSON 指针和标量。字符串值需要英文双引号。");
    } else if (e.message === "verification_script_missing") {
      error("请在输入材料中逐行填写固定验收脚本的相对路径，文件名需与服务配置一致。");
    } else error("提交失败：" + e.message + "。可查看运行记录确认是否已启动。");
  }
  finally { posting = false; controls(); }
}
async function chooseSession(continuing) {
  if (posting) return;
  posting = true; controls(); error();
  try {
    if (continuing && formDirty && ($("task").value || checkRows.length || $("input-files").value)
        && !window.confirm("继续会话将新建任务，清空当前目标、材料和任务验收条件。继续吗？")) return;
    const session = continuing ? await api("/api/sessions/" + snapshot.metadata.session_id) :
      await api("/api/sessions", {workspace: $("workspace").value});
    currentSession = session;
    setWorkspace(session.project);
    text("session-state", "会话 " + session.session_id + " · 过期时间 " + dateText(session.expires_at));
    if (continuing) {
      $("task").value = ""; text("task-count", "0 字");
      $("input-files").value = ""; countInputs();
      $("check-list").replaceChildren(); checkRows = []; countChecks();
      $("task").focus();
    }
    formDirty = true; pendingRunRequest = null;
  } catch (e) {
    currentSession = null;
    text("session-state", "会话不可用：" + e.message + "。请核对服务或明确新建会话。");
    error("会话操作失败：" + e.message);
  } finally { posting = false; controls(); }
}
$("new-session").addEventListener("click", () => void chooseSession(false));
$("continue-session").addEventListener("click", () => void chooseSession(true));
async function action(kind) {
  if (!selected || posting) return;
  posting = true; controls(); error();
  try {
    if (kind === "cancel") await api("/api/runs/" + selected + "/cancel", {});
    else await api("/api/runs/" + selected + "/approvals/" + snapshot.approval.id, {decision: kind});
    nextHistory = 0;
  } catch (e) { error("操作未接受：" + e.message + "。请查看最新状态。"); }
  finally { posting = false; controls(); await poll(); }
}
async function answerQuestion() {
  if (posting || snapshot?.status !== "awaiting_user" || snapshot?.question?.status !== "pending") return;
  const run = selected, question = snapshot.question.question_id, answer = $("user-answer").value;
  if (!answer.trim()) return;
  posting = true; controls(); error();
  try {
    await api("/api/runs/" + run + "/questions/" + question, {answer});
    if (selected === run && snapshot?.question?.question_id === question) {
      snapshot.question.status = "answered";
      text("question-state", "回答已接收，正在继续原任务。");
    }
    nextHistory = 0;
  } catch (e) { error("回答未确认接收：" + e.message + "。请核对最新状态后操作。"); }
  finally { posting = false; controls(); await poll(); }
}
$("question-form").addEventListener("submit", (event) => { event.preventDefault(); void answerQuestion(); });
$("user-answer").addEventListener("input", controls);
$("task-form").addEventListener("submit", (event) => { event.preventDefault(); void submit("model"); });
$("demo").addEventListener("click", () => void submit("approval_demo"));
$("cancel").addEventListener("click", () => void action("cancel"));
$("approve").addEventListener("click", () => void action("approve"));
$("reject").addEventListener("click", () => void action("reject"));
$("history").addEventListener("change", () => select($("history").value));
$("task").addEventListener("input", () => { formDirty = true; text("task-count", $("task").value.length + " 字"); });
$("workspace").addEventListener("input", () => { formDirty = true; currentSession = null;
  invalidateMemoryScope();
  text("session-state", "项目目录已改变，请新建会话。"); controls(); });
$("clear-logs").addEventListener("click", clearLogs);
$("open-trace").addEventListener("click", () => setTab("trace", true));
$("logs").addEventListener("keydown", (event) => {
  if (event.key === "Home" || event.key === "End") {
    event.preventDefault();
    $("follow-logs").checked = event.key === "End";
    $("logs").scrollTop = event.key === "End" ? $("logs").scrollHeight : 0;
  }
});
$("logs").addEventListener("scroll", () => {
  if ($("logs").scrollHeight - $("logs").clientHeight - $("logs").scrollTop > 30) $("follow-logs").checked = false;
});
for (const name of tabs) {
  $("tab-" + name).addEventListener("click", () => setTab(name));
  $("tab-" + name).addEventListener("keydown", (event) => {
    let target = null;
    if (event.key === "ArrowRight") target = tabs[(tabs.indexOf(name) + 1) % tabs.length];
    if (event.key === "ArrowLeft") target = tabs[(tabs.indexOf(name) + tabs.length - 1) % tabs.length];
    if (event.key === "Home") target = tabs[0];
    if (event.key === "End") target = tabs[tabs.length - 1];
    if (target) { event.preventDefault(); setTab(target, true); }
  });
}
$("copy-answer").addEventListener("click", async () => {
  if (!snapshot?.result?.answer) return;
  try { await navigator.clipboard.writeText(snapshot.result.answer); text("copy-answer", "已复制"); }
  catch { text("copy-answer", "复制失败"); }
  setTimeout(() => text("copy-answer", "复制回答"), 1600);
});
async function boot() {
  try {
    const session = await api("/api/session"); token = session.token;
    serviceChecks = session.check_ids;
    countChecks();
    if (serviceChecks.length) {
      const scripts = session.verification_scripts;
      text("check-policy", "固定检查 · " + serviceChecks.join("、") + "。可在下方追加条件。"
        + (scripts.length ? "请在输入材料中列出验收脚本 " + scripts.join("、") + "。脚本仅供执行器使用。" : ""));
    }
    text("service-model", session.model);
    setWorkspace(session.default_workspace);
    text("network-notice", session.network_available ? "联网已启用：搜索词和待读网址会发送给 Tavily，模型可在预算内自动调用。" :
      session.network_enabled ? "联网不可用：尚未配置 Tavily 密钥。" : "联网默认关闭；启用后搜索词和待读网址会发送给 Tavily。");
    const run = location.hash.slice(1) || localStorage.getItem("harness.run") || "";
    await loadHistory(); nextHistory = Date.now() + 3000;
    select(validRunId(run) ? run : (runs.find((r) => activeStatuses.has(r.status))?.run_id || ""));
    if (session.process_control_blocked) error("遗留容器清理未确认，新任务已阻止；请核查运行记录中的 sandbox.json。");
    setInterval(() => void poll(), 700);
  } catch (e) { error("连接服务失败：" + e.message + "。请确认服务已启动并刷新页面。"); }
}
void boot();
