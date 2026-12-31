"use strict";

function bindSidebar() {
  const panel = $("sidebar"), groups = $("thread-groups"), search = $("thread-search");
  const narrow = window.matchMedia("(max-width: 980px)");
  const collapsed = new Set(), threads = new Map();
  const dialog = $("thread-dialog");
  let paths = [], titles = {}, listKey, editing, activePath;
  function visibility(open) {
    panel.hidden = !open;
    document.body.classList.toggle("sidebar-open", open);
    $("toggle-sidebar").setAttribute("aria-expanded", String(open));
  }
  function closeDrawer() {
    if (narrow.matches) visibility(false);
  }
  visibility(!narrow.matches);
  narrow.addEventListener("change", () => visibility(!narrow.matches));
  $("toggle-sidebar").onclick = () => visibility(panel.hidden);
  $("sidebar-shade").onclick = closeDrawer;
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !document.querySelector("dialog[open]") && !search.value) closeDrawer();
  });
  $("add-workspace").onclick = () => $("add-space-dialog").showModal();
  $("cancel-space").onclick = () => $("add-space-dialog").close();
  for (const action of ["browse", "create"]) {
    $("side-" + action).onclick = () => {
      $("add-space-dialog").close();
      workspacePicker.open(action === "create");
    };
  }
  function button(label, style, title, action) {
    const element = node("button", style, label);
    element.type = "button";
    element.title = title;
    element.setAttribute("aria-label", title);
    element.onclick = action;
    return element;
  }
  function openThread(thread) {
    closeDrawer();
    const target = thread.latest.run_id;
    navigate("studio", target);
    if (selected !== target || currentPage !== "studio") return;
    setTab("answer");
    if (snapshot?.run_id === target) scrollToTurn(target);
  }
  function manage(thread) {
    editing = thread;
    $("thread-name").value = thread.title.slice(0, 100);
    text("thread-note", thread.rows.length + " 次运行 · " + thread.latest.workspace);
    $("thread-error").hidden = true;
    $("delete-thread").disabled = thread.rows.some(row => activeStatuses.has(row.status));
    dialog.showModal();
    $("thread-name").select();
  }
  $("cancel-thread").onclick = () => dialog.close();
  $("delete-thread").onclick = () => {
    dialog.close();
    confirmDelete(editing.rows.map(row => row.run_id), editing.id);
  };
  $("thread-form").onsubmit = async event => {
    event.preventDefault();
    const title = $("thread-name").value.trim();
    if (!title) return $("thread-name").focus();
    $("thread-form").inert = true;
    try {
      await api("/api/sessions/" + editing.id + "/rename", {title});
      historyGeneration++;
      update(paths, {...titles, [editing.id]: title});
      dialog.close();
    } catch {
      text("thread-error", "保存失败，请核对对话是否仍然存在。");
      $("thread-error").hidden = false;
    } finally { $("thread-form").inert = false; }
  };

  function update(workspaces = paths, names = titles) {
    paths = workspaces;
    titles = names;
    const current = workspaceKey($("workspace").value);
    const query = search.value.trim().toLowerCase();
    const key = pretty([paths, titles, runs, current, selected, query]);
    if (key === listKey) return;
    listKey = key;
    if (activePath !== current) collapsed.delete(current);
    activePath = current;
    const projects = new Map();
    function project(path) {
      const id = workspaceKey(path);
      if (!projects.has(id)) projects.set(id, {path, items: []});
      return projects.get(id);
    }
    for (const path of [defaultWorkspace, ...paths, $("workspace").value]) project(path);
    threads.clear();
    for (const row of runs) {
      if (!row.session_id || !row.workspace) continue;
      const id = row.session_id;
      if (!threads.has(id)) {
        const thread = {id, rows: [], latest: row};
        threads.set(id, thread);
        project(row.workspace).items.push(thread);
      }
      const thread = threads.get(id);
      thread.rows.push(row);
      thread.title = titles[id] || row.task.trim().split("\n")[0] || "未命名对话";
    }
    const filter = $("history-workspace"), previous = filter.value;
    filter.replaceChildren(new Option("全部工作空间", ""));
    const allPaths = new Map([...projects].map(([id, item]) => [id, item.path]));
    for (const row of runs) {
      if (row.workspace) allPaths.set(workspaceKey(row.workspace), row.workspace);
    }
    const labels = new Map();
    for (const path of allPaths.values()) {
      const label = path.split(/[\\/]/).at(-1) || path;
      labels.set(label, (labels.get(label) || 0) + 1);
    }
    for (const [id, path] of allPaths) {
      const folder = path.split(/[\\/]/).at(-1) || path;
      filter.add(new Option(labels.get(folder) > 1 ? path : folder, id));
    }
    groups.replaceChildren();
    for (const [id, {path, items}] of projects) {
      const folder = path.split(/[\\/]/).at(-1) || path;
      const label = labels.get(folder) > 1 ? path : folder;
      const matching = items.filter(thread => !query || thread.title.toLowerCase().includes(query)
        || thread.rows.some(row => row.task.toLowerCase().includes(query)));
      if (query && !matching.length) continue;
      const block = node("section", "project");
      const header = node("div", "project-header");
      const list = node("div", "thread-list");
      const toggle = button("", "project-toggle", path, () => {
        list.hidden = !list.hidden;
        toggle.setAttribute("aria-expanded", String(!list.hidden));
        if (list.hidden) collapsed.add(id); else collapsed.delete(id);
      });
      const icon = $("workspace-icon").cloneNode(true);
      icon.removeAttribute("id");
      toggle.append(icon, node("span", "", label));
      block.dataset.current = String(id === current);
      list.hidden = !query && collapsed.has(id);
      toggle.setAttribute("aria-expanded", String(!list.hidden));
      header.append(toggle, button("＋", "project-new", "在 " + label + " 新建对话", () => workspacePicker.choose(path, true)));
      for (const thread of matching) {
        const row = node("div", "thread-row");
        const currentThread = thread.rows.some(item => item.run_id === selected);
        const entry = button("", "thread-link", thread.title, () => openThread(thread));
        entry.setAttribute("aria-current", String(currentThread));
        const last = thread.latest;
        const today = new Date(last.started_at).toDateString() === new Date().toDateString();
        const when = dateText(last.started_at, today);
        entry.append(node("span", "", thread.title), node("small", "", activeStatuses.has(last.status) ?
          statuses[last.status] : today ? when.slice(0, 5) : when.split(" ")[0]));
        row.append(entry, button("···", "thread-options", "管理对话 " + thread.title, () => manage(thread)));
        list.append(row);
      }
      if (!matching.length) list.append(node("p", "muted", "暂无对话"));
      block.append(header, list);
      groups.append(block);
    }
    if (allPaths.has(previous)) filter.value = previous;
    if (!groups.childElementCount) groups.append(node("p", "empty-note", "没有匹配的对话"));
  }
  search.oninput = () => update();

  const prior = $("prior-turns");
  let visibleSession, loadedKey, requestNumber = 0, anchor;
  function scrollToTurn(id) {
    if (currentPage !== "studio" || activeTab !== "answer") return;
    const target = id === selected ? $("result-header") : document.getElementById("turn-" + id);
    target?.scrollIntoView({block: "start"});
  }
  function openDetails(run, tab) {
    if (posting) return;
    if (run !== selected) select(run);
    setTab(tab, true);
  }
  function backToChat() {
    const latest = threads.get(snapshot?.metadata?.session_id || resumeId)?.latest.run_id;
    if (!latest || latest === selected) return false;
    anchor = selected;
    select(latest);
    return true;
  }
  function restore(run, page) {
    const row = runs.find(item => item.run_id === run);
    const latest = threads.get(row?.session_id)?.latest.run_id;
    if (page === "studio" && latest && latest !== run) {
      anchor = run;
      return select(latest, page);
    }
    return select(run, page);
  }
  function turnView(turn) {
    const article = node("article", "past-turn");
    article.id = "turn-" + turn.run_id;
    const question = node("div", "past-question", turn.task);
    for (const file of turn.uploaded_files) question.append(node("small", "", file));
    const bar = node("div", "answer-toolbar");
    const signature = $("answer-toolbar").querySelector(".signature").cloneNode(true);
    const subtitle = signature.querySelector("span");
    subtitle.removeAttribute("id");
    subtitle.textContent = [turn.model, dateText(turn.started_at)].filter(Boolean).join(" · ");
    const actions = node("div", "actions");
    const detail = (label, tab) => button(label, "quiet-button", label, () => openDetails(turn.run_id, tab));
    if (turn.answer) {
      const copy = button("复制", "quiet-button", "复制此前回答", async () => {
        try { await navigator.clipboard.writeText(turn.answer); copy.textContent = "已复制"; }
        catch { copy.textContent = "复制失败"; }
        setTimeout(() => { copy.textContent = "复制"; }, 1600);
      });
      actions.append(copy);
    }
    if (turn.tool_calls) actions.append(detail("工具 " + turn.tool_calls, "tools"));
    if (turn.files) actions.append(detail("文件 " + turn.files, "files"));
    actions.append(detail("运行详情", "review"));
    bar.append(signature, actions);
    const answer = node("div");
    renderMarkdown(answer, turn.answer || reasons[turn.reason] || statuses[turn.status] || "运行已中断");
    article.append(question, bar, answer);
    return article;
  }
  function reset(next, previous) {
    requestNumber++;
    loadedKey = null;
    if (!next || next !== visibleSession) prior.replaceChildren();
    if (next && previous?.metadata?.session_id === next) {
      const {metadata, result, status, run_id, artifacts} = previous;
      prior.append(turnView({run_id, status, task: metadata.task, model: metadata.config?.model,
        started_at: metadata.started_at, uploaded_files: metadata.uploaded_files || [],
        answer: result?.answer, reason: result?.reason, files: artifacts.length, tool_calls: result?.tool_calls}));
    }
    visibleSession = next;
  }
  async function show(value) {
    const id = value.metadata?.session_id;
    if (!id || value.run_id !== selected || activeTab !== "answer") return;
    const key = pretty([id, selected, threads.get(id)?.rows.map(row => row.run_id)]);
    if (loadedKey === key) return;
    const first = !loadedKey;
    loadedKey = key;
    visibleSession = id;
    const version = ++requestNumber;
    try {
      const {turns} = await api("/api/sessions/" + id + "/messages");
      if (version !== requestNumber) return;
      const index = turns.findIndex(turn => turn.run_id === selected);
      if (index < 0) throw Error("run_not_found");
      prior.replaceChildren(...turns.slice(0, index).map(turnView));
      if (first && (index || anchor)) scrollToTurn(anchor || selected);
      anchor = null;
    } catch {
      if (version !== requestNumber) return;
      const retry = button("重新加载此前问答", "text-button", "重新加载此前问答", () => {
        loadedKey = null;
        show(value);
      });
      prior.replaceChildren(retry);
    }
  }
  return {update, closeDrawer, reset, show, restore, backToChat};
}
