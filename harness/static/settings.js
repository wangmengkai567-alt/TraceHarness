"use strict";

// 密钥输入框只接受本次填写的内容，服务端不会回传已保存的密钥。
function bindModels(initial) {
  const modal = $("models-dialog"), form = $("model-form"), fields = $("model-fields");
  const inputs = {model: "model-name", base_url: "model-url", model_context_window: "model-window",
    auto_compact_token_limit: "model-compact", max_completion_tokens: "model-output", completion_token_parameter: "model-parameter",
    request_timeout_seconds: "model-timeout"};
  const errors = {
    invalid_model_profile: "请检查模型名和接口根地址。远程地址需使用 HTTPS，不要填写 /chat/completions 或查询参数。",
    model_key_required: "请为这个接口填写有效的 API 密钥。",
    model_profile_changed: "配置已在其他页面更改，请关闭后重新打开。",
    credential_store_unavailable: "无法访问系统凭据库，请检查系统登录状态和凭据管理器。",
    old_key_cleanup_failed: "模型配置已更新，但未能删除旧密钥，请在系统凭据管理器中核对。",
    profile_write_failed: "配置未能写入，请检查运行目录的写入权限。",
    model_profile_limit: "最多保存 30 个自定义模型，请先移除不用的配置。",
    another_run_is_active: "任务正在运行，结束后即可更改配置。",
    model_http_401: "认证失败，请核对 API 密钥。",
    model_http_403: "当前密钥没有访问权限。",
    model_http_404: "找不到模型或接口，请核对名称和地址。",
    model_http_429: "请求受限，请检查额度或稍后再试。",
    model_transport_error: "无法连接模型服务，请核对地址和网络。",
    model_request_timeout: "测试超时，请检查服务是否可用。"
  };
  let data, current, busy = false;
  function threshold(profile) {
    const cap = Math.floor(profile.model_context_window * data.compaction_window_percent / 100);
    return Math.min(profile.auto_compact_token_limit ?? cap, cap);
  }
  function update(value) {
    data = value;
    const active = data.profiles.find(item => item.id === data.active);
    text("service-model", active.model);
    $("service-model").title = active.model;
    $("switch-model").dataset.profile = active.id;
    $("switch-model").dataset.window = active.model_context_window;
    $("switch-model").dataset.threshold = threshold(active);
    meter?.update();
  }
  function feedback(message = "", failed = false) {
    text("model-feedback", message);
    $("model-feedback").dataset.failed = String(failed);
  }
  function read() {
    const body = {id: current.id, api_key: $("model-key").value.trim()};
    for (const [name, id] of Object.entries(inputs)) {
      body[name] = $(id).type === "number" ? $(id).valueAsNumber : $(id).value.trim();
    }
    if (!$("model-compact").value) body.auto_compact_token_limit = null;
    return body;
  }
  function changed() {
    const body = read();
    return !!body.api_key || Object.keys(inputs).some(name => body[name] !== current[name]);
  }
  function refresh() {
    const draft = read(), limit = threshold(draft);
    const percent = data.compaction_window_percent + "%";
    $("model-compact").placeholder = "按窗口的 " + percent + " 计算";
    const capped = draft.auto_compact_token_limit > limit;
    text("compact-preview", $("model-window").validity.valid && $("model-compact").validity.valid && limit > 0 ?
      (capped ? "已按窗口的 " + percent + " 封顶。" : "") +
      Math.ceil(limit * .75).toLocaleString() + " Token 时提醒，" + limit.toLocaleString() + " Token 时尝试压缩。" +
      (capped ? "" : "上限为窗口的 " + percent + "。") : "请填写有效的窗口和压缩阈值。");
    const same = $("model-url").value.trim().replace(/\/+$/, "") === current.base_url.replace(/\/+$/, "");
    const known = same && (current.source === "vault" || data.env_key);
    $("model-key").required = !known;
    $("model-key").placeholder = known ? (current.source === "env" ? "留空使用启动配置的密钥" : "留空保留已保存的密钥") : "请输入此服务的 API 密钥";
    text("key-hint", "新密钥保存在系统凭据管理器中。更换地址需重新填写。");
    const use = current.id && !changed();
    text("save-model", use ? (current.id === data.active ? "正在使用" : "切换使用") :
      current.id === "default" ? "另存并使用" : "保存并使用");
    $("save-model").disabled = busy || Boolean(use && current.id === data.active);
    $("remove-model").hidden = !current.id || current.id === "default";
  }
  function choose(item) {
    current = item;
    const list = $("model-list");
    list.replaceChildren();
    for (const profile of data.profiles) {
      const btn = node("button", "profile-row");
      btn.type = "button";
      btn.setAttribute("aria-pressed", String(profile.id === current.id));
      btn.append(node("strong", "", profile.model),
        node("small", "", new URL(profile.base_url).host),
        node("small", "", "压缩阈值 " + threshold(profile).toLocaleString()),
        node("span", "", [profile.id === data.active ? "使用中" : "", profile.id === "default" ? "启动配置" : ""].filter(Boolean).join(" · ")));
      btn.title = profile.model + " · " + profile.base_url;
      btn.addEventListener("click", () => { if (profile.id !== current.id && discard()) choose(profile); });
      list.append(btn);
    }
    text("model-title", !current.id ? "添加模型" : current.id === "default" ? "启动配置" : "编辑模型");
    for (const [name, id] of Object.entries(inputs)) $(id).value = current[name];
    $("model-key").value = "";
    $("model-advanced").open = false;
    feedback();
    refresh();
  }
  function discard() {
    return !busy && (!changed() || window.confirm("放弃未保存的模型配置？"));
  }
  async function open() {
    if (busy || posting) return;
    choose(data.profiles.find(item => item.id === data.active));
    modal.showModal();
    lock(true);
    try {
      update(await api("/api/models"));
      choose(data.profiles.find(item => item.id === data.active));
    } catch (e) { feedback("读取配置失败，请重新打开。", true); }
    finally { lock(false); }
  }
  function lock(value) {
    busy = value;
    fields.disabled = value;
    $("model-list").inert = value;
    for (const id of ["close-models", "add-model", "remove-model", "test-model"]) $(id).disabled = value;
    refresh();
  }
  async function perform(action) {
    if (busy) return;
    const body = read();
    if (action === "remove") {
      if (!window.confirm("删除「" + current.model + "」的配置和专用密钥？正在使用的配置删除后将切回启动配置。")) return;
    } else if (action !== "activate") {
      if (!form.reportValidity()) return;
      if (body.max_completion_tokens >= Math.floor(body.model_context_window * .95)) {
        $("model-advanced").open = true;
        return feedback("最大输出必须小于上下文窗口的 95%。", true);
      }
    }
    lock(true);
    feedback(action === "test" ? "正在连接模型…" : "正在更新配置…");
    try {
      const result = await api("/api/models/" + action, ["remove", "activate"].includes(action) ? {id: current.id} : body);
      if (action === "test") return feedback("连接成功，模型已响应。");
      update(result);
      pendingRunRequest = null;
      if (action === "remove") {
        choose(data.profiles.find(item => item.id === data.active));
        feedback("配置已删除。");
      } else modal.close();
    } catch (e) {
      feedback(errors[e.message] || "操作失败，请核对配置和服务状态（" + e.message + "）。", true);
    } finally { lock(false); }
  }
  update(initial);
  $("model-settings").addEventListener("click", open);
  $("switch-model").addEventListener("click", open);
  $("close-models").addEventListener("click", () => { if (discard()) modal.close(); });
  modal.addEventListener("cancel", event => { if (!discard()) event.preventDefault(); });
  modal.addEventListener("close", () => { $("model-key").value = ""; });
  $("add-model").addEventListener("click", () => {
    if (discard()) {
      choose({...data.profiles[0], id: "", model: ""});
      $("model-name").focus();
    }
  });
  form.addEventListener("input", () => { refresh(); feedback(); });
  $("model-url").addEventListener("input", () => { $("model-key").value = ""; });
  $("model-advanced").addEventListener("invalid", () => { $("model-advanced").open = true; }, true);
  form.addEventListener("submit", event => {
    event.preventDefault();
    void perform(current.id && !changed() ? "activate" : "save");
  });
  $("test-model").addEventListener("click", () => void perform("test"));
  $("remove-model").addEventListener("click", () => void perform("remove"));
}
