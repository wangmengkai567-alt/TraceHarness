"use strict";

function bindWorkspaces({workspace_root: root, home, drives, workspaces}) {
  const dialog = $("workspace-picker"), menu = $("workspace-menu");
  const path = $("picker-path"), name = $("picker-name"), folders = $("picker-folders");
  const separator = root.includes("\\") ? "\\" : "/";
  const title = value => value.split(separator).at(-1) || value;
  const child = (parent, leaf) => parent + (parent.endsWith(separator) ? "" : separator) + leaf;
  const errors = {
    invalid_workspace_name: "请输入有效的文件夹名称，不能包含路径分隔符、保留名或末尾的点。",
    workspace_name_taken: "名称已存在，请换一个名称，或从工作空间中选择已有目录。",
    workspace_create_failed: "无法创建工作空间，请检查目录权限和名称。",
    workspace_root_unavailable: "工作空间根目录不能是链接。",
    invalid_workspace_path: "请输入工作空间的绝对路径。",
    workspace_must_exist: "找不到该文件夹，请检查路径或重新选择。",
    workspace_read_failed: "无法读取该文件夹，请检查访问权限。",
    workspace_private_directory: "只能访问当前账号的工作空间。",
    session_compacting: "正在压缩会话，请稍后再试。"
  };
  let recent = workspaces, creating = false, busy = false, browseVersion = 0;
  function feedback(message = "") {
    if (!dialog.open && !$("chat-settings").open) return error(message);
    const target = dialog.open ? $("picker-error") : $("workspace-error");
    target.hidden = !message;
    target.textContent = message;
  }
  function button(label, className, action) {
    const item = node("button", className, label);
    item.type = "button";
    item.addEventListener("click", action);
    return item;
  }
  function render(current) {
    const isDefault = workspaceKey(current) === workspaceKey(defaultWorkspace);
    text("workspace-name", title(current));
    text("workspace-path", current);
    text("workspace-badge", title(current));
    $("workspace-badge").hidden = isDefault;
    $("open-settings").title = "对话选项 · " + current;
    const list = $("workspace-list");
    list.replaceChildren();
    const seen = new Set([workspaceKey(current)]);
    for (const value of [defaultWorkspace, ...recent.slice(0, 10)]) {
      if (seen.has(workspaceKey(value))) continue;
      seen.add(workspaceKey(value));
      const row = button("", "workspace-info", () => choose(value));
      row.append(node("strong", "", title(value) + (value === defaultWorkspace ? " · 默认" : "")),
        node("small", "", value));
      list.append(row);
    }
    if (!list.childElementCount) list.append(node("p", "muted", "选择或新建后，可在这里切换最近使用的工作空间。"));
    menu.open = false;
  }
  async function choose(value, newChat = false) {
    if (busy || posting) return;
    if (newChat && !canReplaceDraft()) return;
    if (!newChat && workspaceInputs().length && (creating || workspaceKey(value) !== workspaceKey($("workspace").value))
        && !window.confirm("切换将清除旧工作空间的文件相对路径，保留草稿和本地附件。继续吗？")) return;
    busy = true;
    $("sidebar").inert = true;
    $("chat-settings").inert = true;
    $("picker-form").inert = true;
    feedback();
    try {
      const result = creating ? await api("/api/workspaces/create", {name: value})
        : await api("/api/workspaces/select", {path: value});
      const next = result.path;
      recent = [next, ...recent.filter(item => workspaceKey(item) !== workspaceKey(next))];
      if (dialog.open) dialog.close();
      feedback();
      if (newChat) clearDraft();
      if (newChat || workspaceKey(next) !== workspaceKey($("workspace").value)) {
        setWorkspace(next);
        $("workspace").dispatchEvent(new Event("input"));
      }
      sidebar.update(recent);
      sidebar.closeDrawer();
      if (!$("chat-settings").open) $("task").focus();
    } catch (e) {
      feedback(errors[e.message] || "工作空间操作失败，请检查服务状态。");
    } finally {
      busy = false;
      $("sidebar").inert = false;
      $("chat-settings").inert = false;
      $("picker-form").inert = false;
    }
  }
  async function browse(value) {
    const version = ++browseVersion;
    feedback();
    path.value = value;
    folders.replaceChildren();
    $("picker-up").disabled = true;
    text("picker-hint", "正在读取目录…");
    try {
      const data = await api("/api/workspaces/browse", {path: value});
      if (version !== browseVersion) return;
      path.value = data.path;
      path.scrollLeft = path.scrollWidth;
      $("picker-up").disabled = data.parent === data.path;
      $("picker-up").onclick = () => browse(data.parent);
      for (const folder of data.folders) {
        const row = button("", "picker-folder", () => browse(child(data.path, folder)));
        const icon = $("workspace-icon").cloneNode(true);
        icon.removeAttribute("id");
        row.append(icon, node("span", "", folder));
        folders.append(row);
      }
      folders.scrollTop = 0;
      text("picker-hint", data.truncated ? "仅显示 500 个子文件夹，可直接输入完整路径。" :
        data.folders.length ? "点击子文件夹进入，或选择当前目录。" : "当前目录下没有子文件夹。");
    } catch (e) {
      if (version !== browseVersion) return;
      text("picker-hint", "");
      feedback(value === root && e.message === "workspace_must_exist" ? "还没有工作空间。请先返回对话选项，点击「新建工作空间」。" :
        errors[e.message] || "无法浏览目录，请检查服务状态。");
    }
  }
  function preview() {
    text("picker-destination", child(root, name.value.trim() || "工作空间名称"));
  }
  function open(create) {
    creating = create;
    menu.open = false;
    $("picker-create").hidden = name.disabled = !create;
    $("picker-browse").hidden = path.disabled = create;
    text("picker-title", create ? "新建工作空间" : "选择已有文件夹");
    text("picker-confirm", create ? "创建并使用" : "选择此文件夹");
    name.value = "";
    preview();
    dialog.showModal();
    feedback();
    if (!create) browse($("workspace").value);
    (create ? name : path).focus();
  }
  const shortcuts = new Map([[home, "主目录"], [defaultWorkspace, "默认目录"], [root, "我的工作空间"],
    ...drives.map(drive => [drive, drive])]);
  for (const [value, label] of shortcuts) {
    const shortcut = button(label, "quiet-button", () => browse(value));
    shortcut.title = value;
    $("picker-shortcuts").append(shortcut);
  }
  $("browse-workspace").addEventListener("click", () => open(false));
  $("create-workspace").addEventListener("click", () => open(true));
  $("picker-cancel").addEventListener("click", () => dialog.close());
  for (const modal of [dialog, $("chat-settings")]) {
    modal.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  }
  dialog.addEventListener("close", () => { browseVersion++; creating = false; });
  $("chat-settings").addEventListener("close", () => { menu.open = false; });
  name.addEventListener("input", () => { feedback(); preview(); });
  path.addEventListener("input", () => {
    browseVersion++;
    feedback();
    folders.replaceChildren();
    $("picker-up").disabled = true;
    text("picker-hint", "按 Enter 浏览输入的目录。");
  });
  path.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      browse(path.value.trim());
    }
  });
  $("picker-go").addEventListener("click", () => browse(path.value.trim()));
  $("picker-form").addEventListener("submit", event => {
    event.preventDefault();
    choose((creating ? name : path).value.trim());
  });
  function sync(paths) {
    if (pretty(paths) === pretty(recent)) return;
    recent = paths;
    render($("workspace").value);
  }
  return {initial: recent[0] || defaultWorkspace, render, sync, open, choose};
}
