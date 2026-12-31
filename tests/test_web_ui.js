"use strict";
// Run with node tests/test_web_ui.js. No browser, packages or project server needed.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
class Element {
  constructor(tag = "div") { this.tagName = tag; this.children = []; this.dataset = {}; this._text = ""; this.attributes = new Map(); this.listeners = new Map(); }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get firstElementChild() { return this.children[0] || null; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this._text = ""; this.children = nodes; }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
  addEventListener(type, callback) { this.listeners.set(type, callback); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name); }
  focus() { this.focused = true; }
}
const elements = new Map();
const element = (id) => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
const context = vm.createContext({
  URL,
  document: {getElementById: element, createElement: (tag) => new Element(tag), createTextNode: (text) => { const node = new Element("#text"); node.textContent = text; return node; }},
  // Leave startup pending so these checks exercise rendering without HTTP or timers.
  fetch: () => new Promise(() => {}),
  localStorage: {setItem() {}},
  window: {history: {replaceState() {}}, confirm: () => true},
  location: {pathname: "/"},
});
for (const script of ["review.js", "app.js"]) {
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../harness/static", script), "utf8"), context);
}
const value = {
  run_id: "historical", status: "budget_exceeded", metadata: {mode: "openai_compatible",
    config: {max_turns: 8, request_timeout_seconds: 30, total_timeout_seconds: 120}},
  state: {plan: []}, rules: null, artifacts: [], checks: {verified: false, note: "unverified"},
  result: {answer: null, reason: "turn_limit", turns: 8}, approval: null,
};
context.render(value);
assert.match(element("answer").textContent, /轮数上限/);
assert.equal(element("plan-progress").textContent, "尚未建立计划");
context.render({...value, result: {answer: null, reason: "completion_token_limit", turns: 2}});
assert.match(element("answer").textContent, /单次 token 上限/);
context.render(value);
for (const id of ["20261015001", "202610151000", "a".repeat(32)]) assert(context.validRunId(id));
for (const id of ["2026101501", "../20261015001", "20261015001/other"]) assert(!context.validRunId(id));
value.run_id = "20261015001";
context.render(value);
assert.equal(element("run-meta").textContent, "20261015001");
vm.runInContext('runs = [{run_id: "20261015001", status: "unverified", task: "task"}]; renderHistory();', context);
assert.match(element("recent-runs").textContent, /20261015001/);
assert.match(element("history").textContent, /20261015001/);
assert.match(element("run-limits").textContent, /8 \/ 8/);
assert.match(element("run-limits").textContent, /单次请求时限：30 秒/);
assert.match(element("run-limits").textContent, /总时限：120 秒/);
assert.match(element("run-limits").textContent, /历史运行未启用/);
value.metadata.final_response_policy = "reserve_last_turn";
value.status = "unverified";
value.result = {answer: "Agent 是智能体。", reason: "model_finished_without_verifier", turns: 1};
context.render(value);
assert.equal(element("answer").textContent, "Agent 是智能体。");
assert.match(element("run-limits").textContent, /最后一轮仅用于最终答复/);
const event = {sequence: 1, type: "final_response_requested", data: {turn: 8}};
context.appendEvent(event);
context.appendEvent(event);
assert.equal(element("events").children.length, 1);
assert.equal(element("event-count").textContent, "1 条事件");
context.setTab("trace");
assert.equal(element("panel-trace").hidden, false);
assert.equal(element("panel-answer").hidden, true);
assert.equal(element("tab-trace").getAttribute("aria-selected"), "true");
let prevented = false;
element("tab-trace").listeners.get("keydown")({key: "ArrowRight", preventDefault() { prevented = true; }});
assert.equal(prevented, true);
assert.equal(element("panel-tools").hidden, false);
context.renderAnswer("# Agent 是什么？\n\n**加粗**与 `code`\n\n<script>bad()</script>\n\n- 文件操作\n- 工具反馈");
const descendants = (target) => [target, ...target.children.flatMap(descendants)];
assert(descendants(element("answer")).some((el) => el.tagName === "h1"));
assert(descendants(element("answer")).some((el) => el.tagName === "strong"));
assert(descendants(element("answer")).some((el) => el.tagName === "code"));
assert(!descendants(element("answer")).some((el) => ["script", "img"].includes(el.tagName)));
assert.match(element("answer").textContent, /<script>bad\(\)<\/script>/);
const rulesMarkdown = "# 项目协作约定\n\n## 架构\n\n- Python 后端\n- **保留规范**\n\n<script>bad()</script>";
value.rules = {present: true, sha256: "original-rules-hash", content: rulesMarkdown};
context.render(value);
assert(descendants(element("rules")).some((el) => el.tagName === "h1" && el.textContent === "项目协作约定"));
assert(descendants(element("rules")).some((el) => el.tagName === "h2" && el.textContent === "架构"));
assert(descendants(element("rules")).some((el) => el.tagName === "ul"));
assert(!descendants(element("rules")).some((el) => el.tagName === "script"));
assert.doesNotMatch(element("rules").textContent, /#{1,6} /);
assert.equal(element("rules-raw").textContent, rulesMarkdown);
assert.equal(value.rules.content, rulesMarkdown);
assert.match(element("rules-version").textContent, /original-rules-hash/);
const renderedRules = element("rules").children[0];
context.render(value);
assert.equal(element("rules").children[0], renderedRules, "polling must preserve unchanged rules rendering");
for (const event of [
  {sequence: 7, type: "rules_loaded", data: {content: rulesMarkdown}},
  {sequence: 8, type: "model_responded", data: {message: {content: "## 模型说明\n\n- 已读取资料"}}},
  {sequence: 9, type: "tool_responded", data: {name: "read_webpage", result: {ok: true, data: {content: "# 网页标题\n\n正文"}}}},
  {sequence: 10, type: "tool_requested", data: {name: "write_file", arguments: JSON.stringify({content: "# 摘要\n\n内容"})}},
]) {
  const details = context.eventDetails(event);
  assert.equal(details.children[0].children[0].textContent, String(event.sequence));
  assert.equal(details.children[0].children[0].className, "event-sequence");
  assert.doesNotMatch(details.children[0].textContent, /#/);
  assert(descendants(details.children[1]).some((el) => /^h[1-3]$/.test(el.tagName)));
  assert.equal(details.children[2].children[0].textContent, "原始事件数据");
  assert(!descendants(details).some((el) => el.tagName === "script"));
}
const codePreview = new Element();
context.renderMarkdown(codePreview, "# 标题\n\n```python\n# 保留代码注释\n```", "answer-content context-markdown");
assert.equal(descendants(codePreview).find((el) => el.tagName === "code").textContent, "# 保留代码注释");
const emptyEvent = context.eventDetails({sequence: 11, type: "run_started", data: {}});
assert.equal(emptyEvent.children[0].textContent, "11运行开始");
element("follow-logs").checked = true;
element("logs").scrollHeight = 1234;
for (let sequence = 2; sequence <= 501; sequence++) {
  context.appendEvent({sequence, type: "tool_requested", data: {name: "read_file", arguments: '{"path":"input.txt"}'}});
}
assert.equal(element("events").children.length, 300);
assert.equal(element("tool-events").children.length, 300);
assert.equal(element("logs").children.length, 300);
assert.equal(element("logs").scrollTop, 1234);
assert.equal(element("event-count").textContent, "501 条事件");
context.clearLogs();
assert.equal(element("events").children.length, 300);
assert.match(element("log-count").textContent, /显示已清空/);
context.appendEvent(event);
assert.equal(element("logs").children.length, 1); // Duplicate does not repopulate cleared logs.
element("follow-logs").checked = false;
element("logs").scrollTop = 50;
context.appendEvent({sequence: 502, type: "model_requested", data: {turn: 2}});
assert.equal(element("logs").children.length, 1);
assert.match(element("logs").textContent, /请求模型 · 第 2 轮交互/);
assert.equal(element("logs").scrollTop, 50);
assert.equal(element("event-count").textContent, "502 条事件");
context.appendEvent({sequence: 503, type: "model_requested", data: {
  turn: 3, attempt: 2, model_call: 4, final_response_only: false,
  display_truncated: true, preview: "long request details",
}});
assert.match(element("logs").textContent, /请求模型 · 第 3 轮交互/);
assert.doesNotMatch(element("logs").textContent, /第 — 轮交互/);
context.render({...value, status: "running", result: null});
assert.equal(element("turn-progress").textContent, "3 / 8");
element("logs").listeners.get("keydown")({key: "Home", preventDefault() {}});
assert.equal(element("logs").scrollTop, 0);
assert.equal(element("follow-logs").checked, false);
element("logs").listeners.get("keydown")({key: "End", preventDefault() {}});
assert.equal(element("logs").scrollTop, 1234);
assert.equal(element("follow-logs").checked, true);
context.select("");
assert.equal(element("status").textContent, "准备就绪");
assert.match(element("answer").textContent, /让想法成为结果/);
assert.equal(element("events").children.length, 0);
assert.equal(element("approval-section").hidden, true);
value.status = "awaiting_approval";
value.approval = {type: "shell", id: "approval-one", status: "pending", command: "<script>bad()</script>",
  shell: "/bin/sh", image: "harness-sandbox:1", workspace: "D:/copy", timeout_seconds: 10, argv: ["/bin/sh", "-c", "<script>bad()</script>"]};
context.render(value);
assert.equal(element("approval-section").hidden, false);
assert.match(element("approval").textContent, /<script>bad\(\)<\/script>/);
assert.match(element("approval").textContent, /harness-sandbox:1/);
assert.match(element("approval").textContent, /timeout_seconds/);
assert.equal(element("approve").textContent, "批准执行此命令");
assert.equal(element("approve").disabled, false);
value.approval.status = "approved";
context.render(value);
assert.equal(element("approve").disabled, true);
value.status = "completed";
value.checks = {verified: true, note: "configured only"};
value.result = {answer: "done", checks: [{id: "content", passed: true}], operations: [], unresolved: ["<script>bad()</script>"], artifacts: []};
context.render(value);
assert.equal(element("status").textContent, "指定检查通过");
assert.match(element("verification").textContent, /仅所配置检查/);
assert.match(element("completion-report").textContent, /content/);
assert.match(element("completion-report").textContent, /<script>bad\(\)<\/script>/);
const expandedReport = element("completion-report").children[0];
expandedReport.open = true;
context.render(JSON.parse(JSON.stringify(value)));
assert.equal(element("completion-report").children[0], expandedReport, "polling must not replace an unchanged report");
assert.equal(expandedReport.open, true, "polling must preserve report expansion");
value.result.unresolved.push("new evidence");
context.render(value);
assert.equal(element("completion-report").children[0].open, true, "updated evidence should remain expanded");
assert.match(element("completion-report").textContent, /new evidence/);
context.render({...value, run_id: "20261016099"});
assert.equal(element("completion-report").children[0].open, false, "a different run starts with its own collapsed report");
value.status = "verification_failed";
value.checks.verified = false;
context.render(value);
assert.equal(element("status").textContent, "检查失败");
value.status = "verifying";
context.render(value);
assert.equal(element("cancel").disabled, false);
value.network = {available: true, requests: {search: 1, extract: 1}, sources: [
  {source_id: "S1", url: "https://example.com/article", title: "<script>bad()</script>", document_id: "D1", read_ranges: [[0, 100]]},
  {source_id: "S2", url: "javascript:alert(1)", title: "bad link"}]};
value.result.citation_check = {unknown: ["S99"]};
context.render(value);
const sources = element("web-sources");
assert.match(sources.textContent, /搜索请求 1/);
assert.match(sources.textContent, /未知来源编号：S99/);
assert.equal(descendants(sources).filter((el) => el.tagName === "a").length, 1);
assert(!descendants(sources).some((el) => el.tagName === "script"));
const renderedSource = sources.children[2];
context.render(value);
assert.equal(sources.children[2], renderedSource, "polling must not replace unchanged source details");
context.renderAnswer("[S1](https://example.com/article) [evil](javascript:alert(1))");
assert.equal(descendants(element("answer")).filter((el) => el.tagName === "a").length, 1);
assert.equal(descendants(element("answer")).find((el) => el.tagName === "a").rel, "noopener noreferrer");
const pendingQuestion = {...value, status: "awaiting_user", result: null, approval: null,
  question: {question_id: "q1", question: "<script>bad()</script>输出格式？", status: "pending", wait_timeout_seconds: 120, max_answer_chars: 4000}};
context.render(pendingQuestion);
assert.equal(element("question-section").hidden, false);
assert.equal(element("status").textContent, "等待你的回答");
assert.equal(element("start").disabled, true);
assert.equal(element("cancel").disabled, false);
assert.equal(element("approve").disabled, true);
assert.equal(element("submit-answer").disabled, true);
assert.equal(element("user-answer").disabled, false);
assert.match(element("user-question").textContent, /<script>/);
assert(!descendants(element("question-section")).some(el => el.tagName === "script"));
element("user-answer").value = "CSV";
context.render(pendingQuestion);
assert.equal(element("user-answer").value, "CSV", "polling preserves draft");
assert.equal(element("submit-answer").disabled, false);
context.render({...pendingQuestion, question: {...pendingQuestion.question, status: "answered"}});
assert.equal(element("submit-answer").disabled, true);
assert.equal(element("user-answer").disabled, true);
assert.match(element("question-state").textContent, /已接收/);
context.render({...pendingQuestion, question: {...pendingQuestion.question, question_id: "q2"}});
assert.equal(element("user-answer").value, "", "a new question clears old draft");
context.render({...pendingQuestion, status: "interrupted", question: null});
assert.equal(element("question-section").hidden, true);
assert.equal(element("submit-answer").disabled, true);
context.select("");
assert.equal(element("question-section").hidden, true);
console.log("PASS: existing UI plus clarification state, safe question text, draft preservation and single-use controls");

context.render({...value, summary: {version: 2, covered_group_seq: 7, text: '<script>untrusted</script>'},
  context: {input_tokens_estimate: 6500, threshold_tokens: 12000, model_context_window: 1000000,
    input_chars: 18000, retained_groups: 4}});
assert.match(element("summary-version").textContent, /版本 2.*7/);
assert.match(element("context-usage").textContent, /估算 6500.*12000.*1000000/);
assert.equal(element("context-summary").textContent, '<script>untrusted</script>');
assert(!descendants(element("context-summary")).some(el => el.tagName === "script"));
assert.match(context.eventHint({type: "summary_updated", data: {version: 2, from_group_seq: 3,
  covered_group_seq: 7, input_tokens_before_estimate: 13000, input_tokens_after_estimate: 6500}}), /13000 → 6500 tokens/);
context.render({...value, result: {reason: "summary_model_call_reserve"}});
assert.match(element("answer").textContent, /保留最终回答/);
console.log("PASS: summary coverage, token estimate, safe text and explicit summary failure rendering");
context.select("");

const realExample = JSON.parse(fs.readFileSync(path.join(__dirname, "../examples/order/run-summary.json"), "utf8"));
context.render({...value, status: "completed", result: realExample, checks: {verified: true}});
assert.match(element("review").textContent, /第 1 次 · 通过/);
assert.match(element("review").textContent, /5 \/ 5/);
assert.match(element("attention").textContent, /update_plan/);
assert.match(element("attention").textContent, /1 步未标记完成/);
context.renderOperations({operations: [{name: "read_file", ok: true, turn: 2, elapsed_ms: 0},
  {name: "write_file", ok: true}]});
const operationRows = descendants(element("operation-report")).filter(el => el.tagName === "tr");
assert.match(operationRows[1].textContent, /第 2 轮.*0 ms/);
assert.match(operationRows[2].textContent, /^未记录.*未记录$/);
assert.equal(context.tokenText({...realExample, usage_coverage: {total_tokens: 4}}), "部分已知");
assert.equal(context.tokenText({}), "—");
assert.equal(context.tokenText({model_calls: 1, usage: {total_tokens: 0}, usage_coverage: {total_tokens: 1}}), "0");
context.renderComparison({baseline: {status: "failed", metrics: {model_calls: 1}},
  current: {status: "completed", metrics: {model_calls: 5}}, delta: {model_calls: 4},
  changed_conditions: ["checks"], unknown_conditions: ["inputs"]});
assert.match(element("comparison").textContent, /条件不同 · 验收条件/);
assert.match(element("comparison").textContent, /无法核对 · 材料指纹/);
assert.match(element("comparison").textContent, /\+4/);
context.select("");
assert.equal(element("comparison").textContent, "");
assert.equal(element("attention").hidden, true);
console.log("PASS: per-attempt verification, usage coverage, warnings and comparison reset");

(async () => {
  const calls = [];
  context.api = async (path, body) => {
    calls.push({path, body});
    return {session_id: "session-one", project: "D:/project", expires_at: "2026-11-14T00:00:00Z"};
  };
  element("workspace").value = "D:/project";
  assert.equal(element("start").disabled, true);
  await context.chooseSession(false);
  assert.equal(calls[0].path, "/api/sessions");
  assert.equal(element("start").disabled, false);
  assert.match(element("session-state").textContent, /session-one/);
  context.render({...value, status: "unverified", metadata: {...value.metadata, session_id: "session-one"}});
  assert.equal(element("continue-session").disabled, false);
  element("task").value = "old goal";
  await context.chooseSession(true);
  assert.equal(calls[1].path, "/api/sessions/session-one");
  assert.equal(element("task").value, "");
  element("workspace").listeners.get("input")();
  assert.equal(element("start").disabled, true);
  context.api = async () => { throw new Error("session_missing_or_expired"); };
  await context.chooseSession(true);
  assert.equal(element("start").disabled, true);
  assert.match(element("session-state").textContent, /session_missing_or_expired/);
  console.log("PASS: explicit session creation, continuation, project change and missing-session controls");
})().catch(error => { console.error(error); process.exitCode = 1; });
