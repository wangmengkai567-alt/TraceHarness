"use strict";
const $ = (id) => document.getElementById(id);
const MAX_VISIBLE_EVENTS = 300;
let token = "", selected = "", cursor = 0, epoch = 0, loading = false, posting = false;
let snapshot = null, runs = [], nextHistory = 0, activeTab = "answer";
let lastNetworkKey = "";
let lastRulesContent = null;
let currentSession = null, resumeId = null, pendingRunRequest = null;
let defaultWorkspace = "", questionExpanded = false;
const attachments = new Map();
let inputLimits, conversation, meter, workspacePicker, sidebar;
let editingMemory = null, memoryBusy = false, memoryGeneration = 0;
let lastReportKey = "";
let displayedLogs = 0, observedTurn = 0, lastAnswerKey = "", lastPlanKey = "", lastHistoryKey = "", prefilledRun = "", formDirty = false;
const seen = new Set();
const statuses = {
  running: "运行中", verifying: "正在检查", awaiting_approval: "等待审批", cancelling: "正在取消",
  cancelled: "已取消", completed: "指定检查通过", verification_failed: "检查失败", unverified: "已结束 · 未验证",
  failed: "执行失败", budget_exceeded: "预算耗尽", interrupted: "运行已中断", awaiting_user: "等待你的回答",
};
const activeStatuses = new Set(["running", "verifying", "awaiting_approval", "awaiting_user", "cancelling"]);
const reasons = {
  configured_checks_failed: "配置检查未全部通过，详见检查证据。", repeated_tool_failure: "连续相同工具失败达到上限，已停止派发。",
  tool_call_limit: "剩余工具预算不足，已阻止整批调用。",
  process_termination_unconfirmed: "Docker 客户端或容器清理未确认；已停止后续操作，请核查 sandbox.json 中的资源。",
  turn_limit: "已达到模型交互轮数上限，未收到有效的最终答复。请查看执行轨迹；需要继续时可调整 max_turns 后发起新任务。",
  model_call_limit: "已达到模型请求次数上限（包含重试），未收到最终答复。", total_timeout: "已达到本次运行的总时长上限。",
  input_char_limit: "模型输入超过上下文字符预算。", model_request_timeout: "模型请求超时，有限重试后仍未成功。",
  session_pending_mismatch: "工具反馈与待处理的调用不一致，已保留原记录并停止运行。",
  workspace_collection_incomplete: "产物扫描未完成，无法确认最终结果。请查看工作区清单。",
  verified_file_changed: "受检文件在验收后发生变化或被删除，最终产物未通过核对。",
  model_completion_token_limit: "模型生成达到单次 token 上限，响应被截断。",
  completion_token_limit: "模型生成达到单次 token 上限，未取得完整答复。可调整 max_completion_tokens 后重新运行。",
  model_incomplete_response: "模型返回的内容不完整，已停止处理该回复。",
  model_content_filtered: "模型服务过滤了响应，未取得可用答复。", redis_unavailable: "Redis 不可达，任务已停止。",
  session_missing_or_expired: "会话不存在或已过期，请明确新建会话。",
  session_version_unsupported: "此会话使用旧版协议，请新建会话；历史运行记录仍可查看。",
  session_data_corrupt: "会话数据损坏，已停止，未重建或替换。", session_group_limit: "会话达到交互组上限，请新建会话。",
  session_byte_limit: "会话达到容量上限，已停止追加。",
  summary_model_call_reserve: "模型调用预算不足以生成摘要并保留最终回答，任务已停止。",
  summary_invalid_response: "摘要结构、长度或来源校验失败，覆盖范围未推进。", summary_not_reduced: "摘要未减少输入占用，任务已停止。",
  summary_request_timeout: "摘要请求超时，任务已停止。", summary_input_char_limit: "摘要请求超过字符预算，任务已停止。",
  summary_input_still_exceeded: "摘要后输入仍超过字符预算，任务已停止。",
  summary_input_token_limit: "摘要请求或摘要后输入超过可用 token 窗口，任务已停止。",
  input_token_limit: "模型输入与输出预留超过可用 token 窗口。",
  tokenizer_unavailable: "配置的 tokenizer 不可用，任务已停止。",
  model_profile_changed: "使用中的模型已更改，请打开「模型配置」核对后重新发送。",
  model_endpoint_denied: "该接口已停用，请在「模型配置」中更换接口。",
  model_key_required: "请在「模型配置」中为当前服务设置密钥。", credential_store_unavailable: "密钥解密失败，请重新配置模型。",
  session_compacting: "会话正在压缩，请等待完成后再发送。", model_stream_error: "模型服务中断了输出，未执行未完成的工具调用。",
  invalid_attachment_form: "附件接收不完整，请重新选择文件。", invalid_attachment_name: "附件名称不可用，请重命名后再选择。",
  duplicate_input_file: "附件与其他文件或文件夹重名，请移除重复项或重命名。",
  input_file_excluded: "所选文件包含受保护的配置或内部数据，请移除后重试。",
  input_byte_limit: "输入文件与工作规范合计超出大小限制，请减少附件。", input_file_limit: "输入文件与工作规范合计超出数量限制，请减少附件。",
  input_files_must_be_explicit_list: "文件数量超出限制，请减少附件。",
  invalid_input_files: "请检查附件名称及工作文件夹中的文件路径。", memory_unavailable: "SQLite 长期记忆不可用，任务已停止。",
  memory_changed_during_run: "本次依赖的长期条目已变化或失效，任务已停止，请核对后发起新任务。",
  user_wait_timeout: "等待用户回答超过时限，任务已结束。",
};
const eventNames = {
  file_edited: "文件写入差异", verified_file_changed: "受检文件已变化", workspace_prepared: "材料已复制",
  workspace_collected: "产物差异已采集", workspace_selected: "已选择工作副本", verification_started: "开始检查",
  verification_finished: "检查结束", check_started: "执行检查项", check_finished: "检查项结果",
  model_repair_requested: "请求修正模型格式", run_started: "运行开始", rules_loaded: "规范已加载",
  plan_updated: "计划变更", memory_updated: "记忆更新", model_requested: "请求模型",
  model_responded: "模型回复", tool_requested: "调用工具", tool_responded: "工具反馈", model_error: "模型错误",
  model_retry_scheduled: "请求重试", final_response_requested: "请求最终答复",
  tool_dispatch_blocked: "已阻止工具调用", cancel_requested: "请求取消", approval_requested: "等待审批",
  approval_decided: "审批决定", approval_cancelled: "审批已取消", approval_expired: "审批已过期",
  simulated_action_completed: "模拟操作完成", run_finished: "运行结束", network_request: "发送网络请求",
  network_response: "收到网络响应", network_error: "网络错误", network_retry_scheduled: "网络请求重试",
  network_operation: "联网工具结束", model_concise_answer_requested: "请求精简收尾",
  user_question_requested: "等待用户回答", user_answer_received: "已接收回答",
  user_answer_used: "回答已进入模型请求", user_question_expired: "问题已过期",
  user_question_cancelled: "问题已取消", tool_batch_rejected: "整批工具已拒绝", session_loaded: "会话已加载",
  session_group_saved: "会话交互已保存", session_run_finished: "会话运行状态已保存", session_error: "会话存储错误",
  context_measured: "上下文计量", summary_requested: "请求累计摘要", summary_responded: "收到摘要回复",
  summary_updated: "累计摘要已保存", summary_failed: "摘要失败并停止", summary_model_error: "摘要模型错误",
  summary_retry_scheduled: "摘要请求重试", long_term_memory_selected: "已检索长期记忆",
  long_term_memory_invalidated: "旧记忆依赖已失效", long_term_memory_error: "长期记忆错误",
};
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
  if (!value || !Number.isFinite(new Date(value).getTime())) return "未记录";
  return new Intl.DateTimeFormat("zh-CN", timeOnly ? {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false} :
    {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false}).format(new Date(value));
}
function duration(seconds) {
  if (!Number.isFinite(seconds)) return "未记录";
  const value = Math.max(0, Math.round(seconds));
  return value < 60 ? value + " 秒" : Math.floor(value / 60) + " 分 " + value % 60 + " 秒";
}
function clipped(value, length = 160) { const s = String(value ?? ""); return s.length > length ? s.slice(0, length) + "…" : s; }
async function api(path, body, files) {
  const options = {headers: {"X-Harness-Token": token}, cache: "no-store"};
  if (body !== undefined) {
    options.method = "POST";
    if (files?.size) {
      options.body = new FormData();
      options.body.append("request", JSON.stringify(body));
      for (const file of files.values()) options.body.append("files", file);
    } else {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
  }
  const response = await fetch(path, options);
  const value = await response.json();
  if (token && (value.error === "login_required" || value.error === "invalid_token")) {
    location.replace("/");
    throw new Error(value.error);
  }
  if (!response.ok) throw new Error(value.error || "HTTP " + response.status);
  return value;
}
let currentPage = "studio";
const pages = {studio: "问答", memory: "长期记忆"};

function pagePath(page, run) {
  const query = page === "studio" ? "" : "?view=" + page;
  return location.pathname + query + (run ? "#" + run : "");
}
function pageFromLocation() {
  const view = new URLSearchParams(location.search).get("view");
  return Object.hasOwn(pages, view) ? view : "studio";
}
function showPage(page) {
  sidebar?.closeDrawer();
  if ($("history-dialog").open) $("history-dialog").close();
  currentPage = page;
  document.title = pages[page] + " · Harness Studio";
  $("studio").hidden = page !== "studio";
  $("reset-task").hidden = page === "memory";
  $("memory-page").hidden = page !== "memory";
  for (const name of Object.keys(pages)) {
    $("nav-" + name).setAttribute("aria-current", name === page ? "page" : "false");
  }
  if (page === "memory") refreshMemoryPage();
  controls();
  if (page === "studio" && snapshot && activeTab === "answer") $("result-header").scrollIntoView();
  else window.scrollTo(0, 0);
}
function navigate(page, run = selected) {
  if (posting || (page === currentPage && run === selected)) return;
  if (run && run !== selected) {
    if (!canReplaceDraft()) return;
    clearDraft();
  }
  window.history.pushState(null, "", pagePath(page, run));
  if (run !== selected) select(run);
  showPage(page);
}
function bindNavigation() {
  for (const name of Object.keys(pages)) {
    const link = $("nav-" + name);
    link.addEventListener("click", event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (name === currentPage) sidebar.closeDrawer();
      else navigate(name);
    });
  }
  window.addEventListener("popstate", () => {
    const run = location.hash.slice(1);
    const page = pageFromLocation();
    if (run !== selected) sidebar.restore(validRunId(run) ? run : "", page);
    showPage(page);
  });
  $("return-run").addEventListener("click", () => navigate("studio", $("return-run").dataset.run));
}

function controls() {
  const running = activeStatuses.has(snapshot?.status) ? snapshot : runs.find(run => activeStatuses.has(run.status));
  const active = Boolean(running);
  $("away-notice").hidden = !running || (currentPage === "studio" && selected === running.run_id);
  if (running) {
    text("away-status", "任务 " + displayRunId(running.run_id) + " · " + statuses[running.status]);
    $("return-run").dataset.run = running.run_id;
  }
  const waiting = selected && !snapshot;
  $("start").disabled = Boolean(posting || active || waiting || (!currentSession && !$("task").value?.trim()));
  $("task").disabled = posting;
  $("model-settings").disabled = posting;
  $("context-meter").disabled = posting;
  $("switch-model").disabled = posting;
  $("attachments").disabled = posting;
  $("local-files").disabled = posting;
  $("task-form").setAttribute("aria-busy", String(posting));
  $("task").placeholder = resumeId ? "继续追问…" : selected ? "输入一个独立的新问题…" : "问一个问题，或描述想完成的事…";
  $("edit-question").disabled = posting || active;
  $("edit-question").hidden = !snapshot?.metadata?.task || snapshot.metadata.mode === "approval_demo";
  $("open-material").disabled = posting || !inputLimits;
  $("open-check").disabled = posting;
  $("open-settings").disabled = posting || !workspacePicker;
  $("new-session").disabled = posting || active;
  $("continue-session").hidden = !snapshot?.metadata?.session_id;
  $("continue-session").disabled = posting || active || !snapshot?.metadata?.session_id;
  $("demo").disabled = posting || active;
  $("reset-task").disabled = posting;
  $("workspace-options").inert = posting;
  $("sidebar").inert = posting;
  $("recent-runs").inert = posting;
  $("cancel").hidden = !snapshot || !activeStatuses.has(snapshot.status);
  $("cancel").disabled = posting || !snapshot || !activeStatuses.has(snapshot.status) || snapshot.finalizing || snapshot.status === "cancelling";
  const pending = snapshot && snapshot.approval && snapshot.approval.status === "pending" && snapshot.status === "awaiting_approval";
  $("approve").disabled = posting || !pending;
  $("reject").disabled = posting || !pending;
  const questionPending = snapshot?.status === "awaiting_user" && snapshot?.question?.status === "pending";
  $("user-answer").disabled = posting || !questionPending;
  $("submit-answer").disabled = posting || !questionPending || !$("user-answer").value?.trim();
  $("copy-answer").hidden = !snapshot?.result?.answer;
  const global = $("memory-scope").value === "global";
  const readable = $("workspace").value?.trim() && (!global || $("memory-global-consent").checked);
  const writing = !$("memory-form").hidden;
  $("memory-new").hidden = writing;
  $("memory-scope").disabled = memoryBusy || writing;
  $("memory-global-consent").disabled = memoryBusy || writing;
  $("memory-refresh").disabled = memoryBusy || !readable;
  $("memory-save").disabled = posting || memoryBusy || active || !readable;
  $("memory-new").disabled = $("memory-save").disabled;
  $("memory-list").disabled = writing || $("memory-save").disabled;
  $("memory-reset").disabled = memoryBusy;
}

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
  $("memory-form").hidden = true;
  $("memory-kind").value = "preference";
  for (const id of ["memory-topic", "memory-content", "memory-source", "memory-expiry"]) $(id).value = "";
  text("memory-editing", "新增记忆");
  text("memory-save", "保存记忆");
  controls();
}
function openMemoryEditor() {
  $("memory-form").hidden = false;
  controls();
  $("memory-topic").focus();
}
function workspaceKey(value) {
  return /^[a-z]:[\\/]/i.test(value) ? value.replaceAll("/", "\\").toLowerCase() : value;
}
function refreshMemoryPage() {
  const scope = memoryScope();
  const global = scope.scope === "global";
  $("consent-row").hidden = !global;
  $("memory-kind").disabled = global;
  const isDefault = workspaceKey(scope.workspace) === workspaceKey(defaultWorkspace);
  text("local-scope", isDefault ? "默认问答" : "当前文件夹");
  text("scope-description", global ? "在所有文件夹中提问时都可匹配这些偏好" :
    isDefault ? "使用默认文件夹的对话可共享相关记忆" : "只有使用这个文件夹的对话可共享相关记忆");
  text("scope-path", global ? "" : scope.workspace || "请先在对话选项中选择文件夹");
  if (global && !scope.global_authorized) {
    text("memory-status", "勾选上方授权后可查看和管理通用偏好。");
    return;
  }
  if (!scope.workspace.trim()) {
    text("memory-status", "需要有效的工作目录。");
    return;
  }
  if (!memoryBusy) void memoryOperation(loadMemories);
}
function invalidateMemoryScope() {
  memoryGeneration++;
  resetMemory();
  $("memory-list").replaceChildren();
  $("memory-operation-status").hidden = true;
  if (currentPage === "memory") refreshMemoryPage();
}
function setWorkspace(value) {
  if (workspaceKey($("workspace").value) === workspaceKey(value)) return;
  $("workspace").value = value;
  workspacePicker?.render(value);
  sidebar?.update();
  $("memory-global-consent").checked = false;
  invalidateMemoryScope();
}
async function loadMemories(context) {
  if (!memoryContextCurrent(context)) return;
  const {scope} = context;
  text("memory-status", "正在读取记忆…");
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
    const info = node("div", "entry-info");
    const kind = entry.kind === "fact" ? "背景信息" : "偏好";
    info.append(node("strong", "", entry.topic), node("span", "entry-kind", kind));
    const meta = node("details", "entry-details");
    meta.append(node("summary", "", "来源与版本"),
      node("p", "", "来源：" + entry.source),
      node("p", "", "版本 " + entry.version + " · " + entry.id));
    const updated = "更新于 " + dateText(entry.updated_at);
    const expiry = entry.valid_until ? " · 失效于 " + dateText(entry.valid_until) : "";
    const edit = node("button", "outline compact", "编辑"); edit.type = "button";
    edit.addEventListener("click", () => {
      if (memoryBusy || !memoryContextCurrent(context)) return;
      editingMemory = {id: entry.id, version: entry.version, context};
      $("memory-topic").value = entry.topic; $("memory-content").value = entry.content;
      $("memory-source").value = entry.source; $("memory-kind").value = entry.kind;
      if (entry.valid_until) {
        const date = new Date(entry.valid_until);
        $("memory-expiry").value = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      } else $("memory-expiry").value = "";
      text("memory-editing", "编辑记忆");
      text("memory-save", "保存修改");
      openMemoryEditor();
    });
    const remove = node("button", "danger compact", "删除"); remove.type = "button";
    remove.addEventListener("click", () => {
      if (!memoryContextCurrent(context)) return;
      if (!window.confirm("确认删除记忆「" + entry.topic + "」？")) return;
      void memoryOperation(() => mutateMemory("delete", context, {id: entry.id, version: entry.version}));
    });
    const actions = node("div", "actions");
    actions.append(edit, remove);
    const heading = node("div", "section-heading");
    heading.append(info, actions);
    item.append(heading, node("p", "entry-content", entry.content), node("p", "muted", updated + expiry), meta);
    list.append(item);
  }
  text("memory-status", value.entries.length ? "已保存 " + value.entries.length + " 条记忆" : "");
  if (!value.entries.length) {
    const empty = node("div", "memory-empty");
    empty.append(node("h2", "", scope.scope === "global" ? "还没有通用偏好" : "这里还没有记忆"),
      node("p", "muted", scope.scope === "global" ? "例如，记下“对比多个选项时，优先用表格”。" : "例如，记下“解释技术概念时，请给一个生活中的例子”。"));
    list.append(empty);
  }
}
async function mutateMemory(action, context, fields) {
  if (!memoryContextCurrent(context)) return;
  const {scope} = context;
  const label = scope.scope === "global" ? "通用偏好" : "文件夹 " + scope.workspace;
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
$("memory-new").addEventListener("click", openMemoryEditor);
$("memory-refresh").addEventListener("click", refreshMemoryPage);
$("memory-reset").addEventListener("click", resetMemory);
$("memory-scope").addEventListener("change", () => {
  $("memory-global-consent").checked = false;
  invalidateMemoryScope();
});
$("memory-global-consent").addEventListener("change", invalidateMemoryScope);
$("memory-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if ($("memory-save").disabled) return;
  void memoryOperation(async (context) => {
    if (editingMemory && !memoryContextCurrent(editingMemory.context)) throw new Error("作用范围已变化，请重新查看条目");
    const fields = {topic: $("memory-topic").value, content: $("memory-content").value,
      kind: $("memory-kind").value, source: $("memory-source").value,
      valid_until: $("memory-expiry").value ? new Date($("memory-expiry").value).toISOString() : null};
    if (editingMemory) Object.assign(fields, {id: editingMemory.id, version: editingMemory.version});
    await mutateMemory(editingMemory ? "update" : "create", context, fields);
  });
});
const tabs = ["answer", "review", "files", "progress", "trace", "tools", "context"];
let serviceChecks = [], checkRows = [], finishedReading = false;
let observedCalls = 0, observedTools = 0;

function workspaceInputs() {
  return $("input-files").value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}
function fileSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1048576) return Math.ceil(bytes / 1024) + " KB";
  return Number((bytes / 1048576).toFixed(1)) + " MB";
}
function fileChip(name, detail, remove) {
  const chip = node("div", "file-chip");
  const type = name.match(/\.([a-z0-9]{1,5})$/i)?.[1].toUpperCase() || "文件";
  if (["XLS", "XLSX", "TSV", "CSV"].includes(type)) chip.dataset.kind = "table";
  const info = node("div", "file-info");
  info.append(node("strong", "", name));
  if (detail) info.append(node("small", "", detail));
  chip.title = name;
  chip.append(node("span", "file-type", type), info);
  if (remove) {
    const button = node("button", "", "×");
    button.type = "button";
    button.setAttribute("aria-label", "移除 " + name);
    button.addEventListener("click", () => {
      remove();
      filesChanged();
      $("task").focus();
    });
    chip.append(button);
  }
  return chip;
}
function countInputs() {
  const paths = workspaceInputs(), list = $("attachments");
  const count = attachments.size + paths.length;
  text("input-count", count);
  $("input-count").hidden = !count;
  list.hidden = !count;
  list.replaceChildren();
  let large = false;
  for (const [key, file] of attachments) {
    list.append(fileChip(file.name, fileSize(file.size), () => attachments.delete(key)));
    if (file.size > inputLimits.read) large = true;
  }
  paths.forEach((path, i) => list.append(fileChip(path, "工作文件夹", () => {
    $("input-files").value = paths.filter((_, index) => index !== i).join("\n");
  })));
  $("attachment-note").hidden = !count;
  text("attachment-note", large ? "有附件超过文本工具的单次读取上限 " + fileSize(inputLimits.read) + "，可能需要其他工具处理。" :
    "发送时复制文件，原件保持不变。模型可通过工具读取文件内容。");
}
function filesChanged() {
  formDirty = true;
  pendingRunRequest = null;
  error();
  countInputs();
}
function addFiles(files) {
  if (posting || !files.length || !inputLimits) return;
  const names = new Set([...attachments.keys(), ...workspaceInputs().map(path => path.toLowerCase())]);
  let bytes = [...attachments.values()].reduce((sum, file) => sum + file.size, 0);
  for (const file of files) {
    const key = file.name.toLowerCase();
    if (key === "agents.md" || key.startsWith(".env")) return error("无法添加 " + file.name + "。工作规范自动读取，环境配置不作为附件。本次选择未添加。");
    if (names.has(key)) return error("已存在同名文件「" + file.name + "」。请先移除原附件或重命名，本次选择未添加。");
    names.add(key);
    bytes += file.size;
  }
  if (names.size > inputLimits.count || bytes > inputLimits.bytes) {
    return error("本次选择未添加。文件总计最多 " + inputLimits.count + " 个、" + fileSize(inputLimits.bytes) + "。");
  }
  for (const file of files) attachments.set(file.name.toLowerCase(), file);
  filesChanged();
  $("attachments").scrollTop = $("attachments").scrollHeight;
  $("task").focus();
}
$("open-material").addEventListener("click", () => $("local-files").click());
$("local-files").addEventListener("change", event => {
  addFiles([...event.target.files]);
  event.target.value = "";
});
$("task-form").addEventListener("dragover", event => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  if (!posting) $("task-form").classList.add("dragging");
});
$("task-form").addEventListener("dragleave", event => {
  if (!$("task-form").contains(event.relatedTarget)) $("task-form").classList.remove("dragging");
});
$("task-form").addEventListener("drop", event => {
  $("task-form").classList.remove("dragging");
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  if ([...event.dataTransfer.items].some(item => item.webkitGetAsEntry?.()?.isDirectory)) {
    return error("请选择文件，不能直接添加文件夹。");
  }
  addFiles([...event.dataTransfer.files]);
});
function countChecks() {
  const count = serviceChecks.length + checkRows.length;
  text("check-count", count);
  $("check-count").hidden = count === 0;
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
  if (hasDraft() && !window.confirm("用示例替换当前目标、文件列表和任务验收条件？")) return;
  formDirty = true;
  $("task").value = order
    ? "先记录计划。用加法工具算出 47 和 58 两批订单的总件数，再用乘法工具将结果乘以单价 3。把件数 quantity、单价 unit_price 和总金额 total 以数字写入 order.json，最后简要报告结果。"
    : "在 handoff.md 中编写项目交接清单，使用二级标题「已完成」和「待跟进」。在对应章节分别原样写入「已完成订单导入」和「待跟进异常订单复核」。最后概括文件内容。";
  attachments.clear();
  $("input-files").value = ""; countInputs();
  controls();
  $("check-list").replaceChildren(); checkRows = [];
  checks.forEach(addCheck);
  $("task").focus();
}
for (const [key, dialog] of [["settings", "chat-settings"], ["help", "run-help"], ["check", "check-options"]]) {
  $("open-" + key).addEventListener("click", () => {
    if (key === "check") $("check-error").hidden = true;
    $(dialog).showModal();
  });
  $("close-" + key).addEventListener("click", () => {
    if (key === "check") {
      for (const {path, expected} of checkRows) {
        if (!path.reportValidity() || !expected.reportValidity()) return;
      }
    }
    $(dialog).close();
  });
}
$("check-options").addEventListener("invalid", () => {
  if (!$("check-options").open) $("check-options").showModal();
}, true);
$("input-files").addEventListener("input", filesChanged);
$("add-check").addEventListener("click", () => {
  formDirty = true;
  addCheck();
  checkRows.at(-1).path.focus();
});
$("example-ask").addEventListener("click", () => {
  if ($("task").value && !window.confirm("用示例问题替换当前文字？")) return;
  $("task").value = "用一个生活中的例子，解释一下什么是机会成本。";
  formDirty = true;
  controls();
  $("task").focus();
});
$("example-json").addEventListener("click", () => setExample("json"));
$("example-text").addEventListener("click", () => setExample("text"));
$("baseline").addEventListener("change", () => void compareSelected());
$("open-progress").addEventListener("click", () => setTab("progress", true));
$("open-review").addEventListener("click", () => setTab("review", true));
$("outcome-summary").addEventListener("click", () => setTab("review", true));
$("show-files").addEventListener("click", () => setTab("files", true));
function hasDraft() {
  return Boolean($("task").value || checkRows.length || $("input-files").value || attachments.size);
}
function clearDraft() {
  attachments.clear();
  $("task").value = "";
  $("input-files").value = "";
  $("check-list").replaceChildren();
  checkRows = [];
  countChecks();
  countInputs();
  formDirty = false;
  pendingRunRequest = null;
}
function canReplaceDraft() {
  return !hasDraft()
    || window.confirm("要替换尚未发送的问题、文件和验收条件吗？");
}
$("reset-task").addEventListener("click", () => {
  if (!canReplaceDraft()) return;
  clearDraft();
  if (selected || currentPage !== "studio") navigate("studio", "");
  else select("");
  $("task").focus();
});
$("edit-question").addEventListener("click", () => {
  const metadata = snapshot?.metadata;
  if (!metadata || !canReplaceDraft()) return;
  if (serviceChecks.length + (metadata.task_checks?.length || 0) > 20) {
    return error("固定检查过多，无法载入本次验收条件。");
  }
  clearDraft();
  currentSession = null;
  resumeId = null;
  formDirty = true;
  setWorkspace(metadata.workspace || $("workspace").value);
  $("task").value = metadata.task;
  const previous = metadata.uploaded_files || [];
  $("input-files").value = (metadata.input_files || []).filter(name => name !== "AGENTS.md" && !previous.includes(name)).join("\n");
  if (previous.length) error("重新提问时，请重新选择本地附件：" + previous.join("、"));
  countInputs();
  for (const spec of metadata.task_checks || []) addCheck(spec);
  text("session-state", "重新提问会开始新对话。");
  setTab("answer", true);
  controls();
  $("task").focus();
});

function setTab(name, focus = false) {
  if (!tabs.includes(name)) return;
  if (name === "answer" && activeTab !== "answer" && sidebar?.backToChat()) return;
  activeTab = name;
  $("studio").dataset.view = name;
  if (name !== "answer" || focus) window.scrollTo?.(0, 0);
  for (const key of tabs) {
    $("tab-" + key).setAttribute("aria-selected", String(key === name));
    $("tab-" + key).tabIndex = key === name ? 0 : -1;
    $("panel-" + key).hidden = key !== name;
  }
  if (focus && name !== "answer") $("tab-" + name).focus();
  if (name === "answer" && snapshot) {
    $("open-review").focus({preventScroll: true});
    $("result-header").scrollIntoView?.();
    sidebar?.show(snapshot);
  }
  if (name === "progress" && $("follow-logs").checked) $("logs").scrollTop = $("logs").scrollHeight;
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
  empty.append(node("h2", "", title), node("p", "", description));
  $("answer").append(empty);
}
function turnCount(used, limit) {
  return limit == null ? String(used) : used + " / " + limit;
}
function renderQuestion(metadata) {
  const question = metadata?.mode === "approval_demo" ? "审批演练" : metadata?.task?.trim() || "问题";
  const preview = question.split("\n", 3).join("\n");
  const short = Array.from(preview).slice(0, 100).join("");
  const overflow = short.length < question.length;
  text("result-heading", overflow && !questionExpanded ? short.trimEnd() + "…" : question);
  $("expand-question").hidden = !overflow;
  $("expand-question").setAttribute("aria-expanded", String(questionExpanded));
  text("expand-question", questionExpanded ? "收起问题" : "展开问题");
}
$("expand-question").addEventListener("click", () => {
  questionExpanded = !questionExpanded;
  renderQuestion(snapshot.metadata);
  if (!questionExpanded) $("result-header").scrollIntoView();
});
function render(value) {
  snapshot = value;
  $("examples").hidden = true; $("answer-toolbar").hidden = false; $("answer-foot").hidden = false;
  $("studio").dataset.mode = "run";
  $("result-header").hidden = false;
  $("tabs").hidden = false;
  $("stats").hidden = value.metadata?.mode === "approval_demo";
  $("open-progress").hidden = !activeStatuses.has(value.status);
  renderQuestion(value.metadata);
  const sent = value.metadata?.uploaded_files || [];
  if ($("sent-files").dataset.run !== value.run_id || $("sent-files").children.length !== sent.length) {
    $("sent-files").dataset.run = value.run_id;
    $("sent-files").hidden = !sent.length;
    $("sent-files").replaceChildren(...sent.map(name => fileChip(name)));
  }
  renderReview(value);
  const metadata = value.metadata || {}, result = value.result, config = metadata.config || {};
  renderSources(value.network, result?.citation_check);
  text("status", value.finalizing ? "正在保存结果" : statuses[value.status] || value.status);
  $("status").dataset.status = value.status;
  text("overview-badge", value.finalizing ? "正在保存结果" : value.status === "unverified" ? "未验证" : statuses[value.status] || value.status);
  $("overview-badge").dataset.status = value.status;
  text("result-subtitle", [config.model, metadata.started_at && dateText(metadata.started_at)].filter(Boolean).join(" · "));
  text("run-meta", displayRunId(value.run_id)); $("run-meta").title = value.run_id;
  text("metadata", pretty({metadata, sandbox: value.sandbox}));
  const seconds = result?.elapsed_seconds ?? (metadata.started_at && activeStatuses.has(value.status) ? (Date.now() - new Date(metadata.started_at).getTime()) / 1000 : undefined);
  const plan = value.state?.plan || [], completed = plan.filter((step) => step.status === "completed").length;
  text("result-duration", duration(seconds));
  text("started-at", dateText(metadata.started_at));
  text("finished-at", activeStatuses.has(value.status) ? "运行中" : dateText(result?.finished_at));
  text("elapsed", duration(seconds));
  text("turn-progress", turnCount(result?.turns ?? observedTurn, config.max_turns));
  text("overview-workspace", metadata.workspace || "未指定");
  text("overview-model", config.model || metadata.mode || "未记录");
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
    else $("answer").replaceChildren();
  }
  $("show-files").hidden = !value.artifacts.length;
  text("artifact-count", value.artifacts.length);
  text("verification", value.checks.verified ? "仅所配置检查项通过；其他需求仍需核对。" : value.checks.note);
  const attention = $("attention");
  const issues = [];
  if (result?.answer && !result.verified && reasons[result.reason]) issues.push(reasons[result.reason]);
  const failed = result?.operations?.filter(row => row.ok === false) || [];
  if (failed.length) {
    const names = [...new Set(failed.map(row => row.name))];
    const labels = names.map(name => toolLabels[name] ? toolLabels[name] + " (" + name + ")" : name);
    issues.push("工具调用失败 " + failed.length + " 次，涉及" + labels.join("、"));
  }
  if (result?.unfinished_steps?.length) issues.push("计划中仍有 " + result.unfinished_steps.length + " 步未标记完成");
  if (result?.unresolved?.length) issues.push("待确认事项 " + result.unresolved.length + " 项");
  const summary = [statuses[value.status] || value.status];
  if (failed.length) summary.push(failed.length + " 次工具调用失败");
  if (result?.unfinished_steps?.length) summary.push(result.unfinished_steps.length + " 步待完成");
  if (result?.unresolved?.length) summary.push(result.unresolved.length + " 项待确认");
  text("outcome-summary", summary.join(" · ") + "  ›");
  $("outcome-summary").dataset.warning = String(issues.length > 0);
  attention.hidden = !issues.length;
  text("attention", issues.join(" · "));
  const report = $("completion-report");
  const reportData = result && (result.checks || result.operations) ? {
      status: statuses[value.status] || value.status, reason: result.reason,
      checks: result.checks || [], operations: result.operations || [], artifacts: result.artifacts || [],
      unfinished_steps: result.unfinished_steps || [], unresolved: result.unresolved || [], scope: result.completion_scope, sandbox: value.sandbox,
  } : null;
  const reportText = pretty(reportData);
  const reportKey = value.run_id + reportText;
  if (reportKey !== lastReportKey) {
    const wasOpen = report.dataset.runId === value.run_id && Boolean(report.firstElementChild?.open);
    report.replaceChildren();
    report.dataset.runId = value.run_id;
    if (reportData) {
      const details = node("details", "context-details");
      details.open = wasOpen;
      details.append(node("summary", "", "检查证据、操作与未完成事项"), node("pre", "", reportText));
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
    if (value.result && conversation) li.append(fileComparison(value.run_id, artifact));
    artifacts.append(li);
  }
  if (!value.artifacts.length) artifacts.append(node("li", "empty-note", "本次运行没有生成文件，问答类任务可直接返回回答。"));
  text("file-count", value.artifacts.length);
  text("manifest-status", value.workspace_manifest?.complete ? "差异采集完整；工作副本：" + value.workspace_manifest.workspace : "差异尚未采集完整：" + (value.workspace_manifest?.errors || []).join(", "));
  conversation?.render(value);
  meter?.update();
  $("approval-section").hidden = !value.approval || value.approval.status !== "pending";
  const approval = value.approval;
  if ($("approval-info").dataset.id !== approval?.id) {
    $("approval-info").open = false;
    $("approval-info").dataset.id = approval?.id || "";
  }
  text("approval-action", approval?.command || approval?.label || "");
  text("approval-note", approval?.type === "shell" ?
    [approval.image, approval.container_workspace, "执行时限 " + duration(approval.timeout_seconds)].join(" · ") : "");
  text("approval", approval ? pretty(approval) : "");
  text("approve", value.approval?.type === "shell" ? "批准执行此命令" : "批准模拟操作");
  const question = value.question;
  $("question-section").hidden = !question || question.status !== "pending";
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
  if (prefilledRun !== value.run_id && value.metadata?.task) {
    prefilledRun = value.run_id;
    if (!formDirty && !currentSession) {
      setWorkspace(metadata.workspace || $("workspace").value);
      resumeId = metadata.session_id || null;
      text("session-state", resumeId ? "发送后将接续这条记录所属的会话。" : "这条记录没有可续接的会话，发送将开始新对话。");
    }
  }
  sidebar?.show(value);
  controls();
}
function eventHint(event) {
  const data = event.data;
  let hint = data.name || data.reason || data.code || data.decision || "";
  if (event.type === "model_responded") hint = data.message?.content?.trim().split(/\r?\n/)[0] || "工具调用响应";
  if (event.type === "tool_requested") {
    try {
      const args = JSON.parse(data.arguments);
      const target = args.path || args.query || args.url || args.document_id;
      if (target) hint += " · " + target;
    } catch {}
  }
  if (event.type === "tool_responded" && data.result) {
    const code = data.result.error;
    hint += " · " + (data.result.ok ? "成功" : toolErrors[code] || code || "失败");
  }
  if (event.type === "network_operation") hint = data.name + " · " + data.elapsed_seconds + " 秒 · " + (data.error || "成功");
  if (event.type === "plan_updated") hint = data.reason || "";
  if (event.type === "tool_dispatch_blocked" && data.reason === "tool_call_limit") {
    hint = (data.purpose === "verification" ? "验收" : "任务") + "需要 " + data.requested + " 次调用，剩余 " + data.remaining + " 次";
  }
  if (event.type === "model_retry_scheduled") hint = data.delay_seconds + " 秒后重试";
  if (event.type === "model_error") hint = reasons[data.code] || data.code;
  if (event.type === "summary_updated") hint = "版本 " + data.version + " · 覆盖 " + data.from_group_seq + "–" + data.covered_group_seq
    + " 组 · 估算 " + data.input_tokens_before_estimate + " → " + data.input_tokens_after_estimate + " tokens";
  if (event.type === "context_measured") hint = "估算 " + data.input_tokens_estimate + " / 阈值 " + data.threshold_tokens + " tokens";
  if (data.display_truncated) hint = "长详情已截断";
  return clipped(hint);
}
function eventDetails(event, hint = eventHint(event)) {
  const details = node("details"); details.dataset.sequence = String(event.sequence);
  const summary = node("summary");
  hint = hint.replace(/^\s{0,3}#{1,6}\s+/gm, "");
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
  conversation?.event(event);
  const hint = eventHint(event);
  appendBounded($("events"), eventDetails(event, hint));
  if (["tool_requested", "tool_responded", "tool_dispatch_blocked"].includes(event.type)) {
    appendBounded($("tool-events"), eventDetails(event, hint)); $("tools-empty").hidden = true;
  }
  if (["model_requested", "summary_requested"].includes(event.type)) observedCalls++;
  if (event.type === "tool_requested") observedTools++;
  if (event.type === "tool_batch_rejected") observedTools += event.data.call_ids?.length || 0;
  if (event.type === "model_requested") observedTurn = Math.max(observedTurn, event.data.turn || 0);
  if (!displayedLogs) $("logs").replaceChildren();
  let level = event.type === "plan_updated" ? "STEP" : event.type.startsWith("tool_") ? "TOOL" : "INFO";
  if (event.type === "model_error" || event.data.result?.ok === false) level = "ERROR";
  else if (["model_retry_scheduled", "tool_dispatch_blocked", "approval_expired"].includes(event.type)) level = "WARN";
  else if (event.type === "run_finished") level = ["failed", "verification_failed", "budget_exceeded"].includes(event.data.status) ? "WARN" : "END";
  const row = node("div", "log-row"); row.dataset.sequence = String(event.sequence);
  const tag = node("span", "log-level", level); tag.dataset.level = level;
  let logHint = hint;
  if (event.type === "model_responded") logHint = event.data.message?.content ? "收到文本回复 · " + event.data.message.content.length + " 字" : "模型选择工具";
  if (event.type === "model_requested" && event.data.turn) logHint = "第 " + event.data.turn + " 轮交互";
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
const historySelection = new Set();
let managing = false, visibleRecords = [], deleting = [], deletingSession = null, historyGeneration = 0;
function updateSelection() {
  $("batch-tools").hidden = !managing;
  text("manage-history", managing ? "返回对话列表" : "清理记录");
  $("select-history").disabled = !visibleRecords.length;
  $("select-history").checked = !!visibleRecords.length && visibleRecords.length === historySelection.size;
  $("select-history").indeterminate = historySelection.size > 0 && historySelection.size < visibleRecords.length;
  $("delete-selection").disabled = !historySelection.size || historySelection.size > 100;
  text("delete-selection", historySelection.size > 100 ? "一次最多删除 100 条" :
    historySelection.size ? "删除所选（" + historySelection.size + "）" : "删除所选");
}
function confirmDelete(ids, session = null) {
  if (!ids.length || posting) return;
  deleting = ids;
  deletingSession = session;
  text("delete-title", session ? "删除对话及全部 " + ids.length + " 次运行？" : "永久删除 " + ids.length + " 条运行记录？");
  text("delete-description", "所选记录的回答、日志、工作副本和生成文件将永久删除。" +
    (session ? "会话上下文也会被删除。原始文件和长期记忆保留。" : "原始文件、长期记忆及会话上下文保留。"));
  const records = runs.filter(row => ids.includes(row.run_id));
  text("delete-preview", records.slice(0, 3).map(row => clipped(row.task.trim() || row.run_id, 56)).join("\n")
    + (ids.length > 3 ? "\n另有 " + (ids.length - 3) + " 条记录" : ""));
  $("delete-error").hidden = true;
  $("delete-dialog").showModal();
}
function toggleFilters(visible) {
  $("history-filters").hidden = !visible;
  $("toggle-filters").setAttribute("aria-expanded", String(visible));
  if (!visible) {
    for (const name of ["workspace", "period", "filter"]) $("history-" + name).value = "";
  }
}
$("thread-search").addEventListener("click", () => {
  sidebar.closeDrawer();
  managing = false;
  historySelection.clear();
  $("history-notice").hidden = true;
  $("history-search").value = "";
  toggleFilters(false);
  renderHistory();
  $("history-dialog").showModal();
  $("history").scrollTop = 0;
  const older = $("history").querySelector("details");
  if (older) older.open = false;
});
$("close-history").addEventListener("click", () => $("history-dialog").close());
$("toggle-filters").addEventListener("click", () => {
  toggleFilters($("history-filters").hidden);
  renderHistory();
});
$("history-search").addEventListener("input", renderHistory);
$("history-search").addEventListener("keydown", event => {
  if (event.isComposing || managing) return;
  const first = $("history").querySelector("button");
  if (event.key === "Enter") {
    event.preventDefault();
    first?.click();
  }
  if (event.key === "ArrowDown") {
    event.preventDefault();
    first?.focus();
  }
});
for (const name of ["workspace", "period", "filter"]) {
  $("history-" + name).addEventListener("change", renderHistory);
}
$("manage-history").addEventListener("click", () => {
  managing = !managing;
  $("history").scrollTop = 0;
  historySelection.clear();
  $("history-notice").hidden = true;
  renderHistory();
});
$("select-history").addEventListener("change", event => {
  historySelection.clear();
  if (event.target.checked) for (const id of visibleRecords) historySelection.add(id);
  lastHistoryKey = "";
  renderHistory();
});
$("delete-selection").addEventListener("click", () => confirmDelete([...historySelection]));
$("cancel-delete").addEventListener("click", () => $("delete-dialog").close());
$("delete-dialog").addEventListener("cancel", event => { if (posting) event.preventDefault(); });
$("confirm-delete").addEventListener("click", async () => {
  if (posting || !deleting.length) return;
  posting = true; controls();
  $("confirm-delete").disabled = $("cancel-delete").disabled = true;
  try {
    const url = deletingSession ? "/api/sessions/" + deletingSession + "/delete" : "/api/history/delete";
    const {deleted} = await api(url, {ids: deleting});
    historyGeneration++;
    runs = runs.filter(row => !deleted.includes(row.run_id));
    historySelection.clear();
    managing = false;
    if (deleted.includes(selected)) select("", currentPage);
    sidebar?.update();
    if (snapshot) sidebar?.show(snapshot);
    renderHistory();
    $("delete-dialog").close();
    text("history-notice", "已删除 " + deleted.length + " 条运行记录。");
    $("history-notice").hidden = false;
    deleting = [];
  } catch (e) {
    text("delete-error", e.message === "conversation_changed" ? "对话已更新，请取消并重新核对要删除的内容。" :
      e.message === "run_delete_blocked" ? "任务正在运行或清理尚未完成，无法删除。" :
      "未能确认全部删除，请刷新列表核对。");
    $("delete-error").hidden = false;
  } finally {
    nextHistory = 0;
    posting = false; controls();
    $("confirm-delete").disabled = $("cancel-delete").disabled = false;
  }
});
function runGroup(status) {
  if (activeStatuses.has(status)) return "active";
  if (["failed", "interrupted", "budget_exceeded", "verification_failed"].includes(status)) return "failed";
  return status;
}
function renderBaselines() {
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
}

function historyEntry(run, title, showQuestion) {
  const row = node("div", "history-row");
  if (managing) {
    const box = node("input");
    box.type = "checkbox";
    box.disabled = activeStatuses.has(run.status);
    box.checked = historySelection.has(run.run_id);
    box.setAttribute("aria-label", "选择 " + displayRunId(run.run_id));
    box.addEventListener("change", () => {
      if (box.checked) historySelection.add(run.run_id);
      else historySelection.delete(run.run_id);
      updateSelection();
    });
    row.append(box);
  }
  const button = node("button", "recent-run");
  button.type = "button";
  const folder = run.workspace?.split(/[\\/]/).at(-1) || run.workspace;
  const name = title || run.task?.trim() || "未命名任务";
  const label = node("span", "history-title");
  label.append(node("span", "", managing ? run.task : name));
  if (showQuestion && !managing) label.append(node("small", "", run.task));
  button.append(label);
  if (folder) button.append(node("small", "history-folder", folder));
  const today = new Date(run.started_at).toDateString() === new Date().toDateString();
  const date = dateText(run.started_at, today);
  const time = today ? date.slice(0, 5) : managing ? date.slice(0, 11) : date.split(" ")[0];
  const active = activeStatuses.has(run.status);
  const when = node("small", "history-time", active ? statuses[run.status] : time);
  if (active) when.className += " running";
  button.append(when, node("span", "sr-only", "运行编号 " + run.run_id));
  button.title = [run.task, run.workspace, dateText(run.started_at)].filter(Boolean).join("\n");
  button.addEventListener("click", () => sidebar.openTurn(run));
  row.append(button);
  return row;
}

function renderHistory() {
  const query = ($("history-search").value || "").trim().toLowerCase();
  const workspace = $("history-workspace").value;
  const filter = $("history-filter").value;
  const days = Number($("history-period").value);
  const today = new Date();
  const since = days ? new Date(today.getFullYear(), today.getMonth(), today.getDate() - days + 1) : null;
  const titles = runs.map(row => sidebar?.threadTitle(row.session_id));
  const key = JSON.stringify([runs, titles, selected, query, filter, workspace, since, managing]);
  if (key === lastHistoryKey) return;
  lastHistoryKey = key;
  renderBaselines();
  const found = new Set();
  const entries = [], standalone = [];
  const filtered = query || filter || workspace || days;
  visibleRecords = [];
  // 正常浏览按会话去重，清理时逐条选择，避免误删整段对话。
  runs.forEach((run, index) => {
    if (workspace && workspaceKey(run.workspace || "") !== workspace) return;
    if (since && !(Date.parse(run.started_at) >= since)) return;
    if (filter && runGroup(run.status) !== filter) return;
    const title = titles[index];
    const matches = [title, run.workspace, run.run_id, run.model, statuses[run.status]]
      .some(value => value?.toLowerCase().includes(query));
    if (query && !matches && !run.task?.toLowerCase().includes(query)) return;
    if (!managing && run.session_id) {
      if (found.has(run.session_id)) return;
      found.add(run.session_id);
    }
    if (managing && !activeStatuses.has(run.status)) visibleRecords.push(run.run_id);
    const group = !managing && !filtered && !run.session_id ? standalone : entries;
    group.push(historyEntry(run, title, query && !matches && title && title !== run.task));
  });
  for (const id of historySelection) if (!visibleRecords.includes(id)) historySelection.delete(id);
  updateSelection();
  if (standalone.length && entries.length) {
    const older = node("details", "standalone");
    older.append(node("summary", "", "独立运行记录（" + standalone.length + "）"), ...standalone);
    entries.push(older);
  } else if (standalone.length) entries.push(...standalone);
  text("history-label", managing ? "选择要删除的单次运行" : filtered ? "搜索结果" : "最近对话");
  if (!entries.length) entries.push(node("p", "empty-note", filtered ? "没有匹配的对话" : "暂无对话"));
  const recent = $("recent-runs");
  recent.replaceChildren(...entries);
  $("history").replaceChildren(recent);
}
async function loadHistory() {
  const generation = historyGeneration;
  const value = await api("/api/runs");
  if (generation !== historyGeneration) return;
  runs = value.runs;
  workspacePicker?.sync(value.workspaces);
  sidebar?.update(value.workspaces, value.titles);
  if (snapshot) sidebar?.show(snapshot);
  renderHistory(); controls();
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
    let more = !activeStatuses.has(value.status);
    while (more && generation === epoch) {
      const page = await api("/api/runs/" + run + "/events?after=" + cursor);
      if (generation !== epoch) return;
      for (const event of page.events) appendEvent(event);
      cursor = page.cursor; more = page.has_more;
    }
    if (generation !== epoch) return;
    if (!activeStatuses.has(value.status)) {
      conversation?.finish();
      finishedReading = true;
      nextHistory = 0;
    }
    if (!value.result) {
      text("stat-calls", observedCalls); text("stat-tools", observedTools);
      text("turn-progress", turnCount(observedTurn, value.metadata.config?.max_turns));
    }
  } catch (e) {
    if (generation !== epoch) return;
    if (e.message === "run_not_found" && run) {
      select("", currentPage);
      error("这条运行记录已删除或不存在，可以直接开始新对话。");
    } else error("读取失败：" + e.message + "。请检查服务状态或刷新页面；不会自动重新提交任务。");
  }
  finally { loading = false; }
}
function select(run, page = "studio", sessionId = null) {
  activeTab = "answer";
  const row = runs.find(item => item.run_id === run);
  const nextSession = sessionId || row?.session_id;
  const continuing = nextSession && nextSession === (currentSession?.session_id || resumeId);
  sidebar?.reset(nextSession, sessionId && continuing ? snapshot : null);
  currentSession = null;
  resumeId = (continuing || !formDirty) && nextSession ? nextSession : null;
  if (!formDirty && row?.workspace) setWorkspace(row.workspace);
  prefilledRun = "";
  questionExpanded = false;
  pendingRunRequest = null;
  text("session-state", "发送首个问题时自动创建会话。");
  $("session-state").title = "";
  finishedReading = false; observedCalls = 0; observedTools = 0;
  $("studio").dataset.mode = run ? "run" : "new";
  $("result-header").hidden = true;
  $("tabs").hidden = !run;
  $("open-progress").hidden = true;
  for (const name of tabs) $("panel-" + name).scrollTop = 0;
  $("baseline").value = ""; $("comparison").replaceChildren();
  $("examples").hidden = !!run; $("answer-toolbar").hidden = true; $("answer-foot").hidden = true;
  text("result-heading", "");
  lastNetworkKey = ""; $("web-sources").replaceChildren(); renderReview(null);
  epoch++; selected = run; cursor = 0; snapshot = null; seen.clear();
  conversation?.reset(); meter?.reset();
  observedTurn = 0; displayedLogs = 0; lastAnswerKey = ""; lastPlanKey = ""; lastReportKey = "";
  lastRulesContent = null;
  $("events").replaceChildren(); $("tool-events").replaceChildren(); $("tools-empty").hidden = false;
  $("logs").replaceChildren(node("p", "console-empty", "等待任务事件…"));
  text("event-count", "0 条事件"); text("log-count", "0 条日志");
  for (const id of ["started-at", "finished-at", "elapsed", "turn-progress", "overview-workspace", "overview-model", "run-meta"]) { text(id, ""); $(id).title = ""; }
  text("status", run ? "读取运行记录…" : "准备就绪"); text("overview-badge", "待运行");
  $("overview-badge").dataset.status = "idle";
  text("result-subtitle", ""); text("result-duration", "");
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
  emptyAnswer(run ? "正在读取运行记录" : "让想法成为结果", run ? "正在恢复本次回答与执行轨迹。" : "填写任务目标，或选择一个示例开始。");
  window.history.replaceState(null, "", pagePath(page, run));
  for (const name of Object.keys(pages)) $("nav-" + name).href = pagePath(name, run);
  sidebar?.update();
  renderHistory(); setTab("answer");
  if (!sessionId || !continuing) window.scrollTo?.(0, 0);
  error(); controls(); return poll();
}
async function submit(mode) {
  if (posting) return;
  if (mode === "model" && $("switch-model").dataset.profile === "") {
    $("model-settings").click();
    return;
  }
  const generation = epoch;
  posting = true; controls(); error();
  try {
    const body = {task: mode === "approval_demo" ? "模拟审批演练" : $("task").value,
      workspace: $("workspace").value, input_files: mode === "model" ? workspaceInputs() : [], mode};
    if (mode === "model") {
      if (!currentSession) {
        const session = await requestSession(resumeId);
        if (generation !== epoch) return;
        currentSession = session;
      }
      body.model_profile = $("switch-model").dataset.profile;
      body.checks = taskChecks();
      body.session_id = currentSession.session_id;
      const key = pretty(body);
      if (pendingRunRequest?.key !== key) pendingRunRequest = {key, id: crypto.randomUUID().replaceAll("-", "")};
      body.request_id = pendingRunRequest.id;
    }
    const value = await api("/api/runs", body, mode === "model" ? attachments : null);
    if (generation !== epoch) return;
    if (mode === "model") clearDraft();
    nextHistory = 0;
    if (currentPage !== "studio") showPage("studio");
    if (selected) window.history.pushState(null, "", pagePath("studio", value.run_id));
    select(value.run_id, "studio", body.session_id);
  } catch (e) {
    if (generation !== epoch) return;
    if (e.message === "invalid_task_checks") {
      if (!$("check-options").open) $("check-options").showModal();
      text("check-error", "请检查文件相对路径、JSON 指针和标量。字符串值需要英文双引号。");
      $("check-error").hidden = false;
    } else if (e.message === "verification_script_missing") {
      error("请添加服务配置指定的验收脚本。若脚本位于子目录，请在「选项」中保留其相对路径。");
    } else if (e.message === "session_missing_or_expired") {
      currentSession = null;
      error("这段对话已过期。要保留输入并独立提问，请在「选项」中选择「新建会话」。");
    } else if (e.message === "workspace_must_exist") {
      error("工作文件夹不存在，请在「选项」中重新选择工作空间。");
    } else error(reasons[e.message] || "提交失败：" + e.message + "。可在「搜索对话」中核对是否已启动。");
  }
  finally { posting = false; controls(); }
}
function requestSession(id) {
  return id ? api("/api/sessions/" + id) : api("/api/sessions", {workspace: $("workspace").value});
}
async function chooseSession(continuing) {
  if (posting) return;
  const generation = epoch;
  const id = continuing ? snapshot.metadata.session_id : null;
  posting = true; controls(); error();
  try {
    if (continuing && formDirty && hasDraft()
        && !window.confirm("继续会话将新建任务，清空当前目标、材料和任务验收条件。继续吗？")) return;
    const session = await requestSession(id);
    if (generation !== epoch) return;
    currentSession = session;
    resumeId = continuing ? session.session_id : null;
    setWorkspace(session.project);
    text("session-state", "会话 " + displayRunId(session.session_id) + " · " + dateText(session.expires_at) + " 到期");
    $("session-state").title = session.session_id;
    if (continuing) clearDraft();
    if ($("chat-settings").open) $("chat-settings").close();
    $("task").focus();
    formDirty = true; pendingRunRequest = null;
  } catch (e) {
    if (generation !== epoch) return;
    currentSession = null;
    resumeId = id;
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
$("task-form").addEventListener("submit", event => {
  event.preventDefault();
  if ($("start").disabled || $("chat-settings").open || $("check-options").open) return;
  void submit("model");
});
$("demo").addEventListener("click", () => {
  $("run-help").close();
  $("chat-settings").close();
  void submit("approval_demo");
});
$("cancel").addEventListener("click", () => void action("cancel"));
$("approve").addEventListener("click", () => void action("approve"));
$("reject").addEventListener("click", () => void action("reject"));
$("task").addEventListener("input", () => { formDirty = true; controls(); });
$("task").addEventListener("keydown", event => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
    event.preventDefault();
    if (!$("start").disabled) $("task-form").requestSubmit();
  }
});
$("workspace").addEventListener("input", () => {
  $("input-files").value = "";
  countInputs();
  formDirty = hasDraft();
  if (selected || currentPage !== "studio") navigate("studio", "");
  else {
    currentSession = resumeId = pendingRunRequest = null;
    meter?.reset();
    $("session-state").title = "";
    error();
  }
  text("session-state", "已切换工作空间，下次发送会开始新对话。");
  controls();
});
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
  try { await navigator.clipboard.writeText(snapshot.result.answer); text("copy-state", "已复制"); }
  catch { text("copy-state", "复制失败"); }
  setTimeout(() => text("copy-state", ""), 1600);
});
async function boot() {
  try {
    const session = await api("/api/session"); token = session.token;
    if (session.username) bindAccount(session.username);
    inputLimits = {bytes: session.input_bytes, count: session.input_count, read: session.read_bytes};
    serviceChecks = session.check_ids;
    countChecks();
    if (serviceChecks.length) {
      const scripts = session.verification_scripts;
      text("check-policy", "固定检查 · " + serviceChecks.join("、") + "。可在下方追加条件。"
        + (scripts.length ? "请添加验收脚本 " + scripts.join("、") + "。脚本仅供执行器使用。" : ""));
    }
    bindModels(session.models);
    conversation = createConversation();
    meter = createMeter();
    defaultWorkspace = session.default_workspace;
    workspacePicker = bindWorkspaces(session);
    setWorkspace(workspacePicker.initial);
    sidebar = bindSidebar();
    text("network-notice", session.network_available ? "联网已启用：搜索词和待读网址会发送给 Tavily，模型可在预算内自动调用。" :
      session.network_enabled ? "联网不可用：尚未配置 Tavily 密钥。" : "联网默认关闭；启用后搜索词和待读网址会发送给 Tavily。");
    const page = pageFromLocation();
    const run = location.hash.slice(1);
    await loadHistory(); nextHistory = Date.now() + 3000;
    await sidebar.restore(validRunId(run) ? run : (runs.find(r => activeStatuses.has(r.status))?.run_id || ""), page);
    bindNavigation();
    showPage(page);
    if (session.process_control_blocked) error("遗留容器清理未确认，新任务已阻止；请核查运行记录中的 sandbox.json。");
    setInterval(() => void poll(), 700);
  } catch (e) {
    if (e.message === "login_required") return showLogin();
    error("连接服务失败：" + e.message + "。请确认服务已启动并刷新页面。");
  }
}
void boot();
