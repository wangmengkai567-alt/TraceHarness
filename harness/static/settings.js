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
    credential_store_unavailable: "密钥解密失败，请重新填写后保存。",
    model_endpoint_denied: "请选择服务器允许的模型接口地址。",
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
    const active = data.active ? data.profiles.find(item => item.id === data.active) : data.template;
    text("service-model", data.active ? active.model : "配置我的模型");
    $("service-model").title = data.active ? active.model : "请先设置自己的模型和 API 密钥";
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
    const known = same && Boolean(current.id);
    $("model-key").required = !known;
    $("model-key").placeholder = known ? "留空保留已保存的密钥" : "请输入自己的 API 密钥";
    text("key-hint", "密钥按账号加密保存。同一账号可跨浏览器使用，切换接口需重新填写。");
    const use = current.id && !changed();
    text("save-model", use ? (current.id === data.active ? "正在使用" : "切换使用") : "保存并使用");
    $("save-model").disabled = busy || Boolean(use && current.id === data.active);
    $("remove-model").hidden = !current.id;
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
        node("span", "", profile.id === data.active ? "使用中" : ""));
      btn.title = profile.model + " · " + profile.base_url;
      btn.addEventListener("click", () => { if (profile.id !== current.id && discard()) choose(profile); });
      list.append(btn);
    }
    text("model-title", current.id ? "编辑模型" : "添加模型");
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
    choose(data.active ? data.profiles.find(item => item.id === data.active) : data.template);
    modal.showModal();
    lock(true);
    try {
      update(await api("/api/models"));
      choose(data.active ? data.profiles.find(item => item.id === data.active) : data.template);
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
      if (!window.confirm("删除「" + current.model + "」的配置和专用密钥？删除正在使用的模型后，需重新选择或配置模型。")) return;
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
        choose(data.active ? data.profiles.find(item => item.id === data.active) : data.template);
        feedback("配置已删除。");
      } else modal.close();
    } catch (e) {
      feedback(errors[e.message] || "操作失败，请核对配置和服务状态（" + e.message + "）。", true);
    } finally { lock(false); }
  }
  $("model-url").replaceChildren(...initial.endpoints.map(url => new Option(url, url)));
  update(initial);
  $("model-settings").addEventListener("click", open);
  $("switch-model").addEventListener("click", open);
  $("close-models").addEventListener("click", () => { if (discard()) modal.close(); });
  modal.addEventListener("cancel", event => { if (!discard()) event.preventDefault(); });
  modal.addEventListener("close", () => { $("model-key").value = ""; });
  $("add-model").addEventListener("click", () => {
    if (discard()) {
      choose({...data.template, model: ""});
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

function showLogin() {
  const dialog = $("login-dialog"), password = $("login-password"), repeat = $("repeat-password");
  const submit = $("login-submit"), toggle = $("switch-login");
  let register = false;
  function failed(message) {
    text("login-error", message);
    $("login-error").hidden = false;
  }
  dialog.oncancel = event => event.preventDefault();
  toggle.onclick = () => {
    register = !register;
    $("login-error").hidden = true;
    $("signup-fields").hidden = !register;
    password.value = repeat.value = "";
    password.autocomplete = register ? "new-password" : "current-password";
    password.minLength = register ? 12 : 1;
    repeat.required = register;
    text("login-title", register ? "创建账号" : "登录 Harness Studio");
    text("login-submit", register ? "注册并登录" : "登录");
    text("switch-login", register ? "已有账号？登录" : "没有账号？注册");
    $("login-name").focus();
  };
  $("login-form").onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    if (register && repeat.value !== password.value) return failed("两次输入的密码不一致。");
    submit.disabled = toggle.disabled = true;
    $("login-error").hidden = true;
    try {
      await api(register ? "/api/register" : "/api/login",
        {username: $("login-name").value.trim(), password: password.value});
      password.value = repeat.value = "";
      location.replace("/");
    } catch (e) {
      const messages = {invalid_login: "用户名或密码不正确。", username_taken: "用户名已被使用。",
        invalid_username: "请使用字母、数字、点、下划线或短横线。", invalid_password: "请输入 12 至 256 位密码。",
        login_rate_limited: "尝试次数过多，请稍后再试。"};
      failed(messages[e.message] || "暂时无法连接账号服务，请稍后重试。");
      submit.disabled = toggle.disabled = false;
    }
  };
  dialog.showModal();
}

function bindAccount(username) {
  $("account-bar").hidden = false;
  text("account-name", username);
  $("logout").onclick = async () => {
    if (hasDraft() && !window.confirm("退出后未发送的草稿将丢失，确定退出吗？")) return;
    try {
      await api("/api/logout", {});
      location.replace("/");
    } catch { error("退出登录失败，请重试。"); }
  };
}
