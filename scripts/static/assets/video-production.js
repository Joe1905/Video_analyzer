(() => {
  "use strict";
  const base = "/api/video-production";
  const libtvHome = "https://www.libtv.com/";
  const $ = id => document.getElementById(id);
  const fields = {timing:"时间", visual:"画面与动作", dialogue:"对白与字幕", prompt:"生成提示词"};
  const statuses = {queued:"排队", confirmed:"已确认，等待提交", running:"进行中", checking:"正在回查", submitting:"正在提交", succeeded:"已完成",
    query_error:"可续查", failed:"失败", unknown:"待核对原提交", connected:"授权有效", expired:"授权过期",
    not_logged_in:"未登录", unconnected:"未连接", scope_limited:"权限受限", unavailable:"服务不可用",
    personal_connected:"个人空间已登录", mock:"模拟账号"};
  let app, project, shots = [], assets = [], jobs = [], plan, shotId, dirty = false, loading = false;
  let selection = 0, polling = false, switching = false;
  let storyDirty = false, navigation = 0, navigationHash = "";
  let assetFolder = "", uploadTarget = "", uploadFilesSelected = [];
  let view = "library", activeShot = "", stageChoice = "";
  let batches = [], activeBatch;
  let happywanTarget, happywanEdit, happywanVideo = "", happywanRefs = [];
  let mediaTrigger, resultPreview;
  let studioRefs = [], studioDraft, studioEpoch = 0;
  let platformDirectory = [], platformFocus = "libtv";
  let libtvAuthorizationSlot;
  let accountAuthorization;
  const platformHash = /^#(libtv|jimeng|vidu)-accounts$/;
  const accountForward = "ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:44003:127.0.0.1:4003 openclaw@192.168.1.254";
  const folderBatch = new Map();
  const generationDrafts = new Map();
  let activeCollection, collectionJobs = [], transferEntry, collectionLoad = 0, suggestedRefs;
  let generationPreviewTimer, generationPreviewSequence = 0, productBoardId;
  let requests = new AbortController();
  const selectionKey = "video-production.selection-change";
  const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
    value => value.toString(16).padStart(2, "0")).join("");
  const iconPaths = {
    film:"M4 5h16v14H4zM8 5v14m8-14v14M4 10h4m8 0h4M4 14h4m8 0h4",
    menu:"M5 7h14M5 12h14M5 17h14",
    library:"M4 5h6v6H4zm10 0h6v6h-6zM4 14h6v5H4zm10 0h6v5h-6z",
    folder:"M3 7h7l2 2h9v10H3z",
    play:"m9 6 10 6-10 6z",
    generate:"M13 6H4v12h9zm0 4 6-3v10l-6-3m5-10h4m-2-2v4",
    copy:"M8 8h12v12H8zM16 8V4H4v12h4",
    download:"M12 4v11m-4-4 4 4 4-4M4 15v5h16v-5",
    wand:"m4 19 11-11 3 3L7 22zm8-8 3 3m4-12v4m-2-2h4M7 4v4M5 6h4m12 9v4m-2-2h4",
    plus:"M12 5v14M5 12h14",
    close:"m6 6 12 12M18 6 6 18",
    upload:"M12 15V4m-4 4 4-4 4 4M4 15v4h16v-4",
    refresh:"M19 9a7 7 0 0 0-12-3L4 9m0-5v5h5m-4 6a7 7 0 0 0 12 3l3-3m0 5v-5h-5",
    chevron:"m6 9 6 6 6-6",
    history:"M4 12a8 8 0 1 1 2.5 5.8M4 6v6h6m2-5v5l3 2",
    dots:"M4 12h1m6.5 0h1m6.5 0h1",
    link:"M10 13a3.5 3.5 0 0 0 5 0l3-3a3.5 3.5 0 0 0-5-5l-1.5 1.5m2.5 4.5a3.5 3.5 0 0 0-5 0l-3 3a3.5 3.5 0 0 0 5 5l1.5-1.5",
    pencil:"m14 5 5 5M4 20l1.2-5.2L16.5 3.5a1.4 1.4 0 0 1 2 0l2 2a1.4 1.4 0 0 1 0 2L9.2 18.8z",
    trash:"M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v6m4-6v6",
  };

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const path = document.createElementNS(svg.namespaceURI, "path");
    svg.setAttribute("class", "icon");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    path.setAttribute("d", iconPaths[name]);
    svg.append(path);
    return svg;
  }
  document.querySelectorAll("[data-icon]").forEach(mark => {
    if (mark.classList.contains("studio-mark")) mark.append(icon(mark.dataset.icon));
    else mark.replaceWith(icon(mark.dataset.icon));
  });
  function button(text, listener) {
    const element = node("button", text);
    element.type = "button";
    element.onclick = () => run(listener, element);
    return element;
  }
  function options(element, values, selected) {
    element.replaceChildren(...values.map(value => {
      const [key, label] = Array.isArray(value) ? value : [value, value];
      return new Option(label, key, false, String(key) === String(selected));
    }));
  }
  function message(text = "", error = false) {
    $("notice").hidden = !text;
    $("notice").textContent = text;
    $("notice").dataset.error = String(error);
  }
  async function api(path, body, raw = false) {
    const headers = {};
    if (app?.context) headers["X-Workbench-Context"] = app.context;
    if (body !== undefined) headers["Content-Type"] = raw ? "application/octet-stream" : "application/json";
    const response = await fetch(base + path, {headers, signal:requests.signal,
      method:body === undefined ? "GET" : "POST", body:body === undefined || raw ? body : JSON.stringify(body)});
    const value = await response.json();
    if (!response.ok) {
      const error = new Error(value.error || "请求失败");
      error.status = response.status;
      error.happywanReview = value.happywan_review;
      throw error;
    }
    return value;
  }
  const subtitleEditor = window.createProductionSubtitles($("player"), api, preference => {
    if (!resultPreview) return;
    resultPreview.preference = preference;
    syncResultVideo(resultPreview);
  }, output => {
    if (resultPreview && output) applySubtitleOutput(resultPreview, output);
  });
  async function run(work, control) {
    if (control) control.disabled = true;
    message();
    try { await work(); }
    catch (error) {
      if (switching || error.name === "AbortError") return;
      message(error.message, true);
      const open = document.querySelector("dialog[open]");
      if (open) {
        open.querySelector(".dialog-error")?.remove();
        const warning = node("p", error.message, "notice dialog-error");
        warning.role = "alert";
        open.prepend(warning);
      }
    } finally { if (control) control.disabled = false; }
  }
  function onForm(id, handler) {
    $(id).onsubmit = event => {
      event.preventDefault();
      run(handler, event.submitter);
    };
  }
  function openDialog(id) {
    $(id).querySelector(".dialog-error")?.remove();
    $(id).showModal();
  }
  function checkbox(text, value, checked = false) {
    const label = node("label", undefined, "check");
    const input = node("input");
    input.type = "checkbox";
    input.value = value;
    input.checked = checked;
    label.append(input, document.createTextNode(text));
    return label;
  }
  function selected(id) {
    return [...$(id).querySelectorAll("input:checked")].map(input => input.value);
  }
  function canLeave() {
    return !(dirty || storyDirty) || window.confirm("当前有未保存的文案编辑，确定放弃？");
  }
  const panes = {library:"assets", story:"story-view", render:"render-view", platforms:"platform-view"};
  const navigationLinks = [...$("workbench-navigation").querySelectorAll("[data-view]")];
  function highlighted() {
    for (const link of navigationLinks) {
      if (link.dataset.view === view) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    for (const action of $("projects").querySelectorAll("[data-project]")) {
      action.setAttribute("aria-current", String(view === "render" && !activeCollection && action.dataset.project === project?.id));
    }
  }
  function viewHash(next) {
    if (next === "render") return activeCollection ? "#collection=" + activeCollection.id
      : project ? "#project=" + project.id : "#video";
    if (next === "story") return project ? "#script=" + project.id : "#script";
    return next === "platforms" ? "#platform-accounts" : "#assets";
  }
  function showView(next, scroll = false, record = true) {
    ++navigation;
    view = next;
    for (const [key, id] of Object.entries(panes)) $(id).hidden = next !== key;
    if (record && location.hash !== viewHash(next)) history.pushState(null, "", viewHash(next));
    navigationHash = location.hash;
    highlighted();
    if (view === "story") drawStage();
    else clearStage();
    if (view === "platforms") {
      if (platformDirectory.length) drawPlatformStatus();
      else run(loadPlatformStatus);
    }
    if (scroll) window.scrollTo(0, 0);
  }
  async function openProjectView(id, next, record = true) {
    const operation = ++navigation;
    const changingProject = project?.id !== id;
    if (changingProject && (!canLeave() || !canLeaveProduction())) return false;
    if (changingProject) await loadProject(id, () => navigation === operation);
    if (operation !== navigation || project?.id !== id) return false;
    if (next === "render") useProjectGeneration();
    showView(next, true, record);
    return true;
  }
  async function openStory(record = true) {
    const id = project?.id || app.projects[0]?.id;
    if (id) return openProjectView(id, "story", record);
    showView("story", true, record);
    return true;
  }
  async function restoreNavigation(force = false) {
    const requested = location.hash;
    if (!app || !force && requested === navigationHash) return;
    const previous = navigationHash;
    navigationHash = requested;
    const modal = document.querySelector("dialog[open]");
    if (modal && (modal.id !== "media-dialog" || !subtitleEditor.canClose())) {
      navigationHash = previous;
      history.replaceState(null, "", location.pathname + location.search + previous);
      return;
    }
    if (modal) closePreview();
    let opened = true;
    const match = /^#(project|script|collection)=([a-f0-9]{32})$/.exec(requested);
    const known = match && (match[1] === "collection" ? app.collections : app.projects).some(item => item.id === match[2]);
    if (match?.[1] === "collection" && known) {
      if (activeCollection?.id === match[2]) showView("render", true, false);
      else await loadCollection(match[2], false);
    } else if (known) {
      opened = await openProjectView(match[2], match[1] === "script" ? "story" : "render", false);
    } else if (platformHash.test(requested) || requested === "#platform-accounts") {
      platformFocus = platformHash.exec(requested)?.[1] || platformFocus;
      showView("platforms", true, false);
    } else if (requested === "#script" || match?.[1] === "script") {
      opened = await openStory(false);
    } else if (requested === "#video" || match) {
      const first = project?.id || app.projects[0]?.id;
      if (first) opened = await openProjectView(first, "render", false);
      else {
        useProjectGeneration();
        showView("render", true, false);
      }
    } else showView("library", true, false);
    if ((!opened || match && !known) && location.hash === requested && navigationHash === requested) {
      navigationHash = opened ? viewHash(view) : previous;
      history.replaceState(null, "", location.pathname + location.search + navigationHash);
    }
  }
  navigationLinks.forEach(control => {
    control.onclick = event => {
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (control.dataset.view === "story") run(() => openStory());
      else showView(control.dataset.view, true);
    };
  });
  for (const event of ["popstate", "hashchange"]) addEventListener(event, () => {
    if (app && location.hash !== navigationHash) run(() => restoreNavigation());
  });
  addEventListener("beforeunload", event => {
    if (switching || !(dirty || storyDirty || productionChanged())) return;
    event.preventDefault();
    event.returnValue = "";
  });
  $("story-project").onchange = () => run(async () => {
    if (!await openProjectView($("story-project").value, "story")) drawStoryProjects();
  });
  for (const event of ["input", "change"]) $("happywan-form").addEventListener(event, ({target}) => {
    if (!["happywan-consent", "happywan-vision", "happywan-ai"].includes(target.id)) storyDirty = true;
  });
  async function start() {
    try {
      app = await api("/bootstrap");
    } catch (error) {
      if (error.status !== 401) throw error;
      const auth = await api("/auth");
      $("signin").hidden = false;
      $("signin-link").hidden = !auth.oauth;
      if (auth.selection) {
        $("signin-note").textContent = "选择飞书人员进入对应工作区。团队真实账号在生成时可选。";
        await loadPeople("signin-people");
      } else {
        $("signin-note").textContent = auth.oauth ? "使用飞书账号进入工作台。" : "当前地址未开放内网人员选择。";
      }
      return;
    }
    $("signin").hidden = true;
    $("workspace").hidden = false;
    $("identity").textContent = app.name;
    $("switch-person").hidden = !app.selection;
    $("logout").hidden = false;
    $("live-state").textContent = app.accounts.length ? "平台制作" : "暂无可制作账号";
    $("rewrite-mode").textContent = app.text_live ? "选择记录要求或对当前镜头发起一次 DeepSeek 改写。"
      : "把重制要求写入本镜头提示词。";
    $("rewrite-real-options").hidden = !app.text_live;
    options($("asset-visibility"), Object.entries(app.visibility));
    chooseAssetFolder(app.default_asset_product);
    options($("platform"), Object.entries(app.platforms).map(([key, value]) => [key, value.label]), app.live ? "jimeng" : "libtv");
    options($("ratio"), app.ratios, "9:16");
    showView("library", false, false);
    applyGenerationSettings(app.generation_defaults?.video);
    const initialNavigation = navigation;
    drawProjects();
    await Promise.all([refreshAssets(), loadPlatformStatus()]);
    if (navigation === initialNavigation && location.hash) await restoreNavigation(true);
  }
  async function loadPeople(container) {
    const people = await api("/directory");
    $(container).replaceChildren(...people.map(person => {
      const action = button(person.name, () => selectPerson(person.id));
      const avatar = node("img");
      avatar.alt = "";
      avatar.src = person.avatarUrl;
      action.prepend(avatar);
      return action;
    }));
  }
  function clearWorkspace() {
    switching = true;
    ++selection;
    cancelAccountAuthorization();
    requests.abort();
    $("workspace").hidden = true;
    $("project-search").value = "";
    $("edit-project-form").reset();
    manageTarget = undefined;
    $("identity").textContent = "";
    for (const id of ["projects", "shots", "shot-edit", "asset-list", "asset-folders", "asset-location", "asset-actions-name",
      "asset-actions-content", "reference-list", "jobs", "comparison",
      "project-title", "brief", "rules", "plan-summary", "plan-prompts", "happywan-results", "happywan-refs",
      "happywan-video", "happywan-saved-drafts", "libtv-authorization-note", "libtv-team"]) $(id).replaceChildren();
    closePreview();
    document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
    $("happywan-form").reset();
    $("happywan-revision-form").reset();
    happywanTarget = undefined;
    $("create-form").reset();
    $("source-form").reset();
    $("rewrite-form").reset();
    $("vidu-studio-form").reset();
    studioRefs = [];
    invalidateStudio();
    $("asset-upload").reset();
    uploadFilesSelected = [];
    batches = [];
    activeBatch = undefined;
    folderBatch.clear();
    generationDrafts.clear();
    activeCollection = transferEntry = undefined;
    collectionJobs = [];
    ++collectionLoad;
    clearTimeout(generationPreviewTimer);
    ++generationPreviewSequence;
    productBoardId = undefined;
    platformDirectory = [];
    libtvAuthorizationSlot = undefined;
    platformFocus = "libtv";
    for (const id of ["platform-at-a-glance", "platform-summary", "platform-accounts"]) $(id).replaceChildren();
    $("platform-details").hidden = true;
    drawUploadBatch();
    clearStage();
    app = project = plan = undefined;
    storyDirty = false;
    ++navigation;
    shots = assets = jobs = [];
    activeShot = stageChoice = "";
    happywanVideo = "";
    happywanRefs = [];
    $("editor").hidden = $("render-layout").hidden = true;
    $("story-empty").hidden = $("render-empty").hidden = false;
  }
  async function selectPerson(id) {
    if (switching || !canLeave() || !canLeaveProduction()) return;
    const destination = app ? workspaceLocation() : location.pathname + location.search + location.hash;
    clearWorkspace();
    try {
      const response = await fetch(base + "/select", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({id})});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "人员选择失败");
      localStorage.setItem(selectionKey, String(Date.now()));
      history.replaceState(null, "", destination);
      location.reload();
    } catch (error) {
      requests = new AbortController();
      switching = false;
      await start();
      throw error;
    }
  }
  addEventListener("storage", event => {
    if (event.key !== selectionKey || switching) return;
    history.replaceState(null, "", workspaceLocation());
    clearWorkspace();
    location.reload();
  });
  function workspaceLocation() {
    const hash = location.hash;
    if (platformHash.test(hash) || ["#platform-accounts", "#script", "#video", "#assets"].includes(hash)) return "/video-production" + hash;
    return "/video-production" + (view === "story" ? "#script" : view === "platforms" ? "#platform-accounts" : "");
  }
  function drawStoryProjects() {
    $("story-project-context").hidden = !app.projects.length;
    options($("story-project"), [["", "选择文案所属项目"], ...app.projects.map(item => [item.id, item.title])], project?.id || "");
    $("story-project").options[0].disabled = true;
  }
  function drawProjects() {
    const focusedProject = document.activeElement?.dataset.project;
    const search = $("project-search").value.trim().toLocaleLowerCase();
    const matches = app.projects.filter(item => item.title.toLocaleLowerCase().includes(search));
    $("projects").replaceChildren(...matches.map(item => {
      const action = button("", () => openProjectView(item.id, "render"));
      action.append(icon("folder"), node("span", item.title));
      action.className = "project-button";
      action.title = item.title;
      action.dataset.project = item.id;
      return action;
    }));
    if (!app.projects.length) $("projects").append(node("p", "暂无项目", "muted"));
    else if (!matches.length) $("projects").append(node("p", "没有匹配的项目", "muted"));
    for (const id of ["edit-project", "delete-project"]) {
      $(id).hidden = $(id).disabled = !project;
    }
    drawStoryProjects();
    highlighted();
    if (focusedProject) $("projects").querySelector(`[data-project="${focusedProject}"]`)?.focus({preventScroll:true});
  }
  $("project-search").oninput = drawProjects;
  function setProjectList(open) {
    $("project-toggle").closest(".sidebar").classList.toggle("is-open", open);
    $("project-toggle").setAttribute("aria-expanded", String(open));
    $("project-toggle").setAttribute("aria-label", open ? "收起项目" : "展开项目");
  }
  $("project-toggle").onclick = () => setProjectList($("project-toggle").getAttribute("aria-expanded") !== "true");
  async function loadProject(id, current = () => true) {
    const operation = ++selection;
    loading = true;
    try {
      const endpoint = "/projects/" + id;
      const [detail, list, draft] = await Promise.all([api(endpoint), api(endpoint + "/jobs"), api(endpoint + "/production")]);
      if (operation !== selection || !current()) return;
      jobs = list;
      if (project?.id !== id || !generationDrafts.has(id)) generationDrafts.set(id, {...draft, refs:new Map()});
      showProject(detail);
      if (!activeCollection && !generationDraft().saved) initializeProduction();
      drawJobs();
    } catch (error) {
      if (operation === selection && current()) throw error;
    } finally { if (operation === selection) loading = false; }
  }
  async function refreshProjects(workspace) {
    const items = await api("/projects");
    if (app !== workspace) return;
    workspace.projects = items;
    drawProjects();
  }
  function clearProject() {
    ++selection;
    if (!activeCollection) {
      ++generationPreviewSequence;
      clearTimeout(generationPreviewTimer);
      closePreview();
      plan = undefined;
      $("jobs").replaceChildren();
    }
    project = undefined;
    shots = jobs = [];
    activeShot = stageChoice = "";
    dirty = loading = false;
    storyDirty = false;
    $("editor").hidden = true;
    $("story-empty").hidden = false;
    $("project-title").textContent = "";
    invalidateStudio();
    clearStage();
    drawProjects();
    updateRenderScope();
  }
  let manageTarget;
  function openManagement(dialog) {
    if (!project || !canLeave()) return;
    manageTarget = {workspace:app, id:project.id, updated:project.updated};
    if (dialog === "edit-project-dialog") {
      $("edit-project-title").value = project.title;
      $("edit-project-brief").value = project.brief;
    } else {
      $("delete-project-name").textContent = "将删除「" + project.title + "」。";
    }
    openDialog(dialog);
  }
  $("edit-project").onclick = () => openManagement("edit-project-dialog");
  $("delete-project").onclick = () => openManagement("delete-project-dialog");
  onForm("edit-project-form", async () => {
    const target = manageTarget;
    if (!target || target.workspace !== app || target.id !== project?.id) return;
    const detail = await api("/projects/" + target.id + "/edit", {updated:target.updated,
      title:$("edit-project-title").value, brief:$("edit-project-brief").value});
    if (target.workspace !== app) return;
    if (project?.id === target.id) showProject(detail);
    $("edit-project-dialog").close();
    await refreshProjects(target.workspace);
    message("项目资料已保存");
  });
  onForm("delete-project-form", async () => {
    const target = manageTarget;
    if (!target || target.workspace !== app || target.id !== project?.id) return;
    await api("/projects/" + target.id + "/delete", {updated:target.updated, confirm_permanent:true});
    if (target.workspace !== app) return;
    $("delete-project-dialog").close();
    const activeDeleted = project?.id === target.id;
    target.workspace.projects = target.workspace.projects.filter(item => item.id !== target.id);
    if (activeDeleted) clearProject();
    await refreshProjects(target.workspace);
    if (app !== target.workspace) return;
    if (activeDeleted && !project && target.workspace.projects.length) await loadProject(target.workspace.projects[0].id);
    if (app === target.workspace) {
      if (view === "render" || view === "story") {
        history.replaceState(null, "", viewHash(view));
        navigationHash = location.hash;
      }
      ($("projects").querySelector('[aria-current="true"]') || $("new-project")).focus();
      message("项目已删除");
    }
  });
  function showProject(detail) {
    const changedProject = project?.id !== detail.id;
    if (project?.id !== detail.id || project?.head !== detail.head || project?.source_hash !== detail.source_hash) invalidateStudio();
    if (changedProject) {
      if (!activeCollection) closePreview();
      if ($("happywan-edit-dialog").open) $("happywan-edit-dialog").close();
      activeShot = "";
      stageChoice = "";
      $("legacy-editor").open = false;
      $("happywan-form").reset();
      storyDirty = false;
      $("vidu-studio-form").reset();
      $("vidu-studio").open = false;
      studioRefs = [];
      if (!activeCollection) {
        $("batch-failure").checked = false;
        $("generation-batch-paste").value = "";
      }
      const saved = detail.versions[0].happywan;
      const inherited = !saved && app.generation_defaults?.script;
      $("script-default-source").hidden = !inherited;
      if (inherited) {
        $("script-default-source").textContent = "初始画幅、拍法和声音来自本工作区上次已接单的文案，可修改。";
        if (inherited.ratio) $("happywan-ratio").value = inherited.ratio;
        if (inherited.camera) $("happywan-camera").value = inherited.camera;
        if (inherited.sound_mode) $("happywan-sound").value = inherited.sound_mode;
      }
      $("happywan-topic").value = saved?.input.topic ?? detail.brief;
      $("happywan-source").checked = saved?.input.use_source ?? Boolean(detail.custom_source || detail.versions[0].shots.length);
      happywanVideo = saved?.input.reference || "";
      happywanRefs = [...(saved?.references ?? detail.assets)];
      if (saved) {
        $("happywan-mode").value = saved.input.mode;
        $("happywan-duration").value = saved.settings.duration ?? "";
        $("happywan-lengths").value = (saved.settings.segment_durations || []).join(", ");
        $("happywan-ratio").value = saved.settings.ratio;
        $("happywan-camera").value = saved.settings.camera;
        $("happywan-sound").value = saved.settings.sound_mode;
        $("happywan-settings").value = saved.settings.confirmed;
      }
    }
    project = detail;
    shots = project.versions[0].shots.map(shot => ({...shot}));
    if (!shots.some(shot => shot.id === activeShot)) activeShot = shots[0]?.id || "";
    dirty = false;
    $("editor").hidden = false;
    $("story-empty").hidden = true;
    $("project-title").textContent = project.title;
    $("revision-label").textContent = "版本 " + project.head;
    $("brief").textContent = project.brief ? "项目简述：" + project.brief : "项目简述未填写";
    $("rules").replaceChildren(...project.rules.map(rule => node("li", rule)));
    const splitHash = detail.versions[0].source_hash;
    const changed = splitHash && splitHash !== detail.source_hash;
    const prompts = detail.versions[0].happywan;
    $("legacy-editor").hidden = !shots.length;
    drawHappywanResults(prompts, changed);
    drawProjects();
    drawShots();
    updateRenderScope();
    if (!activeCollection) generationInput();
    drawAssets();
  }
  function generationInput() {
    if (!project || activeCollection) return;
    $("generate-source").hidden = !project.source.trim();
    $("generation-count-label").textContent = "每条文案份数";
    drawBatchDraft();
    accountChanged();
    drawRefs();
  }
  $("generate-source").onclick = () => {
    useProjectGeneration();
    appendBatchDraft([projectOriginal()]);
    $("generation").open = true;
    showView("render", true);
  };
  function drawShots() {
    $("shot-count").textContent = String(shots.length);
    $("shots").replaceChildren(...shots.map((shot, index) => {
      const card = button("", () => {
        if (activeShot === shot.id) return;
        activeShot = shot.id;
        stageChoice = "";
        $("shots").querySelectorAll(".shot-card").forEach(item => item.setAttribute("aria-current", String(item === card)));
        drawShotEditor();
      });
      card.className = "shot-card";
      card.dataset.shot = shot.id;
      card.setAttribute("aria-label", "镜头 " + (index + 1));
      card.setAttribute("aria-current", String(shot.id === activeShot));
      const key = node("span", undefined, "shot-key");
      key.append(node("span", String(index + 1).padStart(2, "0"), "shot-index"), node("span", shot.timing || "待定", "shot-time"));
      card.append(key, node("span", shot.visual || "待填写画面", "shot-caption"));
      return card;
    }));
    drawShotEditor();
  }
  function drawShotEditor() {
    const index = shots.findIndex(shot => shot.id === activeShot);
    const shot = shots[index];
    if (!shot) {
      $("shot-edit").replaceChildren();
      clearStage();
      return;
    }
    $("shot-heading").textContent = "镜头 " + (index + 1);
    $("delete-shot").disabled = shots.length <= 1;
    $("shot-edit").replaceChildren(...Object.entries(fields).map(([key, label]) => {
      const wrap = node("label", label);
      const input = node(key === "timing" ? "input" : "textarea");
      input.value = shot[key];
      input.maxLength = 3000;
      input.oninput = () => {
        shot[key] = input.value;
        dirty = true;
        const active = $("shots").querySelector('[aria-current="true"]');
        active.querySelector(".shot-time").textContent = shot.timing || "待定";
        active.querySelector(".shot-caption").textContent = shot.visual || "待填写画面";
      };
      wrap.append(input);
      return wrap;
    }));
    if (view === "story") drawStage();
  }
  function clearStage() {
    for (const id of ["stage-player", "stage-image"]) {
      const element = $(id);
      if (element.hasAttribute("src")) {
        if (id === "stage-player") element.pause();
        element.removeAttribute("src");
        if (id === "stage-player") element.load();
      }
      element.hidden = true;
    }
  }
  function drawStage() {
    if (!project || !activeShot || view !== "story") return;
    const sources = [];
    for (const job of jobs) {
      for (const item of job.items) {
        if (item.shot !== activeShot || item.state !== "succeeded") continue;
        sources.push({id:item.id, type:"video", label:(job.spec.mode === "mock" ? "模拟片段" : "镜头成片") + " · 第 " + item.sample + " 份",
          url:base + "/jobs/" + job.id + "/media/" + item.id});
      }
    }
    const references = new Set(project.assets);
    for (const asset of assets) {
      if (!references.has(asset.id) || !asset.use) continue;
      sources.push({id:asset.id, type:asset.kind, label:"参考素材 · " + asset.name,
        url:base + "/assets/" + asset.id + "/preview"});
    }
    const source = sources.find(value => value.id === stageChoice) || sources[0];
    stageChoice = source?.id || "";
    $("stage-title").textContent = "镜头 " + (shots.findIndex(shot => shot.id === activeShot) + 1) + " 预览";
    options($("stage-source"), sources.map(value => [value.id, value.label]), stageChoice);
    $("stage-source").hidden = !source;
    $("stage-empty").hidden = Boolean(source);
    if (!source) {
      clearStage();
      $("stage-message").textContent = "可在素材库引用素材，或在生成后预览成片";
      return;
    }
    const media = $(source.type === "video" ? "stage-player" : "stage-image");
    if (media.getAttribute("src") === source.url) return;
    clearStage();
    media.hidden = false;
    media.src = source.url;
  }
  $("stage-source").onchange = () => { stageChoice = $("stage-source").value; drawStage(); };
  for (const id of ["stage-player", "stage-image"]) $(id).onerror = () => {
    if (view !== "story" || !$(id).hasAttribute("src")) return;
    $(id).hidden = true;
    $("stage-empty").hidden = false;
    $("stage-message").textContent = "预览暂不可用，可返回素材库刷新";
  };
  function drawComparison() {
    const current = project.versions[0];
    const original = project.versions.find(version => version.number === Number($("history-select").value));
    $("restore").disabled = original.number === current.number;
    if (original.happywan || current.happywan) {
      const columns = node("div", undefined, "columns");
      for (const version of [original, current]) {
        const side = node("div");
        const output = version.happywan?.parts.map(part => part.text).join("\n\n") ||
          version.shots.map(shot => Object.entries(fields).map(([key, label]) => label + " · " + shot[key]).join("\n")).join("\n\n");
        side.append(node("strong", "版本 " + version.number + " · " + version.reason), node("pre", output || "空白脚本"));
        columns.append(side);
      }
      const article = node("article");
      article.append(columns);
      $("comparison").replaceChildren(article);
      return;
    }
    const originalMap = new Map(original.shots.map(shot => [shot.id, shot]));
    const currentMap = new Map(current.shots.map(shot => [shot.id, shot]));
    const keys = [...new Set([...currentMap.keys(), ...originalMap.keys()])];
    $("comparison").replaceChildren(...keys.map((key, index) => {
      const old = originalMap.get(key), updated = currentMap.get(key);
      const card = node("article");
      card.dataset.changed = String(JSON.stringify(old) !== JSON.stringify(updated));
      const columns = node("div", undefined, "columns");
      for (const [version, shot] of [[original, old], [current, updated]]) {
        const side = node("div");
        side.append(node("strong", "版本 " + version.number + " · " + version.reason),
          node("pre", shot ? Object.entries(fields).map(([field, name]) => name + " · " + shot[field]).join("\n\n") : "此版本没有该镜头"));
        columns.append(side);
      }
      card.append(node("h3", "镜头 " + (index + 1) + (card.dataset.changed === "true" ? " · 有改动" : "")), columns);
      return card;
    }));
  }
  async function changeProject(action, payload) {
    const id = project.id;
    const detail = await api("/projects/" + id + "/" + action, {base:project.head, ...payload});
    if (project?.id === id) showProject(detail);
  }
  async function copyPrompt(text) {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
    } else {
      const input = node("textarea");
      input.value = text;
      (document.querySelector("dialog[open]") || document.body).append(input);
      input.select();
      const copied = document.execCommand("copy");
      input.remove();
      if (!copied) throw new Error("复制失败，请选择提示词正文后复制");
    }
    message("已复制提示词");
  }
  function downloadPrompt(text, index) {
    const url = URL.createObjectURL(new Blob([text], {type:"text/markdown;charset=utf-8"}));
    const link = node("a");
    link.href = url;
    link.download = app.product_name + "-HappyWan-第" + index + "段.md";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function segmentAction(glyph, label, listener) {
    const control = button("", listener);
    control.className = "happywan-action";
    control.title = label;
    control.setAttribute("aria-label", label);
    control.append(icon(glyph));
    return control;
  }
  function drawHappywanResults(output, changed) {
    const results = $("happywan-results");
    results.hidden = !output;
    results.replaceChildren();
    if (!output) return;
    if (changed) results.append(node("p", "原稿已有更新。当前提示词保留在版本记录中。", "muted"));
    output.parts.forEach((part, index) => {
      const entry = {name:project.title + " · 第 " + (index + 1) + " 段", text:part.text, checked:true, kind:"prompt"};
      const card = node("article", undefined, "inspector happywan-part");
      const header = node("div", undefined, "section-heading");
      const actions = node("div", undefined, "happywan-actions");
      actions.setAttribute("role", "group");
      actions.setAttribute("aria-label", "第 " + (index + 1) + " 段操作");
      header.append(node("h3", "第 " + (index + 1) + " 段 · " + part.seconds + " 秒"), actions);
      if (!part.unavailable) {
        actions.append(segmentAction("generate", "用于生成", () => {
          useProjectGeneration();
          appendBatchDraft([entry]);
          showView("render", true);
        }), segmentAction("copy", "复制本段", () => copyPrompt(part.text)),
        segmentAction("download", "保存本段", () => downloadPrompt(part.text, index + 1)));
      }
      if (app.text_live && !part.unavailable) actions.append(segmentAction("wand", "修订本段", () => {
        happywanTarget = index + 1;
        $("happywan-revision-form").reset();
        $("happywan-revision-title").textContent = "修订第 " + happywanTarget + " 段";
        openDialog("happywan-revision-dialog");
      }));
      actions.append(segmentAction("pencil", "手动编辑", () => openHappywanEdit(index + 1)));
      card.append(header);
      if (!part.unavailable) card.append(button("加入视频项目", () => openProductionTransfer(entry)));
      if (part.unavailable) card.append(node("p", "本段引用的素材已失效，请重新选择素材构建。", "muted"));
      if (part.uploads.length) card.append(node("p", part.uploads.map(ref => ref.tag + " " + ref.name).join(" · "), "muted"));
      card.append(node("pre", part.text));
      results.append(card);
    });
  }
  function openHappywanEdit(number) {
    const part = project?.versions[0].happywan?.parts[number - 1];
    if (!part) return;
    happywanEdit = {workspace:app, id:project.id, base:project.head, source_hash:project.source_hash, segment:number};
    $("happywan-edit-title").textContent = "手动编辑第 " + number + " 段";
    $("happywan-edit-text").value = part.text;
    openDialog("happywan-edit-dialog");
  }
  $("happywan-revision-manual").onclick = () => {
    $("happywan-revision-dialog").close();
    openHappywanEdit(happywanTarget);
  };
  $("happywan-edit-dialog").onclose = () => {
    if ($("happywan-edit-dialog").open) return;
    happywanEdit = undefined;
    $("happywan-edit-form").reset();
  };
  $("happywan-edit-text").oninput = () => {
    const error = $("happywan-edit-dialog").querySelector(".dialog-error");
    if (error) {
      error.remove();
      message();
    }
  };
  onForm("happywan-edit-form", async () => {
    const draft = happywanEdit;
    if (!draft || app !== draft.workspace || project?.id !== draft.id) throw new Error("项目或工作区已切换");
    const {base:revision, source_hash, segment} = draft;
    const detail = await api("/projects/" + draft.id + "/happywan-edit",
      {base:revision, source_hash, segment, text:$("happywan-edit-text").value});
    if (app !== draft.workspace || project?.id !== draft.id || project.head !== revision) return;
    if (happywanEdit === draft) $("happywan-edit-dialog").close();
    showProject(detail);
    $("happywan-results").querySelectorAll('.happywan-action[aria-label="手动编辑"]')[segment - 1]?.focus({preventScroll:true});
    message("手动编辑已保存为新版本");
  });
  function drawHappywanInputs() {
    const available = assets.filter(asset => asset.use);
    options($("happywan-video"), [["", "请选择参考视频"], ...available.filter(asset => asset.kind === "video")
      .map(asset => [asset.id, asset.name])], happywanVideo);
    happywanRefs = happywanRefs.filter(id => available.some(asset => asset.id === id));
    $("happywan-refs").replaceChildren(...available.map(asset => {
      const label = checkbox(asset.name, asset.id, happywanRefs.includes(asset.id));
      label.querySelector("input").onchange = event => {
        happywanRefs = event.target.checked ? [...happywanRefs, asset.id] : happywanRefs.filter(id => id !== asset.id);
        drawHappywanRefOrder();
      };
      return label;
    }));
    if (!available.length) $("happywan-refs").append(node("span", "可从素材库添加有权引用的素材。", "muted"));
    drawHappywanRefOrder();
    drawHappywanAvailability();
  }
  function drawHappywanRefOrder() {
    $("happywan-ref-order").textContent = happywanRefs.map(id => assets.find(asset => asset.id === id)?.name).filter(Boolean).join(" → ");
  }
  function drawHappywanAvailability() {
    const referenceMode = $("happywan-mode").value === "reference";
    const asset = assets.find(item => item.id === $("happywan-video").value && item.use && item.kind === "video");
    const newAnalysis = referenceMode && asset && !asset.happywan_analysis;
    $("happywan-video-label").hidden = !referenceMode;
    $("happywan-video").required = referenceMode;
    $("happywan-video-status").hidden = !referenceMode;
    $("happywan-video-status").textContent = !asset ? "可选择素材库中你有权使用的视频。"
      : !newAnalysis ? "已找到该视频的分析。" : app.happywan_vision_live ? "首次使用需要分析该视频。" : "该视频缺少已有分析，当前工作区未开放视频理解。";
    $("happywan-pricing").hidden = !app.text_live;
    $("happywan-consent").required = app.text_live;
    $("happywan-vision-label").hidden = !newAnalysis || !app.happywan_vision_live;
    $("happywan-vision").required = Boolean(newAnalysis && app.happywan_vision_live);
    $("happywan-availability").textContent = app.text_live ? "" : "当前工作区未启用文本制作。";
    $("happywan-availability").hidden = app.text_live;
    $("happywan-submit").disabled = !app.text_live || Boolean(newAnalysis && !app.happywan_vision_live);
  }
  $("happywan-mode").onchange = drawHappywanAvailability;
  $("happywan-video").onchange = () => {
    happywanVideo = $("happywan-video").value;
    $("happywan-vision").checked = false;
    drawHappywanAvailability();
  };
  function happywanInput() {
    if (dirty) throw new Error("请先保存已编辑的旧版分镜");
    const duration = $("happywan-duration").value;
    const lengths = $("happywan-lengths").value.trim();
    return {source_hash:project.source_hash, input_mode:$("happywan-mode").value,
      topic:$("happywan-topic").value, use_source:$("happywan-source").checked, reference:$("happywan-video").value,
      ratio:$("happywan-ratio").value, duration:duration ? Number(duration) : null, refs:happywanRefs,
      segment_durations:lengths ? lengths.split(/[、,，\s]+/).map(Number) : [],
      camera:$("happywan-camera").value.trim() || "写实手机拍摄", sound_mode:$("happywan-sound").value,
      confirmed:$("happywan-settings").value, output_tokens:Number($("happywan-budget").value),
      confirm:$("happywan-consent").checked, confirm_vision:$("happywan-vision").checked,
      ai_repair:$("happywan-ai").checked ? aiRepairConsent(2) : undefined};
  }
  function aiRepairConsent(maxCalls) {
    return {confirm:true, max_calls:maxCalls, output_tokens:1024};
  }
  let happywanRetry;
  function showHappywanReview(review, messageText, pending) {
    const source = review.source;
    $("happywan-revision-dialog").close();
    $("happywan-failure-title").textContent = review.preview ? "核对恢复来源与内容" : "核对并修正冲突台词";
    $("happywan-failure-source").replaceChildren(
      node("p", `项目「${source.project}」 · 基于版本 ${source.base} · 请求 ${source.id}`),
      node("p", [source.response_source, source.mode === "topic" ? "按选题" : source.mode === "reference" ? "按参考视频" : "局部修订",
        source.use_source ? source.source_included ? "已复用原稿或旧分镜" : "已勾选复用，无有效原稿或旧分镜" :
        source.use_source === false ? "未复用原稿" : "", `${source.output_tokens} 输出 token 上限`].filter(Boolean).join(" · ")),
      node("p", source.created ? "原请求时间：" + timeLabel(source.created) : "旧版请求未记录提交时间"),
      node("p", source.topic ? "原请求选题：" + source.topic : "原请求未填写独立选题"));
    $("happywan-failure-note").textContent = [
      messageText || "请核对内容是否属于这个项目。确认后将另存为新版本。",
      review.ai_note,
      review.ai?.uncertain ? "有一次 AI 请求结果待核对，已停止自动重试。" : "",
    ].filter(Boolean).join(" ");
    $("happywan-ai-changes").replaceChildren(...(review.ai?.changes || []).map(change => {
      const block = node("details");
      block.append(node("summary", "AI 纠错前后对照"));
      for (const after of change.after) {
        const before = change.before.find(item => item.segment === after.segment && item.line === after.line);
        block.append(node("p", `第 ${after.segment} 段第 ${after.line} 行`),
          node("p", `改前（${before.language}）：${before.text}`),
          node("p", `改后（${after.language}）：${after.text}`));
      }
      return block;
    }));
    const aiLeft = review.ai?.available || 0;
    $("happywan-ai-options").hidden = !app.text_live || !review.ai_eligible || !aiLeft;
    $("happywan-ai-consent").checked = false;
    $("happywan-ai-apply").textContent = "运行 AI 局部纠错（最多额外 " + aiLeft + " 次）";
    $("happywan-recovery-preview").replaceChildren(...(review.preview || []).map(part => node("p", `${part.seconds} 秒 · ${part.goal}`)));
    const makeRow = row => {
      const group = node("fieldset");
      const kind = {original:"原声", device:"设备译音", offscreen:"画外音", repeat:"跟读"}[row.kind] || "台词";
      group.append(node("legend", `第 ${row.segment} 段第 ${row.line} 行 · ${row.start}–${row.end} 秒 · ${kind}`));
      const fields = {};
      for (const [name, label] of Object.entries({language:"台词语种", speaker:"发声者", listener:"听者", text:"台词内容"})) {
        const field = node(name === "text" ? "textarea" : "input");
        const wrapper = node("label", label);
        field.value = row[name] || "";
        field.maxLength = name === "text" ? 800 : name === "language" ? 24 : 60;
        field.required = name !== "listener";
        if (name === "text") field.rows = 3;
        wrapper.append(field);
        group.append(wrapper);
        fields[name] = field;
      }
      return {row, group, fields};
    };
    const manualRows = review.manual_rows || [];
    $("happywan-manual-label").hidden = !manualRows.length;
    options($("happywan-manual-line"), [["", "请选择一行"], ...manualRows.map((row, index) =>
      [String(index), `第 ${row.segment} 段第 ${row.line} 行 · ${row.speaker || "发声者待核对"} · ${row.start}–${row.end} 秒`])], "");
    $("happywan-recovery-action").textContent = review.preview ? "确认并另存新版本（不计费）" : "重新校验台词（不计费）";
    happywanRetry = {...pending, review};
    function showRows(values) {
      const rows = values.map(makeRow);
      $("happywan-recovery-rows").replaceChildren(...rows.map(item => item.group));
      $("happywan-recovery-action").hidden = !review.preview && !rows.length;
      happywanRetry.rows = rows;
    }
    $("happywan-manual-line").onchange = event => {
      showRows(event.target.value === "" ? [] : [manualRows[Number(event.target.value)]]);
    };
    showRows(review.rows || []);
    if (!$("happywan-failure-dialog").open) openDialog("happywan-failure-dialog");
  }
  async function submitHappywan(input, done) {
    const workspace = app;
    const key = project.id;
    const body = {base:project.head, ...input};
    try {
      const detail = await api("/projects/" + key + "/happywan", body);
      if (app !== workspace || project?.id !== key) return;
      if (detail.happywan_review) {
        showHappywanReview(detail.happywan_review, "", {workspace, key, body, done});
        return;
      }
      $("happywan-failure-dialog").close();
      happywanRetry = null;
      showProject(detail);
      await done();
    } catch (error) {
      if (!error.happywanReview || app !== workspace || project?.id !== key) throw error;
      showHappywanReview(error.happywanReview, error.message, {workspace, key, body, done});
    }
  }
  async function afterHappywan() {
    storyDirty = false;
    $("happywan-consent").checked = $("happywan-vision").checked = false;
    $("happywan-ai").checked = false;
    await refreshAssets();
    message("提示词已保存为新版本");
  }
  onForm("happywan-form", () => submitHappywan(happywanInput(), afterHappywan));
  $("happywan-recover").onclick = () => run(() => {
    $("happywan-consent").checked = $("happywan-vision").checked = $("happywan-ai").checked = false;
    return submitHappywan({...happywanInput(), recover_only:true}, afterHappywan);
  }, $("happywan-recover"));
  $("happywan-failed-list").onclick = () => run(async () => {
    if (!project || dirty) throw new Error("请先保存正在编辑的脚本");
    const key = project.id, workspace = app;
    let saved;
    try { saved = await api("/projects/" + key + "/happywan-failures"); }
    catch (error) {
      if (project?.id !== key || app !== workspace) return;
      throw error;
    }
    if (project?.id !== key || app !== workspace) return;
    $("happywan-saved-drafts").replaceChildren(...saved.map(item => {
      const entry = node("div");
      entry.append(node("p", [item.created ? timeLabel(item.created) : "旧版请求", item.topic,
        item.segment ? "第 " + item.segment + " 段修订" : "", item.id].filter(Boolean).join(" · ")));
      if (item.replay) entry.append(button("打开草稿（不计费）", async () => {
        if (project?.id !== key || app !== workspace) return;
        $("happywan-failed-list-dialog").close();
        await submitHappywan(item.replay, item.segment ? afterRevision : afterHappywan);
      }));
      else entry.append(node("small", "旧请求未保留表单参数，请用原请求参数点击「恢复并预览」。"));
      return entry;
    }));
    if (!saved.length) $("happywan-saved-drafts").append(node("p", "当前脚本版本没有失败草稿。", "muted"));
    openDialog("happywan-failed-list-dialog");
  }, $("happywan-failed-list"));
  onForm("happywan-failure-form", async () => {
    const pending = happywanRetry;
    if (!pending || pending.workspace !== app || pending.key !== project?.id || pending.body.base !== project.head) return;
    const fixes = pending.rows.map(({row, fields}) => Object.fromEntries([
      ["segment", row.segment], ["line", row.line], ...Object.entries(fields).map(([key, field]) => [key, field.value.trim()]),
    ]));
    await submitHappywan({...pending.body, recover_only:true, ai_repair:undefined, review_token:pending.review.token,
      voice_fixes:pending.review.preview ? undefined : fixes}, pending.done);
  });
  $("happywan-ai-apply").onclick = () => run(async () => {
    const pending = happywanRetry;
    if (!pending || pending.workspace !== app || pending.key !== project?.id || pending.body.base !== project.head) return;
    if (!$("happywan-ai-consent").checked) throw new Error("请先确认额外请求的计费和输出上限");
    $("happywan-ai-consent").checked = false;
    await submitHappywan({...pending.body, recover_only:true, voice_fixes:undefined,
      ai_repair:aiRepairConsent(pending.review.ai.available), review_token:pending.review.token}, pending.done);
  }, $("happywan-ai-apply"));
  $("happywan-failure-dialog").addEventListener("close", () => {
    for (const id of ["happywan-failure-source", "happywan-failure-note", "happywan-recovery-preview", "happywan-recovery-rows", "happywan-ai-changes"]) {
      $(id).replaceChildren();
    }
    $("happywan-manual-line").replaceChildren();
    $("happywan-manual-line").onchange = null;
    happywanRetry = null;
  });
  function revisionInput() {
    return {source_hash:project.source_hash, segment:happywanTarget,
      instruction:$("happywan-revision-note").value, output_tokens:Number($("happywan-revision-budget").value),
      confirm:$("happywan-revision-consent").checked,
      ai_repair:$("happywan-revision-ai").checked ? aiRepairConsent(2) : undefined};
  }
  function afterRevision() {
    $("happywan-revision-dialog").close();
    message("所选分段已修订并保存");
  }
  onForm("happywan-revision-form", () => submitHappywan(revisionInput(), afterRevision));
  $("happywan-revision-recover").onclick = () => run(() => {
    $("happywan-revision-consent").checked = $("happywan-revision-ai").checked = false;
    return submitHappywan({...revisionInput(), recover_only:true}, afterRevision);
  }, $("happywan-revision-recover"));
  async function refreshAssets() {
    const workspace = app;
    const next = await api("/assets");
    if (switching || app !== workspace) return;
    const cleanDraft = project && !activeCollection && !productionChanged() ? generationDraft() : null;
    assets = next;
    drawAssets();
    if (cleanDraft?.saved) {
      cleanDraft.saved = JSON.stringify(productionSnapshot());
      updateProductionState();
    }
  }
  function assetFolders() {
    return [...Object.entries(app.asset_products), ["", "个人素材"]];
  }
  function folderName(id) {
    return app.asset_products[id] || "个人素材";
  }
  function chooseAssetFolder(folder) {
    assetFolder = folder;
    $("asset-folders").replaceChildren(...assetFolders().map(([id, label]) => {
      const control = button(id ? label : "个人素材", () => chooseAssetFolder(id));
      control.setAttribute("aria-pressed", String(id === assetFolder));
      return control;
    }));
    $("asset-location").textContent = folder ? "产品素材" : "未归属产品";
    $("library-name").textContent = folderName(folder);
    drawAssets();
    drawUploadBatch();
  }
  function drawAssets() {
    if (project) { drawHappywanInputs(); drawStudio(); }
    const visible = assets.filter(asset => (asset.product_id || "") === assetFolder);
    $("asset-count").textContent = visible.length + " 项";
    $("asset-list").replaceChildren(...visible.map(asset => {
      const row = node("article", undefined, "asset");
      row.dataset.asset = asset.id;
      const uri = base + "/assets/" + asset.id;
      const thumbnail = button("", () => preview(asset.name, asset.kind, uri + "/preview", asset.use ? uri + "/download" : ""));
      thumbnail.className = "asset-thumbnail";
      thumbnail.dataset.kind = asset.kind;
      thumbnail.setAttribute("aria-label", "预览 " + asset.name);
      const placeholder = node("span", "加载中", "asset-placeholder");
      const image = node("img");
      image.alt = "";
      image.loading = "lazy";
      image.decoding = "async";
      image.style.opacity = "0";
      image.onload = () => { image.dataset.loaded = "true"; image.style.opacity = ""; };
      image.onerror = () => { image.hidden = true; placeholder.textContent = "缩略图暂不可用"; };
      image.src = uri + "/thumbnail";
      thumbnail.append(placeholder, image);
      if (asset.kind === "video") {
        const play = node("span", undefined, "asset-play");
        play.append(icon("play"));
        play.setAttribute("aria-hidden", "true");
        thumbnail.append(play, node("span", "视频", "media-kind"));
      }
      const title = node("strong", asset.name, "asset-title");
      title.title = asset.name;
      const line = node("div", undefined, "asset-line");
      line.append(title);
      const meta = node("div", undefined, "asset-meta");
      const visibility = node("span", app.visibility[asset.visibility], "status-pill");
      visibility.dataset.visibility = asset.visibility;
      meta.append(visibility);
      if (asset.basic && assetFolder) meta.append(node("span", app.product_name + " 基础素材", "status-pill"));
      if (asset.use || asset.manage) {
        const menu = button("", () => showAssetActions(asset));
        menu.className = "icon-button";
        menu.setAttribute("aria-label", "更多操作");
        menu.title = "更多操作";
        menu.append(icon("dots"));
        line.append(menu);
      }
      row.append(thumbnail, line, meta);
      return row;
    }));
    if (!visible.length) {
      const empty = node("div", undefined, "empty-state");
      empty.append(icon("library"), node("h2", "此处暂无素材"), node("p", "上传图片或视频后，可直接点击缩略图预览。", "muted"));
      $("asset-list").append(empty);
    }
    drawRefs();
    if (view === "story") drawStage();
  }
  function showAssetActions(asset) {
    const content = $("asset-actions-content");
    const controls = node("div", undefined, "actions");
    const path = "/assets/" + asset.id;
    const close = () => $("asset-actions-dialog").close();
    $("asset-actions-name").textContent = asset.name;
    content.replaceChildren(node("p", folderName(asset.product_id) + " · " + app.visibility[asset.visibility], "muted"));
    if (asset.use) {
      const link = node("a", "下载原件", "button");
      link.href = base + path + "/download";
      controls.append(link);
      if (project) {
        const linked = project.assets.includes(asset.id);
        controls.append(button(linked ? "从项目移除" : "引用到当前项目", async () => {
          const id = project.id;
          const detail = await api("/projects/" + id + "/assets", {asset:asset.id, add:!linked});
          if (id === project?.id) { project.assets = detail.assets; drawRefs(); drawStage(); }
          close();
        }));
      }
    }
    if (asset.manage) {
      const choice = (label, values, initial, action, field) => {
        const wrap = node("label", label);
        const select = node("select");
        options(select, values, initial);
        select.onchange = () => run(async () => {
          try {
            await api(path + "/" + action, {[field]:select.value});
            close();
            await refreshAssets();
          } catch (error) { select.value = initial; throw error; }
        }, select);
        wrap.append(select);
        return wrap;
      };
      content.append(choice("共享范围", Object.entries(app.visibility), asset.visibility, "visibility", "visibility"),
        choice("素材归属", assetFolders(), asset.product_id || "", "product", "product_id"));
      const replace = node("input");
      replace.type = "file";
      replace.hidden = true;
      replace.accept = asset.kind === "image" ? ".jpg,.jpeg,.png" : ".mp4";
      replace.onchange = () => run(async () => {
        const file = replace.files[0];
        if (!file) return;
        await api(path + "/replace?" + new URLSearchParams({name:file.name}), file, true);
        close();
        await refreshAssets();
      });
      controls.append(replace, button("替换原件", () => replace.click()), button("删除", async () => {
        if (!window.confirm("删除素材「" + asset.name + "」？")) return;
        await api(path + "/delete", {});
        close();
        await refreshAssets();
      }));
    }
    content.append(controls);
    openDialog("asset-actions-dialog");
  }
  function availableVideoAccount(account) {
    if (!account) return false;
    if (account.mode === "mock") return true;
    return account.platform === "libtv" ? account.personal : account.authorization === "connected";
  }
  function drawAccountChoices(preferred) {
    const key = $("platform").value;
    const accounts = app.accounts.filter(item => item.platform === key && availableVideoAccount(item));
    const rows = accounts.map(item => [item.id, item.label + (item.personal ? " · 本人个人空间" : "")]);
    const selection = preferred === undefined ? accounts[0]?.id : preferred;
    options($("account"), [["", accounts.length ? "请选择账号" : "暂无可用账号"], ...rows], selection);
    accountChanged();
  }
  function platformChanged() {
    const key = $("platform").value;
    const contract = app.platforms[key];
    drawAccountChoices();
    options($("model"), contract.models);
    modelChanged();
    options($("size"), contract.sizes, contract.sizes.includes("480p") ? "480p" : contract.sizes[0]);
    $("generation-size-note").textContent = contract.sizes.includes("480p") ? "" :
      "该平台不支持 480p。可选 " + contract.sizes.join("、");
    $("platform-note").textContent = contract.note;
    accountChanged();
    drawRefs();
  }
  function generationDurations() {
    const contract = app.platforms[$("platform").value];
    return contract.model_durations?.[$("model").value] || contract.durations;
  }
  function modelChanged(preferred = Number($("duration").value) || 5) {
    const values = generationDurations();
    const choices = values.map(value => [value, value]);
    if (!values.includes(preferred)) choices.push([preferred, preferred + "（当前模型不支持）"]);
    options($("duration"), choices, preferred);
    $("generation-duration-support").textContent = "所选模型支持 " + values[0] + "–" + values.at(-1) + " 秒";
    const nopeak = $("platform").value === "vidu" && $("model").value === "3.4";
    $("generation-schedule-field").hidden = !nopeak;
    if (!nopeak) $("generation-schedule").value = "normal";
    scheduleGenerationPreview();
  }
  function applyGenerationSettings(settings) {
    const set = (id, value) => {
      if (value != null && [...$(id).options].some(option => option.value === String(value))) $(id).value = String(value);
    };
    const preferred = app.accounts.filter(availableVideoAccount);
    $("platform").value = preferred.find(item => item.platform === "jimeng" && item.mode === "live")?.platform
      || preferred[0]?.platform || "jimeng";
    $("ratio").value = "9:16";
    $("count").value = "1";
    $("duration-mode").value = "auto";
    $("generation-schedule").value = "normal";
    set("platform", settings?.platform);
    suggestedRefs = settings?.refs ? {platform:$("platform").value, ids:settings.refs} : undefined;
    platformChanged();
    if (settings?.account != null) $("account").value = availableVideoAccount(
      app.accounts.find(account => account.id === settings.account)) ? settings.account : "";
    set("model", settings?.model);
    modelChanged(settings?.duration ?? 5);
    set("duration", settings?.duration);
    set("size", settings?.size);
    set("ratio", settings?.ratio);
    set("count", settings?.count);
    set("duration-mode", settings?.duration_mode);
    if (!$("generation-schedule-field").hidden) set("generation-schedule", settings?.schedule_mode);
    const note = $("video-default-source");
    note.hidden = false;
    const history = app.generation_defaults;
    note.textContent = project && generationDrafts.get(project.id)?.settings ? "已加载项目保存的制作参数，可修改。"
      : history ? "初始设置来自本工作区 " + timeLabel(history.created) + " 的实际接单，可修改。时长按每条文案重新匹配。"
      : "当前工作区没有可复用的实际接单，已使用工作台默认设置。";
    if (settings && (!settings.account || settings.account !== $("account").value)) {
      note.textContent += " 请重新选择可用账号。";
    }
    accountChanged();
    drawRefs();
  }
  function accountChanged() {
    const current = app.accounts.find(account => account.id === $("account").value);
    const mock = current?.mode === "mock";
    const provider = $("platform").value;
    if (!provider) return;
    const method = platformDirectory.find(platform => platform.id === provider)?.method;
    $("generation-account-summary").textContent = [app.platforms[provider].label, method, current?.label]
      .filter(Boolean).join(" · ");
    $("account-note").textContent = mock
      ? (app.fixture ? "模拟使用测试视频，预计 0 积分" : "模拟已启用，播放样片待配置")
      : current ? "生成前请核对确认单。" : "请在平台与账号中添加或刷新授权，再选择账号。";
    if (provider === "libtv" && current?.mode === "live") {
      const status = platformDirectory.find(item => item.id === provider)?.accounts.find(item => "real-libtv-" + item.id.split("-").at(-1) === current.id);
      $("account-note").textContent = current.personal ? "本人空间可生成。请选择参考图并逐单确认未知费用。"
        : status?.reason || "工作台暂时无法核验当前账号的制作状态。";
    }
    $("transient-label").hidden = !mock;
    $("batch-failure-label").hidden = !mock;
    if (!mock) $("transient").checked = $("batch-failure").checked = false;
    $("account-status").disabled = !current;
  }
  $("view-platform-status").onclick = () => {
    platformFocus = $("platform").value;
    showView("platforms", true);
  };
  const accountStates = {connected:"授权有效", personal_connected:"已登录 · 个人空间",
    expired:"授权过期", unconnected:"未授权", disconnected:"接口断连", unknown:"待核验", team_required:"已登录 · 待核验空间"};
  const timeLabel = value => value ? new Date(value * 1000).toLocaleString("zh-CN", {
    hour12:false, timeZone:"Asia/Shanghai",
  }) : "尚未核验";

  async function loadPlatformStatus(updated) {
    const workspace = app;
    if (!platformDirectory.length) $("platform-status-message").textContent = "正在读取平台状态";
    try {
      const result = updated || await api("/platform-status");
      if (switching || app !== workspace) return;
      platformDirectory = result;
      $("platform-status-message").textContent = "";
      drawPlatformStatus();
      accountChanged();
    } catch (error) {
      if (switching || error.name === "AbortError") return;
      $("platform-status-message").textContent = "平台状态暂不可用";
    }
  }
  async function refreshAccountChoices(updated) {
    const workspace = app;
    const previous = $("account").value;
    const fresh = await api("/bootstrap");
    if (switching || app !== workspace) return;
    app.accounts = fresh.accounts;
    app.live = fresh.live;
    $("live-state").textContent = app.accounts.length ? "平台制作" : "暂无可制作账号";
    drawAccountChoices(previous);
    drawStudio();
    await loadPlatformStatus(updated);
    scheduleGenerationPreview();
  }

  function drawPlatformStatus() {
    const current = platformDirectory.find(platform => platform.id === platformFocus);
    const connectionCount = platform => "已连接 " + platform.connected + " 个账号";
    $("platform-at-a-glance").replaceChildren(...platformDirectory.map(platform => {
      const summary = node("p");
      summary.dataset.platform = platform.id;
      summary.append(node("span", platform.label), node("small", connectionCount(platform)));
      return summary;
    }));
    $("platform-summary").replaceChildren(...platformDirectory.map(platform => {
      const pick = button("", () => {
        platformFocus = platform.id;
        $("platform-status-message").textContent = "";
        drawPlatformStatus();
        $("platform-summary").querySelector('[aria-pressed="true"]')?.focus();
      });
      pick.className = "platform-card";
      pick.dataset.platform = platform.id;
      pick.setAttribute("aria-pressed", String(platform === current));
      const name = node("span", undefined, "platform-card-name");
      name.append(node("strong", platform.label), node("span", platform.method, "status-pill"));
      pick.append(name, node("span", connectionCount(platform), "platform-count"));
      return pick;
    }));
    $("platform-details").hidden = !current;
    if (!current) return;
    $("platform-name").textContent = current.label + " · " + current.method;
    $("platform-detail-note").textContent = "刷新只读取授权状态与可查询积分，不扣费。";
    $("platform-accounts").replaceChildren(...current.accounts.map(account => {
      const row = node("article", undefined, "platform-account");
      row.dataset.account = account.id;
      const slot = current.id === "libtv" ? account.id.split("-").at(-1) : null;
      const head = node("div", undefined, "platform-account-name");
      const state = node("span", accountStates[account.state], "account-state");
      state.dataset.state = account.state;
      head.append(node("strong", account.label), state);
      const capability = node("div", undefined, "account-capability");
      const personal = slot && app.accounts.some(item => item.id === "real-libtv-" + slot && item.personal);
      const ready = personal || app.live && account.generation && app.accounts.some(item => item.id === "real-" + account.id);
      capability.append(node("strong", ready ? "可生成" : "不可生成"),
        node("small", personal ? "本人制作 · 费用未知，无法保证积分上限" : ready ? "按确认单提交"
          : account.state === "personal_connected" ? "已登录，仅授权本人可从安全工作台制作"
          : account.generation ? "当前工作区未开放真实制作" : account.reason));
      const points = node("div", undefined, "account-balance");
      const old = account.balance !== null && (account.stale || account.balance_at < account.checked_at || account.state !== "connected");
      points.append(node("small", old ? "上次余额" : "积分余额"), node("strong", account.balance === null
        ? "未知" : new Intl.NumberFormat("zh-CN").format(account.balance) + " 积分"));
      if (old) points.append(node("small", timeLabel(account.balance_at)));
      const time = node("div", undefined, "account-time");
      time.append(node("small", account.stale ? "上次核验 · 旧数据" : "上次核验"), node("span", timeLabel(account.checked_at)));
      if (account.attempted_at && account.state === "disconnected") time.append(node("small", "最近尝试 " + timeLabel(account.attempted_at)));
      const refresh = button("刷新状态", async () => {
        const result = await api("/platform-status/" + account.id + "/refresh", {});
        if (switching) return;
        await refreshAccountChoices();
        if (view === "platforms" && platformFocus === account.platform) {
          $("platform-status-message").textContent = result.cached ? "刚核验过该账号，已显示最新记录。"
            : current.label + " " + account.label + " · " + accountStates[result.state];
          $("platform-accounts").querySelector('[data-account="' + account.id + '"] button')?.focus();
        }
      });
      refresh.setAttribute("aria-label", "刷新 " + current.label + " " + account.label);
      refresh.className = "compact-button";
      const controls = node("div", undefined, "actions");
      controls.append(refresh);
      if (slot && account.state === "team_required") {
        controls.append(button("查看可用空间", () => beginLibtv(slot)));
      }
      if (personal) {
        controls.append(button("本人制作", async () => {
          const target = project?.id || app.projects[0]?.id;
          if (target && !await openProjectView(target, "render")) return;
          $("platform").value = "libtv";
          platformChanged();
          $("account").value = "real-libtv-" + slot;
          accountChanged();
          if (!target) showView("render", true);
        }));
      } else if (slot && account.state === "personal_connected" && location.hostname !== "127.0.0.1") {
        const secure = node("a", "打开本人安全工作台", "button");
        secure.href = "http://127.0.0.1:44003/video-production#libtv-accounts";
        secure.target = "_blank";
        secure.rel = "noopener noreferrer";
        controls.append(secure);
      } else if (slot && account.state === "connected") {
        const official = node("a", "前往 LibTV 官网", "button");
        official.href = libtvHome;
        official.target = "_blank";
        official.rel = "noopener noreferrer";
        controls.append(official);
      }
      row.append(head, capability, points, time, controls);
      return row;
    }));
    if (!current.accounts.length) $("platform-accounts").append(node("p", "暂无已连接账号。请选择添加账号。", "muted"));
  }
  const authorizationDialog = $("platform-authorization-dialog");
  const authorizationLink = $("platform-authorization-link");
  const authorizationStatus = $("platform-authorization-status");
  const authorizationSlot = $("platform-authorization-slot");
  function showAuthorizationLink(url, title) {
    authorizationLink.hidden = !url;
    if (url) authorizationLink.href = url;
    else authorizationLink.removeAttribute("href");
    authorizationLink.textContent = title || "";
  }
  function cancelAccountAuthorization() {
    const pending = accountAuthorization;
    accountAuthorization = undefined;
    $("platform-authorization-token").value = "";
    showAuthorizationLink();
    if (!pending?.flow) return;
    clearTimeout(pending.timer);
    fetch(base + "/account-authorization/" + pending.slot + "/cancel", {
      method:"POST", keepalive:true, headers:{"Content-Type":"application/json", "X-Workbench-Context":pending.context},
      body:JSON.stringify({flow:pending.flow}),
    }).catch(() => {});
  }
  authorizationDialog.addEventListener("close", cancelAccountAuthorization);
  function selectAuthorizationSlot() {
    const draft = accountAuthorization;
    const slot = draft?.slots?.find(item => item.id === authorizationSlot.value);
    const token = slot && draft.platform === "vidu";
    $("platform-authorization-token-field").hidden = !token;
    $("platform-authorization-token").required = Boolean(token);
    $("platform-authorization-token").value = "";
    showAuthorizationLink(token ? "https://platform.vidu.cn/" : null, "打开 Vidu 官方平台");
    $("platform-authorization-submit").textContent = slot?.state === "expired" ? "重新授权" : token ? "验证并添加" : "开始授权";
    if (slot) authorizationStatus.textContent = slot.state === "expired"
      ? "请使用该账号本人重新授权。既有凭据及任务记录会保留。"
      : token ? "在 Vidu 官方平台获取兼容 CLI 的 API Token，再在这里验证。只检查授权和余额。"
      : "准备就绪后打开官方登录页面，由账号本人同意。";
  }
  authorizationSlot.onchange = selectAuthorizationSlot;
  async function showAccountAuthorization() {
    const platform = platformFocus;
    const context = app.context;
    const result = await api("/account-authorization/" + platform);
    if (app?.context !== context || view !== "platforms" || platform !== platformFocus) return;
    const slots = result.slots?.filter(item => ["unconnected", "unknown", "expired"].includes(item.state)) || [];
    const first = slots.find(item => item.state === "unconnected") || slots[0];
    accountAuthorization = {platform, slots, context};
    $("platform-authorization-title").textContent = app.platforms[platform].label + " · 添加账号";
    $("platform-authorization-slot-field").hidden = !slots.length;
    authorizationSlot.disabled = false;
    options(authorizationSlot, slots.map(item => [item.id, item.label + (item.state === "expired" ? " · 重新授权" : "")]), first?.id);
    $("platform-authorization-form").hidden = !slots.length;
    $("platform-authorization-submit").hidden = false;
    $("platform-authorization-cancel").textContent = "取消";
    const forward = $("platform-authorization-forward");
    forward.hidden = !result.secure_entry;
    forward.textContent = result.secure_entry ? accountForward : "";
    selectAuthorizationSlot();
    if (result.secure_entry) {
      authorizationStatus.textContent = "请由账号本人通过已授权 SSH 转发打开安全入口，再点添加账号。";
      showAuthorizationLink(result.secure_entry, "打开本机安全入口");
    } else if (!slots.length) {
      authorizationStatus.textContent = "当前没有可用授权位置。请先刷新核验；已连接账号会保留，如需增加位置请联系管理员。";
    }
    openDialog("platform-authorization-dialog");
  }
  $("platform-add-account").onclick = () => run(showAccountAuthorization, $("platform-add-account"));
  $("platform-refresh").onclick = () => run(async () => {
    const platform = platformFocus;
    const updated = await api("/platform-status/" + platform + "/refresh-all", {});
    if (switching) return;
    await refreshAccountChoices(updated);
    if (platform === platformFocus && view === "platforms") $("platform-status-message").textContent = "账号状态已更新";
  }, $("platform-refresh"));
  async function pollAuthorization(draft) {
    if (accountAuthorization !== draft) return;
    try {
      const result = await api("/account-authorization/" + draft.slot + "/status", {flow:draft.flow});
      if (accountAuthorization !== draft) return;
      if (result.state === "waiting") {
        draft.timer = setTimeout(() => pollAuthorization(draft), 1800);
        return;
      }
      draft.flow = undefined;
      showAuthorizationLink();
      if (result.state === "connected") {
        authorizationDialog.close();
        await refreshAccountChoices();
        message("账号已连接");
      } else {
        authorizationSlot.disabled = false;
        $("platform-authorization-submit").hidden = false;
        $("platform-authorization-cancel").textContent = "取消";
        authorizationStatus.textContent = "授权已结束或过期。请重新开始。";
      }
    } catch (error) {
      if (accountAuthorization === draft) {
        authorizationStatus.textContent = "暂时无法核验授权，正在继续回查。";
        draft.timer = setTimeout(() => pollAuthorization(draft), 3000);
      }
    }
  }
  onForm("platform-authorization-form", async () => {
    const draft = accountAuthorization;
    const slot = draft?.slots.find(item => item.id === authorizationSlot.value);
    if (!slot) return;
    const renew = slot.state === "expired";
    if (draft.platform === "libtv") {
      authorizationDialog.close();
      await beginLibtv(slot.id.split("-").at(-1), renew);
      return;
    }
    draft.slot = slot.id;
    const token = $("platform-authorization-token").value.trim();
    $("platform-authorization-token").value = "";
    const result = await api("/account-authorization/" + slot.id + "/begin", {renew, token});
    draft.flow = result.flow;
    if (accountAuthorization !== draft) {
      if (draft.flow && app?.context === draft.context)
        await api("/account-authorization/" + slot.id + "/cancel", {flow:draft.flow});
      return;
    }
    if (result.state === "connected" || result.state === "already_connected") {
      authorizationDialog.close();
      await refreshAccountChoices();
      message("账号已连接");
      return;
    }
    if (result.state !== "waiting") {
      authorizationStatus.textContent = ({
        login_busy:"该账号正在授权，请完成或取消之前的授权。",
        invalid_token:"Token 无效或已过期。请到 Vidu 官网核对后重试。",
        verify_before_login:"暂时无法核验已有授权，请刷新后重试。",
        authorization_changed:"账号状态已变化，请关闭后刷新账号。",
      })[result.error] || "授权暂时无法启动，请刷新后重试。";
      return;
    }
    authorizationSlot.disabled = true;
    $("platform-authorization-submit").hidden = true;
    $("platform-authorization-cancel").textContent = "取消授权";
    showAuthorizationLink(result.url, "打开即梦官网授权");
    authorizationStatus.textContent = "请在即梦官网同意授权，完成后此页会自动更新。";
    draft.timer = setTimeout(() => pollAuthorization(draft), 1000);
  });
  async function beginLibtv(slot, renew = false) {
    const result = await api("/libtv-production/" + slot + "/authorize", {renew});
    libtvAuthorizationSlot = slot;
    const teams = result.teams || [];
    const choosingTeam = result.state === "team_required" || result.state === "verification_required";
    $("libtv-authorization-note").textContent = result.detail || (choosingTeam
      ? (teams.length ? "官网登录已保留。请确认本账号位使用的 LibTV 团队空间。" : "官网登录已保留，账号暂未返回可用团队。请确认你已获对应团队权限，再重新查询。")
      : "这个窗口仅供当前授权会话使用。请本人在 LibTV 官网页面完成手机号或团队邮箱登录。");
    const guide = $("libtv-authorization-forward");
    guide.hidden = !result.secure_entry;
    guide.textContent = result.secure_entry ? accountForward : "";
    const link = $("libtv-authorization-link");
    if (result.window || result.secure_entry) link.href = result.window || result.secure_entry;
    else link.removeAttribute("href");
    link.hidden = !(result.window || result.secure_entry);
    link.textContent = result.window ? "打开独立登录窗口" : "打开本机安全入口";
    $("libtv-team-field").hidden = !teams.length;
    $("libtv-team-confirm").hidden = !teams.length;
    $("libtv-team-confirm").disabled = true;
    $("libtv-team-retry").hidden = !choosingTeam;
    options($("libtv-team"), [["", "请选择团队"], ...teams.map(item => [item.id, item.label])], "");
    if (!$("libtv-authorization-dialog").open) openDialog("libtv-authorization-dialog");
  }
  $("libtv-team").onchange = () => { $("libtv-team-confirm").disabled = !$("libtv-team").value; };
  $("libtv-team-retry").onclick = () => run(() => beginLibtv(libtvAuthorizationSlot), $("libtv-team-retry"));
  $("libtv-team-confirm").onclick = () => run(async () => {
    if (!$("libtv-team").value) return;
    const result = await api("/libtv-production/" + libtvAuthorizationSlot + "/bind-team", {team:$("libtv-team").value});
    if (result.state === "connected") {
      $("libtv-authorization-dialog").close();
      await refreshAccountChoices();
      message("LibTV 团队已确认，账号状态已同步");
      return;
    }
    $("libtv-authorization-note").textContent = result.detail || "团队暂未核验，原授权和本次登录均已保留。";
  }, $("libtv-team-confirm"));
  function renderId() { return activeCollection?.id || project?.id; }
  function renderJobs() { return activeCollection ? collectionJobs : jobs; }
  function setRenderJobs(list) {
    if (activeCollection) collectionJobs = list;
    else jobs = list;
    drawJobs();
  }
  function updateRenderScope() {
    $("render-layout").hidden = !renderId();
    $("render-empty").hidden = Boolean(renderId());
    $("generation").hidden = $("vidu-studio").hidden = Boolean(activeCollection);
    $("legacy-production-actions").hidden = !activeCollection;
    const title = activeCollection?.title || project?.title;
    $("production-context").hidden = !title;
    $("production-context").textContent = title ? (activeCollection ? "旧集合 · " : "项目 · ") + title : "";
  }
  function productionSnapshot() {
    const {entries} = generationDraft();
    const {project:_, revision:__, ...settings} = generationParameters();
    return {entries:entries.map(({text, name, checked, kind, origin, duration_override}) =>
      ({text, name:name || "", checked:checked !== false, kind, origin, duration_override})),
      settings:{...settings, refs:selected("reference-list"), duration_mode:$("duration-mode").value}};
  }
  function updateProductionState() {
    if (!project || activeCollection) return;
    $("production-state").textContent = JSON.stringify(productionSnapshot()) === generationDraft().saved
      ? generationDraft().revision ? "已保存" : "尚未保存" : "有未保存修改";
  }
  function productionChanged() {
    return project && generationDraft().saved && JSON.stringify(productionSnapshot()) !== generationDraft().saved;
  }
  function canLeaveProduction() {
    return !productionChanged() || window.confirm("制作清单有未保存修改，确定离开？");
  }
  function initializeProduction() {
    const draft = generationDraft();
    applyGenerationSettings(draft.settings || app.generation_defaults?.video);
    draft.saved = JSON.stringify(productionSnapshot());
    updateProductionState();
  }
  async function loadCollection(id, record = true) {
    const workspace = app;
    const operation = ++collectionLoad;
    const route = ++navigation;
    const [detail, list] = await Promise.all([api("/collections/" + id), api("/projects/" + id + "/jobs")]);
    if (app !== workspace || operation !== collectionLoad || route !== navigation) return;
    closePreview();
    activeCollection = detail;
    collectionJobs = list;
    updateRenderScope();
    drawJobs();
    showView("render", true, record);
  }
  function useProjectGeneration() {
    ++collectionLoad;
    if (!activeCollection) return;
    closePreview();
    activeCollection = undefined;
    collectionJobs = [];
    updateRenderScope();
    if (project) {
      generationInput();
      if (!generationDraft().saved) initializeProduction();
    }
    drawJobs();
  }
  async function saveProduction() {
    const current = project?.id;
    const target = generationDraft();
    if (target.importing) throw new Error("请等待文件导入完成");
    const payload = productionSnapshot();
    const invalid = payload.entries.findIndex(entry => entry.duration_override != null && !validEntryDuration(entry.duration_override));
    if (invalid >= 0) throw new Error("文案 " + (invalid + 1) + " 的时长须为 1–" + app.max_duration_input + " 的整数秒");
    const saved = await api("/projects/" + current + "/production", {...payload, revision:target.revision});
    if (current !== project?.id || activeCollection || generationDraft() !== target) return;
    target.revision = saved.revision;
    target.settings = saved.settings;
    target.saved = JSON.stringify(payload);
    updateProductionState();
    return saved;
  }
  function projectOriginal() {
    return {name:project.title, text:project.source, kind:"original", checked:true, origin:project.id + ":" + project.source_hash};
  }
  function uniqueEntries(existing, incoming) {
    const textOf = entry => entry.text.replace(/\r\n?/g, "\n").trim();
    const texts = new Set(existing.map(textOf).filter(Boolean));
    const origins = new Set(existing.map(entry => entry.origin).filter(Boolean));
    return incoming.filter(entry => {
      const text = textOf(entry);
      if (text && texts.has(text) || entry.origin && origins.has(entry.origin)) return false;
      if (text) texts.add(text);
      if (entry.origin) origins.add(entry.origin);
      return true;
    });
  }
  function openProductionTransfer(entry) {
    transferEntry = entry;
    options($("production-transfer-project"), app.projects.map(item => [item.id, item.title]), project.id);
    openDialog("production-transfer-dialog");
  }
  onForm("production-transfer-form", async () => {
    const target = $("production-transfer-project").value;
    const entry = transferEntry;
    if (target === project.id) {
      appendBatchDraft([entry]);
    } else {
      const endpoint = "/projects/" + target + "/production";
      const old = await api(endpoint);
      const incoming = uniqueEntries(old.entries, [entry]);
      if (incoming.length) await api(endpoint, {...old, entries:[...old.entries, ...incoming]});
      message(incoming.length ? "已将提示词加入「" + old.title + "」" : "该提示词已在目标项目中");
    }
    $("production-transfer-dialog").close();
  });
  async function openProductionImport(legacy = false) {
    const workspace = app;
    const target = project?.id;
    const list = await api("/originals");
    if (app !== workspace || target !== project?.id) return;
    const originals = new Map();
    async function original(id) {
      if (!originals.has(id)) originals.set(id, api("/projects/" + id + "/original"));
      try { return await originals.get(id); }
      catch (error) { originals.delete(id); throw error; }
    }
    $("production-originals").replaceChildren(...list.map(item => {
      const row = node("article");
      const details = node("details");
      const preview = node("pre");
      details.append(node("summary", "预览原稿"), preview);
      details.ontoggle = async () => {
        if (!details.open || preview.textContent) return;
        try { preview.textContent = (await original(item.id)).text; }
        catch (error) { if (error.name !== "AbortError") preview.textContent = error.message; }
      };
      row.append(checkbox(item.title, item.id), node("p", item.summary, "muted"), details);
      return row;
    }));
    if (!list.length) $("production-originals").append(node("p", "当前工作区暂无已保存原稿。", "muted"));
    $("production-import-selected").disabled = true;
    $("production-originals").onchange = () => { $("production-import-selected").disabled = !selected("production-originals").length; };
    $("production-import-selected").onclick = () => run(async () => {
      const records = await Promise.all(selected("production-originals").map(original));
      if (app !== workspace || target !== project?.id) return;
      appendBatchDraft(records.map(item => ({name:item.title, text:item.text, origin:item.origin, kind:"original", checked:true})));
      $("production-import-dialog").close();
    }, $("production-import-selected"));
    $("production-legacy-list").replaceChildren(...app.collections.map(item => {
      const row = node("article");
      const actions = node("div", undefined, "actions");
      const useSettings = checkbox("同时使用旧集合参数", item.id);
      actions.append(button("导入旧集合", async () => {
        const saved = await api("/collections/" + item.id);
        if (app !== workspace || target !== project?.id) return;
        appendBatchDraft(saved.entries.map(entry => ({...entry, kind:entry.kind || "legacy"})));
        if (useSettings.querySelector("input").checked && saved.settings) {
          generationDraft().refs.clear();
          applyGenerationSettings(saved.settings);
        }
        $("production-import-dialog").close();
      }), button("查看旧任务", async () => {
        $("production-import-dialog").close();
        await loadCollection(item.id);
      }));
      row.append(node("strong", item.title), useSettings, actions);
      return row;
    }));
    $("production-import-legacy").hidden = !app.collections.length;
    $("production-import-legacy").open = legacy;
    openDialog("production-import-dialog");
  }
  $("legacy-return").onclick = () => run(async () => {
    const target = project?.id || app.projects[0]?.id;
    if (target) await openProjectView(target, "render");
    else { useProjectGeneration(); showView("render", true); }
  });
  $("legacy-import").onclick = () => run(async () => {
    const target = project?.id || app.projects[0]?.id;
    if (!target) return openCreate("render");
    if (await openProjectView(target, "render")) await openProductionImport(true);
  });
  $("production-import-files").onclick = () => {
    $("production-import-dialog").close();
    $("generation-batch-files").click();
  };
  $("production-save").onclick = () => run(saveProduction, $("production-save"));
  $("generation-form").addEventListener("change", updateProductionState);
  $("render-create").onclick = () => openCreate("render");
  function generationDraft() {
    if (!generationDrafts.has(project.id)) generationDrafts.set(project.id, {entries:[], refs:new Map()});
    return generationDrafts.get(project.id);
  }
  function generationParameters() {
    return {project:renderId(), revision:activeCollection ? 1 : project?.head, platform:$("platform").value, account:$("account").value,
      model:$("model").value, ratio:$("ratio").value, size:$("size").value,
      duration:Number($("duration").value), count:Number($("count").value), schedule_mode:$("generation-schedule").value};
  }
  function promptPreview(label, text, note) {
    const detail = node("details", undefined, "generation-text");
    const letters = Array.from(text);
    const preview = letters.length > 72 ? letters.slice(0, 72).join("") + "…" : text;
    detail.append(node("summary", label + " · " + (preview || "未填写")),
      node("pre", text));
    if (note) detail.append(node("p", note, "muted"));
    return detail;
  }
  function drawSubmissionPreview(results = []) {
    if (!project || activeCollection) return;
    const label = $("generation-duration-label");
    label.textContent = $("duration-mode").value === "auto" ? "未识别时采用（秒）" : "片段时长（秒）";
    const entries = generationDraft().entries.flatMap((entry, index) => entry.checked === false ? []
      : [["文案 " + (index + 1), entry.text, results[index]]]);
    const region = $("generation-preview");
    const old = [...region.querySelectorAll("details")];
    region.replaceChildren(...(entries.length ? [node("strong", "本次实际提交的文案"),
      ...entries.map(([name, text, result], index) => {
        const detail = promptPreview(name, text, result?.error || result?.note);
        detail.open = old[index]?.querySelector("summary").textContent === detail.querySelector("summary").textContent
          && old[index].open;
        return detail;
      })] : []));
    $("generation-batch-rows").querySelectorAll("[data-duration]").forEach((output, index) => {
      const result = results[index];
      output.textContent = result?.error || result?.note || "";
      output.dataset.error = String(Boolean(result?.error));
      output.dataset.basis = result?.basis || "";
      output.dataset.seconds = result?.duration ?? "";
    });
  }
  function validEntryDuration(value) {
    return Number.isInteger(value) && value >= 1 && value <= app.max_duration_input;
  }
  function scheduleGenerationPreview() {
    if (!project || activeCollection) return;
    clearTimeout(generationPreviewTimer);
    const sequence = ++generationPreviewSequence;
    const status = $("generation-duration-status");
    status.hidden = true;
    drawSubmissionPreview();
    const entries = generationDraft().entries;
    const auto = $("duration-mode").value === "auto";
    $("generation-batch-rows").querySelectorAll(".generation-entry-duration").forEach(field => {
      field.hidden = !auto;
      field.querySelector("input").disabled = !auto || field.querySelector("select").value !== "manual";
    });
    const picked = entries.flatMap((entry, index) => entry.checked === false ? [] :
      [{text:entry.text, index, duration_override:entry.duration_override ?? null}]);
    const pending = picked.filter(entry => entry.text.trim());
    const quote = $("generation-quote");
    const ready = Boolean($("account").value) && picked.length > 0 && pending.length === picked.length;
    quote.disabled = true;
    updateProductionState();
    if (!pending.length) return;
    const results = entries.map(entry => entry.checked === false ? {note:"未勾选"} :
      entry.text.trim() ? {} : {error:"请填写这条文案，或移除该空条目"});
    const valid = pending.filter(({text, index, duration_override}) => {
      if (auto && duration_override !== null && !validEntryDuration(duration_override)) {
        results[index] = {error:"本条时长须为 1–" + app.max_duration_input + " 的整数秒"};
      } else if (Array.from(text).length > 16000) {
        results[index] = {error:"原稿超出 16000 字符，请调整这条文案"};
      }
      return !results[index]?.error;
    });
    drawSubmissionPreview(results);
    const params = {...generationParameters(), input_mode:"batch", duration_mode:$("duration-mode").value};
    generationPreviewTimer = setTimeout(async () => {
      try {
        for (let offset = 0; offset < valid.length && sequence === generationPreviewSequence; offset += 20) {
          const slice = valid.slice(offset, offset + 20);
          const found = await api("/duration-preview", {...params, entries:slice.map(item => item.text),
            entry_durations:slice.map(item => auto ? item.duration_override : null)});
          found.forEach((result, index) => { results[slice[index].index] = result; });
          if (sequence === generationPreviewSequence) drawSubmissionPreview(results);
        }
        if (sequence === generationPreviewSequence) quote.disabled = !ready || results.some(result => result?.error);
      } catch (error) {
        if (sequence !== generationPreviewSequence || error.name === "AbortError") return;
        status.textContent = "暂无法预估时长。打开确认单时会重新校验。";
        status.hidden = false;
        quote.disabled = !ready || results.some(result => result?.error);
      }
    }, 170);
  }
  function drawBatchDraft() {
    const {entries, importing, errors = [], status = ""} = generationDraft();
    const picked = entries.filter(entry => entry.checked !== false).length;
    $("generation-batch-summary").textContent = entries.length ? entries.length + " 条 · 已勾选 " + picked + " 条 · 共 "
      + (picked * Number($("count").value)) + " 份 · 确认后逐份排队" : "还没有文案。可导入文件、粘贴多条或添加一条。";
    $("generation-batch-all").disabled = !entries.length;
    $("generation-batch-all").checked = Boolean(picked) && picked === entries.length;
    $("generation-batch-all").indeterminate = picked > 0 && picked < entries.length;
    $("generation-batch-import").disabled = Boolean(importing);
    $("generation-batch-import-status").textContent = status;
    $("generation-batch-import-errors").hidden = !errors.length;
    $("generation-batch-import-errors").replaceChildren(...errors.map(error => node("li", error)));
    $("generation-batch-rows").replaceChildren(...entries.map((entry, index) => {
      const label = "文案 " + (index + 1);
      const row = node("article", undefined, "generation-draft");
      const head = node("div", undefined, "section-heading");
      const remove = button("移除", () => {
        generationDraft().entries.splice(index, 1);
        drawBatchDraft();
      });
      remove.setAttribute("aria-label", "移除" + label);
      const choose = checkbox(label + (entry.name ? " · " + entry.name : ""), String(index), entry.checked !== false);
      choose.querySelector("input").onchange = event => {
        entry.checked = event.target.checked;
        drawBatchDraft();
        $("generation-batch-rows").querySelectorAll("input[type=checkbox]")[index]?.focus({preventScroll:true});
      };
      head.append(choose, remove);
      const input = node("textarea");
      input.rows = 3;
      input.value = entry.text;
      input.setAttribute("aria-label", label);
      input.oninput = () => {
        entry.text = input.value;
        scheduleGenerationPreview();
      };
      const result = node("p", "", "muted");
      result.dataset.duration = "";
      const type = {original:"原稿", prompt:"生成提示词", legacy:"旧集合", file:"本地原稿"}[entry.kind];
      if (type) head.querySelector("label").append(node("small", " · " + type, "muted"));
      if (entry.warning) row.append(node("p", entry.warning, "notice"));
      row.append(head, input, entryDurationControls(entry, label, result), result);
      return row;
    }));
    scheduleGenerationPreview();
  }
  function entryDurationControls(entry, label, result) {
    const container = node("div", undefined, "generation-entry-duration");
    const mode = node("select");
    mode.setAttribute("aria-label", label + " 时长方式");
    options(mode, [["auto", "自动匹配"], ["manual", "手动调节"]], entry.duration_override == null ? "auto" : "manual");
    const field = node("label", undefined, "entry-duration-mode");
    field.append(node("span", "本条时长"), mode);
    const stepper = node("div", undefined, "entry-duration-stepper");
    const number = node("input");
    number.type = "number";
    number.inputMode = "numeric";
    number.min = "1";
    number.max = String(app.max_duration_input);
    number.step = "1";
    number.value = entry.duration_override ?? "";
    number.setAttribute("aria-label", label + " 时长（秒）");
    const down = node("button", "−");
    const up = node("button", "+");
    down.type = up.type = "button";
    down.setAttribute("aria-label", label + " 减少 1 秒");
    up.setAttribute("aria-label", label + " 增加 1 秒");
    const updateSteps = () => {
      const value = number.valueAsNumber;
      const valid = validEntryDuration(value);
      number.setAttribute("aria-invalid", String(!valid));
      down.disabled = !valid || value === 1;
      up.disabled = !valid || value === app.max_duration_input;
    };
    number.oninput = () => {
      entry.duration_override = validEntryDuration(number.valueAsNumber) ? number.valueAsNumber : number.value;
      updateSteps();
      scheduleGenerationPreview();
    };
    down.onclick = () => { number.stepDown(); number.oninput(); };
    up.onclick = () => { number.stepUp(); number.oninput(); };
    mode.onchange = () => {
      stepper.hidden = mode.value === "auto";
      if (stepper.hidden) {
        delete entry.duration_override;
        scheduleGenerationPreview();
        return;
      }
      if (!number.value) number.value = result.dataset.seconds || $("duration").value;
      number.oninput();
      number.focus();
    };
    stepper.hidden = mode.value === "auto";
    stepper.append(down, number, up, node("span", "秒"));
    container.append(field, stepper);
    updateSteps();
    return container;
  }
  function appendBatchDraft(entries) {
    const draft = generationDraft();
    const fresh = uniqueEntries(draft.entries, entries);
    draft.entries.push(...fresh);
    draft.status = "已加入 " + fresh.length + " 条" + (fresh.length < entries.length ? " · 跳过 " + (entries.length - fresh.length) + " 条重复文案" : "");
    drawBatchDraft();
  }
  $("generation-batch-all").onchange = event => {
    generationDraft().entries.forEach(entry => { entry.checked = event.target.checked; });
    drawBatchDraft();
  };
  $("generation-batch-add").onclick = () => run(() => {
    appendBatchDraft([{text:""}]);
    $("generation-batch-rows").querySelector("article:last-child textarea").focus();
  });
  $("generation-batch-split").onclick = () => run(() => {
    const input = $("generation-batch-paste");
    const entries = input.value.split(/\r?\n[ \t]*===下一条===[ \t]*\r?\n/).map(text => ({text}));
    if (entries.some(entry => !entry.text.trim())) throw new Error("分隔符两侧须有文案。当前粘贴内容已保留");
    appendBatchDraft(entries);
    input.value = "";
  });
  $("generation-batch-import").onclick = () => run(openProductionImport, $("generation-batch-import"));
  $("generation-batch-files").onchange = async event => {
    const files = [...event.target.files];
    event.target.value = "";
    if (!files.length || !app || !renderId()) return;
    const workspace = app;
    const projectId = renderId();
    const draft = generationDraft();
    if (draft.importing) return;
    draft.importing = true;
    draft.errors = [];
    const current = () => app === workspace && renderId() === projectId;
    draft.status = "正在读取 " + files.length + " 份文件…";
    drawBatchDraft();
    let accepted = 0;
    let duplicates = 0;
    for (const file of files) {
      if (app !== workspace) return;
      try {
        const entry = await api("/source-file?name=" + encodeURIComponent(file.name), file, true);
        if (app !== workspace) return;
        const fresh = uniqueEntries(draft.entries, [{text:entry.source, name:entry.name, kind:"file", warning:entry.warning}]);
        if (fresh.length) {
          draft.entries.push(fresh[0]);
          ++accepted;
        } else ++duplicates;
      } catch (error) {
        if (error.name === "AbortError" || app !== workspace) return;
        draft.errors.push(file.name + "：" + error.message);
      }
    }
    draft.importing = false;
    draft.status = "已加入 " + accepted + " 份文件" + (draft.errors.length ? " · " + draft.errors.length + " 份未加入" : "")
      + (duplicates ? " · 跳过 " + duplicates + " 份重复文案" : "");
    if (current()) drawBatchDraft();
  };
  $("duration-mode").onchange = $("duration").onchange = $("size").onchange = scheduleGenerationPreview;
  $("count").onchange = () => {
    if (project && !activeCollection) drawBatchDraft();
  };

  function drawRefs() {
    const contract = app?.platforms[$("platform").value];
    if (!contract) return;
    const available = assets.filter(item => item.use && contract.refs.includes(item.kind));
    const preferences = project && !activeCollection ? generationDraft().refs : null;
    const key = "production";
    const manual = preferences?.get(key);
    const productImages = available.filter(asset => asset.kind === "image" && asset.product_id === app.default_asset_product);
    const named = productImages.filter(asset => /^画板\s*1(?:\.png)?$/iu.test(asset.name.normalize("NFKC").trim()));
    const pinned = productImages.find(asset => asset.id === (app.default_generation_asset || productBoardId));
    const board = pinned || (!app.default_generation_configured && !productBoardId && named.length === 1 ? named[0] : null);
    if (board) productBoardId = board.id;
    const limit = contract.model_ref_limits?.[$("model").value] ?? contract.limit;
    const reused = suggestedRefs?.platform === $("platform").value ? suggestedRefs.ids : null;
    const reusable = reused && reused.length <= limit && reused.every(id => available.some(asset => asset.id === id));
    const initial = reusable ? reused : [...new Set([board?.id, ...(project?.assets || [])].filter(Boolean))]
      .filter(id => available.some(asset => asset.id === id)).slice(0, limit);
    const keep = new Set(manual || initial);
    if (initial.length) available.sort((left, right) => {
      const position = asset => initial.includes(asset.id) ? initial.indexOf(asset.id) : initial.length;
      return position(left) - position(right);
    });
    $("generation-reference-note").textContent = manual ? "保留了手动选择。"
      : reusable ? (project && generationDraft().settings ? "已加载项目参考素材，可修改。" : "沿用上次实际接单的参考素材，可修改。")
      : reused ? "原参考素材当前不可用，请核对已回退的选择。"
      : board ? "已默认选用产品图片「" + board.name + "」，可取消或替换。"
      : named.length > 1 && !app.default_generation_configured && !productBoardId ? "产品库有重复的「画板 1」图片，请手动选择。"
      : "当前找不到可用的产品图「画板 1」，可手动选择参考素材。";
    $("reference-list").replaceChildren(...available.map(asset => {
      const label = checkbox("", asset.id, keep.has(asset.id));
      const input = label.querySelector("input");
      input.onchange = () => {
        const remembered = new Set(preferences?.get(key) || initial);
        if (input.checked) remembered.add(asset.id);
        else remembered.delete(asset.id);
        preferences?.set(key, [...remembered]);
        $("generation-reference-note").textContent = "保留了手动选择。";
        updateProductionState();
      };
      if (asset.kind === "image") {
        const image = node("img");
        image.alt = "";
        image.loading = "lazy";
        image.src = base + "/assets/" + asset.id + "/thumbnail";
        image.onerror = () => { image.hidden = true; };
        label.append(image);
      }
      label.append(node("span", asset.name));
      return label;
    }));
    if (!available.length) $("reference-list").append(node("span", contract.limit
      ? "暂无该平台可引用的素材" : "这个平台的首版入口使用纯文本", "muted"));
    scheduleGenerationPreview();
  }
  function drawJobs() {
    const list = renderJobs();
    $("jobs").replaceChildren(...list.map(job => {
      const spec = job.spec;
      const card = node("article", undefined, "job");
      const head = node("div", undefined, "section-heading");
      head.append(node("h3", app.platforms[spec.platform].label + " · " + spec.account_label + " · " +
        (spec.mode === "mock" ? "模拟" : "真实") + " · " + job.items.filter(item => item.state === "succeeded").length +
        "/" + job.items.length + " 完成"),
        button("回查原任务", () => advance(job.id)));
      const original = spec.input_mode === "source";
      const batch = spec.input_mode === "batch";
      const scope = batch ? spec.shots.length + " 条文案 · " + job.items.length + " 份"
        : (original ? "原稿版本 " + spec.source_hash.slice(0, 10) : "脚本版本 " + spec.revision) + " · " + spec.duration + " 秒";
      card.append(head, node("p", scope + " · " + spec.model + " · " + spec.size + " · "
        + (spec.unknown_charge ? "费用未知，未设上限" : "预算 " + spec.budget + " 积分"), "muted"));
      if (original) {
        const source = node("details");
        source.className = "job-source";
        source.append(node("summary", "查看提交时的原稿"), node("pre", spec.shots[0].prompt));
        card.append(source);
      }
      if (batch) {
        const source = node("details", undefined, "job-source");
        source.append(node("summary", "查看每条提交时的文案"),
          ...spec.shots.map(shot => promptPreview(shot.timing + " · " + shot.duration + " 秒", shot.prompt, shot.duration_note)));
        card.append(source);
      }
      job.items.forEach(item => {
        const row = node("div", undefined, "item");
        const shot = spec.shots.find(candidate => candidate.id === item.shot);
        const label = (shot?.timing || "片段") + (batch && shot ? " · " + shot.duration + " 秒" : "") + " · 第 " + item.sample + " 份";
        const status = node("span", label + " · " + (statuses[item.state] || item.state)
          + (item.message ? " · " + item.message : ""));
        row.append(status);
        if (batch && item.state === "failed" && item.retry_safe) {
          row.append(button("仅重试本份", async () => {
            const terms = shot.unit_price == null ? "费用未知，可能扣费，无法保证积分上限"
              : "沿用原单份上限 " + shot.unit_price + " 积分";
            if (!window.confirm("确认仅重试「" + label + "」？" + terms + "。")) return;
            const workspace = app;
            const current = renderId();
            const value = await api("/jobs/" + job.id + "/retry/" + item.id,
              {confirm:true, attempt:item.attempt || 0});
            if (workspace !== app || current !== renderId()) return;
            setRenderJobs(renderJobs().map(entry => entry.id === value.id ? value : entry));
          }));
        }
        if (item.state === "succeeded") {
          const uri = base + "/jobs/" + job.id + "/media/" + item.id;
          const link = node("a", "下载", "button");
          link.href = uri + "?download=1";
          const title = (spec.mode === "mock" ? "模拟成片" : "平台成片") + " · " + label;
          const captionPath = "/jobs/" + job.id + "/subtitles/" + item.id;
          link.onclick = event => {
            event.preventDefault();
            run(() => downloadResult(link.href, outputPath(captionPath)));
          };
          const openResult = trigger => preview(title, "video", uri, link.href, trigger, captionPath);
          const cover = button("", () => openResult(cover));
          cover.className = "result-cover";
          cover.dataset.resultFocus = item.id + "-cover";
          cover.setAttribute("aria-label", "预览成片封面 " + label);
          const image = node("img");
          image.alt = "";
          image.loading = "lazy";
          image.decoding = "async";
          const fallback = node("span", "加载封面", "result-cover-fallback");
          fallback.setAttribute("aria-hidden", "true");
          image.onload = () => {
            cover.dataset.loaded = "true";
            fallback.hidden = true;
          };
          image.onerror = () => { image.hidden = true; fallback.textContent = "封面暂不可用"; };
          image.src = base + "/jobs/" + job.id + "/thumbnail/" + item.id;
          const play = node("span", undefined, "asset-play");
          play.append(icon("play"));
          cover.append(fallback, image, play);
          const previewButton = button("预览成片", () => openResult(previewButton));
          previewButton.dataset.resultFocus = item.id + "-button";
          const actions = node("div", undefined, "actions");
          actions.append(previewButton, link);
          const summary = node("div", undefined, "result-summary");
          summary.append(status, actions);
          row.classList.add("has-result");
          row.prepend(cover);
          row.append(summary);
        }
        card.append(row);
      });
      return card;
    }));
    if (!list.length) $("jobs").append(node("p", activeCollection ? "当前集合暂无生成任务" : "当前项目暂无生成任务", "muted"));
    if (view === "story") drawStage();
  }
  async function advance(id) {
    const current = renderId();
    const workspace = app;
    let value;
    try { value = await api("/jobs/" + id + "/advance", {}); }
    catch (error) {
      if (workspace !== app || current !== renderId()) return;
      throw error;
    }
    if (workspace !== app || current !== renderId()) return;
    setRenderJobs(renderJobs().map(job => job.id === id ? value : job));
  }
  const outputPath = captions => captions.replace("/subtitles/", "/subtitle-output/");
  function syncResultVideo(session) {
    const {output, preference} = session;
    const rendered = output?.state === "ready" && preference.visible && !preference.editing;
    const video = $("player");
    const desired = rendered ? session.src + "?subtitled=" + output.revision : session.src;
    const mismatched = !preference.editing && output?.revision > preference.revision;
    subtitleEditor.setBurned(Boolean(rendered || mismatched));
    $("download").setAttribute("aria-disabled", String(Boolean(preference.saving)
      || output?.state === "processing" || output?.state === "failed"));
    if (video.getAttribute("src") === desired) return;
    const position = video.currentTime;
    const autoplay = !video.paused;
    video.addEventListener("loadedmetadata", () => {
      if (session !== resultPreview || video.getAttribute("src") !== desired) return;
      video.currentTime = Math.min(position, Math.max(0, video.duration - .002));
      if (autoplay) video.play().catch(() => {});
    }, {once:true});
    video.src = desired;
  }
  function applySubtitleOutput(session, output) {
    if (session !== resultPreview || (output.revision ?? 0) < (session.output?.revision ?? 0)) return;
    session.output = output;
    const status = $("subtitle-output-state");
    status.textContent = output.state === "processing" ? "正在将已保存字幕压入成片。"
      : output.state === "ready" ? "硬字幕成片已就绪，原声已保留。" : output.error || "";
    status.hidden = !status.textContent;
    $("subtitle-output-retry").hidden = output.state !== "failed";
    syncResultVideo(session);
  }
  async function refreshSubtitleOutput(session, retry = false) {
    const request = ++session.request;
    try {
      const output = await api(session.path, retry ? {retry:true} : undefined);
      if (request === session.request) applySubtitleOutput(session, output);
    } catch (error) {
      if (session !== resultPreview || request !== session.request || error.name === "AbortError") return;
      $("subtitle-output-state").textContent = error.message;
      $("subtitle-output-state").hidden = false;
    }
  }
  async function downloadResult(href, path) {
    if (resultPreview?.path === path && resultPreview.preference.saving) {
      $("subtitle-output-state").textContent = "正在保存最新字幕，请稍后下载。";
      $("subtitle-output-state").hidden = false;
      return;
    }
    const workspace = app;
    const scope = renderId();
    const status = await api(path);
    if (workspace !== app || scope !== renderId()) return;
    if (status.state === "processing" || status.state === "failed") {
      if (resultPreview?.path === path) applySubtitleOutput(resultPreview, status);
      else message(status.error || "字幕正在压制，完成后可下载。进度可在成片弹窗查看。", Boolean(status.error));
      return;
    }
    const download = node("a");
    download.href = href;
    download.download = "";
    document.body.append(download);
    download.click();
    download.remove();
  }
  function preview(title, kind, src, download, trigger, captionPath) {
    const dialog = $("media-dialog");
    if (captionPath) {
      resultPreview = {src, path:outputPath(captionPath), preference:{visible:true, editing:false}, request:0};
      const session = resultPreview;
      refreshSubtitleOutput(session);
      session.poll = setInterval(() => refreshSubtitleOutput(session), 1700);
    }
    dialog.toggleAttribute("data-result", Boolean(trigger));
    mediaTrigger = trigger?.dataset.resultFocus;
    $("media-title").textContent = title;
    $("media-error").hidden = true;
    $("player").hidden = kind !== "video";
    if (captionPath) $("player").setAttribute("controlslist", "nofullscreen");
    else $("player").removeAttribute("controlslist");
    $("image-preview").hidden = kind !== "image";
    $(kind === "video" ? "player" : "image-preview").src = src;
    $("download").hidden = !download;
    $("download").textContent = trigger ? "下载成片" : "下载原件";
    if (download) $("download").href = download;
    $("download").onclick = captionPath ? event => {
      event.preventDefault();
      if (resultPreview) run(() => downloadResult(download, outputPath(captionPath)));
    } : null;
    subtitleEditor.open(captionPath);
    openDialog("media-dialog");
    dialog.scrollTop = 0;
    if (trigger) $("player").play().catch(() => { /* The native play control remains available. */ });
  }
  function stopPreview(restoreFocus) {
    if (resultPreview) clearInterval(resultPreview.poll);
    resultPreview = undefined;
    $("subtitle-output-state").hidden = $("subtitle-output-retry").hidden = true;
    $("download").removeAttribute("aria-disabled");
    subtitleEditor.reset();
    $("player").pause();
    $("player").removeAttribute("src");
    $("player").load();
    $("image-preview").removeAttribute("src");
    $("download").removeAttribute("href");
    if (restoreFocus && mediaTrigger) {
      $("jobs").querySelector('[data-result-focus="' + mediaTrigger + '"]')?.focus({preventScroll:true});
    }
    mediaTrigger = undefined;
  }
  function closePreview(restoreFocus = false) {
    if (!$("media-dialog").open) return;
    if (restoreFocus && !subtitleEditor.canClose()) return;
    $("media-dialog").close();
    stopPreview(restoreFocus);
  }
  $("subtitle-output-retry").onclick = () => {
    if (resultPreview) refreshSubtitleOutput(resultPreview, true);
  };
  $("media-dialog").oncancel = event => { event.preventDefault(); closePreview(true); };
  $("media-dialog").onclose = () => {
    if (!$("media-dialog").open && ($("player").hasAttribute("src") || $("image-preview").hasAttribute("src"))) stopPreview(false);
  };
  for (const id of ["player", "image-preview"]) $(id).onerror = () => {
    if ($("media-dialog").open && $(id).hasAttribute("src")) $("media-error").hidden = false;
  };
  document.querySelectorAll("[data-close]").forEach(control => {
    const dialog = control.closest("dialog");
    control.onclick = () => { if (dialog.id === "media-dialog") closePreview(true); else dialog.close(); };
  });
  $("platform").onchange = platformChanged;
  $("model").onchange = () => { modelChanged(); drawRefs(); };
  $("account").onchange = () => { accountChanged(); scheduleGenerationPreview(); };
  $("reload-assets").onclick = () => run(refreshAssets, $("reload-assets"));
  let createDestination = "render";
  const openCreate = next => {
    if (!canLeave()) return;
    if (next === "render" && !canLeaveProduction()) return;
    createDestination = next;
    if (!$("title").value) $("title").value = app.default_project_title;
    openDialog("create-dialog");
  };
  $("new-project").onclick = () => openCreate("render");
  document.querySelectorAll("[data-new-project]").forEach(control => { control.onclick = () => openCreate("story"); });
  $("save").onclick = () => run(async () => {
    await changeProject("save", {shots});
    message("脚本已保存");
  }, $("save"));
  $("add-shot").onclick = () => {
    if (shots.length >= 20) return message("最多添加 20 个镜头", true);
    const id = newId();
    shots.push({id, timing:"", visual:"", dialogue:"", prompt:""});
    activeShot = id;
    stageChoice = "";
    dirty = true;
    drawShots();
    $("shot-edit").querySelector("input").focus();
  };
  $("rewrite-shot").onclick = () => run(() => {
    if (dirty) throw new Error("请先保存当前脚本，再重制此镜头");
    shotId = activeShot;
    $("rewrite-form").reset();
    $("rewrite-real").checked = Boolean(app.text_live);
    rewriteModeChanged();
    openDialog("rewrite-dialog");
  }, $("rewrite-shot"));
  $("legacy-shot-transfer").onclick = () => run(() => {
    if (dirty) throw new Error("请先保存当前分镜");
    const shot = shots.find(item => item.id === activeShot);
    if (!shot) return;
    useProjectGeneration();
    appendBatchDraft([{name:shot.timing || "旧版分镜", text:[shot.prompt, shot.visual, shot.dialogue].join("\n"), kind:"prompt"}]);
    showView("render", true);
  });
  function openSource() {
    if (dirty) throw new Error("请先保存已编辑的旧版分镜");
    $("source-text").value = project.source;
    $("source-text-status").textContent = "TXT、MD、DOCX、文字版 PDF";
    openDialog("source-dialog");
  }
  $("edit-source").onclick = () => run(openSource, $("edit-source"));
  onForm("source-form", async () => {
    await changeProject("source", {source:$("source-text").value, source_hash:project.source_hash});
    $("source-dialog").close();
    $("happywan-source").checked = Boolean(project.custom_source || shots.length);
    message("原稿已保存");
  });
  $("delete-shot").onclick = () => {
    if (shots.length <= 1) return;
    const index = shots.findIndex(shot => shot.id === activeShot);
    shots.splice(index, 1);
    activeShot = shots[Math.min(index, shots.length - 1)].id;
    stageChoice = "";
    dirty = true;
    drawShots();
  };
  $("history-button").onclick = () => {
    if (dirty) return message("请先保存当前脚本，再对照版本", true);
    options($("history-select"), project.versions.map(version => [version.number, "版本 " + version.number]),
      project.versions[1]?.number || project.head);
    drawComparison();
    openDialog("history-dialog");
  };
  $("history-select").onchange = drawComparison;
  $("restore").onclick = () => run(async () => {
    await changeProject("restore", {number:Number($("history-select").value)});
    $("history-dialog").close();
    message("已恢复并保存为新版本");
  });
  $("account-status").onclick = () => run(async () => {
    const result = await api("/account-status", {account:$("account").value});
    $("account-note").textContent = [statuses[result.state] || result.state || "检查失败",
      result.balance == null ? "" : result.balance + " 积分", result.scope, result.detail || result.error].filter(Boolean).join(" · ");
  }, $("account-status"));
  $("reload-jobs").onclick = () => run(async () => {
    const current = renderId();
    const list = await api("/projects/" + current + "/jobs");
    if (current === renderId()) setRenderJobs(list);
  }, $("reload-jobs"));
  $("logout").onclick = () => run(async () => {
    if (!canLeave() || !canLeaveProduction()) return;
    await api("/logout", {});
    history.replaceState(null, "", workspaceLocation());
    clearWorkspace();
    location.reload();
  }, $("logout"));
  $("switch-person").onclick = () => run(async () => {
    await loadPeople("switch-people");
    openDialog("people-dialog");
  }, $("switch-person"));
  for (const field of ["new-source", "source-text"]) {
    const text = $(field);
    const file = $(field + "-file");
    const pick = $(field + "-import");
    const status = $(field + "-status");
    const dialog = text.closest("dialog");
    const save = dialog.querySelector('[type="submit"]');
    let sequence = 0;
    const instructions = "TXT、MD、DOCX、文字版 PDF";
    pick.onclick = () => file.click();
    dialog.addEventListener("close", () => {
      ++sequence;
      file.value = "";
      pick.disabled = false;
      save.disabled = false;
      status.textContent = instructions;
    });
    file.onchange = async () => {
      const selected = file.files[0];
      file.value = "";
      if (!selected) return;
      const stamp = ++sequence;
      const workspace = app;
      const projectId = project?.id;
      pick.disabled = true;
      save.disabled = true;
      status.textContent = "正在读取原稿文件…";
      try {
        const result = await api("/source-file?name=" + encodeURIComponent(selected.name), selected, true);
        if (stamp !== sequence || !dialog.open || workspace !== app || project?.id !== projectId) return;
        if (text.value && !window.confirm("用文件正文替换当前编辑框的内容？保存前不会改动项目。")) {
          status.textContent = "已保留当前正文。";
          return;
        }
        text.value = result.source;
        status.textContent = result.name + " · " + Array.from(result.source).length + " 字符，可编辑"
          + (result.warning ? " · " + result.warning : "");
      } catch (error) {
        if (stamp === sequence && dialog.open && workspace === app && error.name !== "AbortError") {
          status.textContent = "未替换正文：" + error.message;
        }
      } finally {
        if (stamp === sequence) pick.disabled = save.disabled = false;
      }
    };
  }
  onForm("create-form", async () => {
    const workspace = app;
    const detail = await api("/projects", {title:$("title").value, brief:$("new-brief").value, source:$("new-source").value});
    if (workspace !== app) return;
    workspace.projects.unshift(detail);
    await loadProject(detail.id);
    $("create-form").reset();
    $("create-dialog").close();
    if (createDestination === "render") useProjectGeneration();
    showView(createDestination, true);
  });
  function rewriteModeChanged() {
    const real = app?.text_live && $("rewrite-real").checked;
    $("rewrite-pricing").hidden = !real;
    $("rewrite-consent").required = Boolean(real);
    $("rewrite-budget").required = Boolean(real);
    $("rewrite-submit").textContent = real ? "确认一次 DeepSeek 改写" : "记录重制要求";
  }
  $("rewrite-real").onchange = rewriteModeChanged;
  onForm("rewrite-form", async () => {
    const real = app.text_live && $("rewrite-real").checked;
    await changeProject("rewrite", {shot:shotId, instruction:$("rewrite-note").value,
      mode:real ? "deepseek" : "local", output_tokens:Number($("rewrite-budget").value), confirm:$("rewrite-consent").checked});
    $("rewrite-dialog").close();
  });
  function selectUploadFiles(files) {
    uploadFilesSelected = [...files];
    $("upload-selection").textContent = uploadFilesSelected.length
      ? "已选 " + uploadFilesSelected.length + " 个文件 · " + uploadFilesSelected.map(file => file.name).join("、")
      : "支持 JPG、PNG 和 MP4，单个文件最大 50 MB";
    $("asset-upload-submit").disabled = !uploadFilesSelected.length || Boolean(activeBatch);
  }
  function openUpload(files = []) {
    if (activeBatch) throw new Error("请等当前上传批次结束");
    uploadTarget = assetFolder;
    $("upload-destination").textContent = "上传到 " + folderName(uploadTarget);
    $("asset-upload").reset();
    $("basic-label").hidden = !app.manage || !uploadTarget;
    $("asset-visibility").value = uploadTarget ? "shared" : "private";
    selectUploadFiles(files);
    openDialog("upload-dialog");
  }
  for (const id of ["open-upload", "drop-assets"]) $(id).onclick = () => run(() => openUpload());
  $("choose-upload-files").onclick = () => $("asset-file").click();
  $("asset-file").onchange = () => selectUploadFiles($("asset-file").files);
  for (const id of ["drop-assets", "choose-upload-files"]) {
    const target = $(id);
    target.ondragover = event => {
      if (!event.dataTransfer.types.includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      target.classList.add("is-dragging");
    };
    target.ondragleave = () => target.classList.remove("is-dragging");
    target.ondrop = event => {
      event.preventDefault();
      target.classList.remove("is-dragging");
      const files = [...event.dataTransfer.files];
      if (!files.length) return;
      run(() => id === "drop-assets" ? openUpload(files) : selectUploadFiles(files));
    };
  }
  function currentBatch() {
    const matching = batches.filter(batch => batch.product === assetFolder);
    return matching.find(batch => batch.id === folderBatch.get(assetFolder)) || matching[0];
  }
  function batchCounts(batch) {
    return {done:batch.items.filter(item => item.state === "done").length,
      failed:batch.items.filter(item => item.state === "failed").length};
  }
  function drawUploadBatch() {
    const batch = currentBatch();
    const other = batches.find(item => item.product !== assetFolder && item === activeBatch)
      || batches.find(item => item.product !== assetFolder);
    $("upload-other").hidden = !other;
    if (other) $("upload-other").textContent = other.destination + " · " +
      (other === activeBatch ? "上传中" : "查看上传批次");
    $("upload-batch").hidden = !batch;
    $("open-upload").disabled = Boolean(activeBatch);
    $("asset-upload-submit").disabled = Boolean(activeBatch) || !uploadFilesSelected.length;
    if (!batch) {
      $("upload-items").replaceChildren();
      $("upload-summary").textContent = "";
      return;
    }
    const {done, failed} = batchCounts(batch);
    $("upload-toggle").setAttribute("aria-expanded", String(batch.expanded));
    $("upload-detail").hidden = !batch.expanded;
    $("upload-retry").hidden = Boolean(activeBatch) || !failed;
    const matching = batches.filter(item => item.product === assetFolder);
    options($("upload-history"), matching.map((item, index) =>
      [item.id, "批次 " + (matching.length - index) + " · " + item.time + " · " + item.items.length + " 个文件"]), batch.id);
    $("upload-history").hidden = matching.length < 2;
    $("upload-summary").textContent = batch.destination + " · " + app.visibility[batch.visibility] + " · 共 " +
      batch.items.length + " 个 · 成功 " + done + " · 失败 " + failed;
    const labels = {pending:"等待上传", uploading:"上传中", done:"已上传", failed:"上传失败"};
    $("upload-items").replaceChildren(...batch.items.map(item => {
      const row = node("li");
      row.dataset.state = item.state;
      const filename = node("span", item.name);
      filename.title = item.name;
      row.append(filename, node("span", labels[item.state] + (item.error ? " · " + item.error : "")));
      if (item.state === "failed" && !activeBatch) {
        const retry = button("重试", () => uploadFiles(batch, [item]));
        retry.className = "compact-button";
        retry.setAttribute("aria-label", "重试 " + item.name);
        row.append(retry);
      }
      return row;
    }));
  }
  async function uploadFiles(batch, items) {
    if (!batch || activeBatch || switching || !batches.includes(batch)) return;
    activeBatch = batch;
    drawUploadBatch();
    try {
      for (const item of items) {
        if (switching || activeBatch !== batch || app?.context !== batch.context) return;
        item.state = "uploading";
        item.error = "";
        drawUploadBatch();
        try {
          const query = new URLSearchParams({name:item.name, product_id:batch.product, visibility:batch.visibility,
            basic:batch.basic ? "1" : "0", upload_id:item.id});
          await api("/assets?" + query, item.file, true);
          item.state = "done";
          item.file = undefined;
        } catch (error) {
          if (switching || activeBatch !== batch || error.name === "AbortError") return;
          item.state = "failed";
          item.error = error instanceof TypeError ? "网络请求中断，可重试" : error.message;
        }
      }
      if (!switching && activeBatch === batch && app?.context === batch.context) await refreshAssets();
    } finally {
      if (activeBatch === batch) activeBatch = undefined;
      if (!switching) drawUploadBatch();
    }
  }
  onForm("asset-upload", async () => {
    if (activeBatch) return;
    const files = uploadFilesSelected;
    if (!files.length) return;
    const batch = {
      id:newId(), time:new Date().toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit"}),
      context:app.context, product:uploadTarget, destination:folderName(uploadTarget), expanded:true,
      visibility:$("asset-visibility").value, basic:!$("basic-label").hidden && $("asset-basic").checked,
      items:files.map(file => ({id:newId(), file, name:file.name, state:"pending"})),
    };
    batches.unshift(batch);
    folderBatch.set(batch.product, batch.id);
    uploadFilesSelected = [];
    $("upload-dialog").close();
    await uploadFiles(batch, batch.items);
  });
  $("upload-toggle").onclick = () => {
    const batch = currentBatch();
    if (!batch) return;
    batch.expanded = !batch.expanded;
    drawUploadBatch();
  };
  $("upload-history").onchange = () => { folderBatch.set(assetFolder, $("upload-history").value); drawUploadBatch(); };
  $("upload-other").onclick = () => {
    const other = batches.find(batch => batch.product !== assetFolder && batch === activeBatch)
      || batches.find(batch => batch.product !== assetFolder);
    if (other) chooseAssetFolder(other.product);
  };
  $("upload-retry").onclick = () => run(() => {
    const batch = currentBatch();
    if (batch) return uploadFiles(batch, batch.items.filter(item => item.state === "failed"));
  }, $("upload-retry"));
  function invalidateStudio() {
    ++studioEpoch;
    studioDraft = undefined;
    $("studio-download").disabled = $("studio-quote").disabled = true;
    $("studio-status").textContent = "";
    $("studio-preview").textContent = "";
    $("studio-preview").hidden = true;
  }
  function drawStudio() {
    const accounts = app.accounts.filter(item => item.platform === "vidu" && availableVideoAccount(item));
    const selectedAccount = $("studio-account").value || accounts.find(item => item.mode === "live")?.id;
    options($("studio-account"), [["", accounts.length ? "请选择账号" : "暂无可用账号"],
      ...accounts.map(item => [item.id, item.label])], selectedAccount);
    const images = assets.filter(item => item.kind === "image" && item.use);
    const priorCount = studioRefs.length;
    studioRefs = studioRefs.filter(id => images.some(item => item.id === id));
    if (studioRefs.length !== priorCount) invalidateStudio();
    $("studio-refs").replaceChildren(...images.map(image => {
      const element = checkbox(image.name, image.id, studioRefs.includes(image.id));
      element.querySelector("input").onchange = event => {
        studioRefs = event.target.checked ? [...studioRefs, image.id] : studioRefs.filter(id => id !== image.id);
        invalidateStudio();
        $("studio-ref-order").textContent = studioRefs.map((id, index) => `pn${index + 1} ${images.find(item => item.id === id).name}`).join(" → ");
      };
      return element;
    }));
    $("studio-ref-order").textContent = studioRefs.map((id, index) => `pn${index + 1} ${images.find(item => item.id === id).name}`).join(" → ");
  }
  for (const [buttonId, field] of [["studio-use-source", "source"], ["studio-use-topic", "brief"]]) {
    $(buttonId).onclick = () => run(() => {
      if (!project[field]) throw new Error("当前项目未填写该内容");
      $("studio-prompt").value = project[field];
      invalidateStudio();
    }, $(buttonId));
  }
  $("vidu-studio-form").addEventListener("input", event => {
    if (event.target.id !== "studio-account") invalidateStudio();
  });
  onForm("vidu-studio-form", async () => {
    if (dirty) throw new Error("请先保存脚本");
    const key = project.id;
    const epoch = studioEpoch;
    const settings = {project:key, revision:project.head, source_hash:project.source_hash, model:"3.4",
      group:$("studio-group").value, prompt:$("studio-prompt").value, refs:[...studioRefs],
      ratio:$("studio-ratio").value, size:$("studio-size").value, duration:Number($("studio-duration").value),
      count:Number($("studio-count").value), schedule_mode:$("studio-mode").value};
    const preview = await api("/projects/" + key + "/vidu-studio", settings);
    if (epoch !== studioEpoch || project?.id !== key || project.head !== settings.revision || project.source_hash !== settings.source_hash) return;
    studioDraft = {settings, ...preview};
    $("studio-status").textContent = preview.ready ? "已生成离线预演和作业单" : "草稿已预演，绑定图片后可查平台报价";
    $("studio-preview").textContent = preview.job.prompt;
    $("studio-preview").hidden = false;
    $("studio-download").disabled = false;
    $("studio-quote").disabled = !preview.ready;
  });
  $("studio-download").onclick = () => {
    if (!studioDraft) return;
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([JSON.stringify(studioDraft.job, null, 2)], {type:"application/json"}));
    link.download = app.product_name + "-vidu-studio-job.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  };
  $("studio-quote").onclick = () => run(async () => {
    if (!studioDraft?.ready) return;
    if (!$("studio-account").value) throw new Error("请选择一个已授权的 Vidu 账号");
    const {settings} = studioDraft;
    const request = {...settings, account:$("studio-account").value,
      studio:{group:settings.group, prompt:settings.prompt, source_hash:settings.source_hash,
        preview_hash:studioDraft.preview_hash}};
    const value = await api("/plans", request);
    if (project?.id === settings.project && studioDraft?.settings === settings) showPlan(value);
  }, $("studio-quote"));
  onForm("generation-form", async () => {
    if (!$("account").value) throw new Error("请先选择可用的制作账号");
    const workspace = app;
    const current = renderId();
    const before = JSON.stringify(productionSnapshot());
    const saved = await saveProduction();
    if (!saved || workspace !== app || current !== renderId()) return;
    if (before !== JSON.stringify(productionSnapshot())) throw new Error("制作清单有新的修改，请重新核价");
    const payload = {production_project:current, production_revision:saved.revision,
      transient:$("transient").checked, mock_one_failure:$("batch-failure").checked};
    let value;
    try { value = await api("/plans", payload); }
    catch (error) {
      if (workspace !== app || current !== renderId()) return;
      throw error;
    }
    if (workspace === app && current === renderId()) {
      if (before !== JSON.stringify(productionSnapshot())) throw new Error("文案或参数已更改，请重新核价");
      showPlan(value);
    }
  });
  function showPlan(value) {
    plan = value;
    const spec = plan.spec;
    const original = spec.input_mode === "source";
    const batch = spec.input_mode === "batch";
    const price = plan.price === null ? "报价未知" : "预计 " + plan.price + " 积分";
    const fallback = spec.shots.filter(shot => shot.duration_basis === "fallback").map(shot => shot.timing);
    $("plan-summary").replaceChildren(node("p", app.platforms[spec.platform].label + " · " + spec.account_label +
      " · " + (spec.mode === "mock" ? "受控模拟" : "真实平台") + " · " + price),
    node("p", spec.model + " · " + spec.ratio + " · " + spec.size + (batch ? "" : " · " + spec.duration + " 秒") +
      (spec.schedule_mode === "nopeak" ? " · 普通闲时" : "")),
    node("p", spec.title + (batch ? " · " + spec.shots.length + " 条文案 · 每条 " + spec.count + " 份"
      : original ? " · 原稿版本 " + spec.source_hash.slice(0, 10) + " · 原稿全文"
      : " · 脚本版本 " + spec.revision + " · " + spec.shots.length + " 个镜头") + " · 共 " + plan.quantity + " 份"),
    node("p", "参考素材：" + (spec.refs.map(ref => ref.name).join("、") || "无")),
    ...(fallback.length ? [node("p", fallback.join("、") + "未识别到可靠时长，将使用统一兜底 " +
      spec.duration + " 秒。可返回逐条调整。", "notice")] : []),
    ...(original && spec.duration_note ? [node("p", spec.duration_note, spec.duration_basis === "fallback" ? "notice" : "muted")] : []),
    node("p", plan.balance == null ? "" : "该账号可查询余额 " + plan.balance + " 积分", "muted"),
    node("p", plan.reason || "", "muted"));
    $("plan-prompts").textContent = spec.shots.map(shot => shot.raw ? shot.prompt
      : [shot.timing, shot.prompt, shot.visual, shot.dialogue].join("\n")).join("\n\n");
    $("plan-content-title").textContent = original ? "查看本次将提交的完整原稿" : "查看将使用的镜头提示词";
    $("plan-content").hidden = batch;
    $("plan-content").open = original;
    $("plan-batch").hidden = !batch;
    $("plan-batch").replaceChildren(...(batch ? spec.shots.map(shot => {
      const amount = shot.unit_price == null ? "费用未知" : (shot.unit_price * spec.count) + " 积分";
      return promptPreview(shot.timing + " · " + shot.duration + " 秒 · " + spec.count + " 份 · " + amount,
        shot.prompt, [shot.duration_note, shot.quote_note].filter(Boolean).join(" · "));
    }) : []));
    $("budget").value = plan.price === null ? "" : String(plan.price);
    $("budget-field").hidden = Boolean(plan.unknown_charge);
    $("budget").disabled = Boolean(plan.unknown_charge);
    $("consent").checked = false;
    $("plan-official").hidden = !plan.official_url;
    $("plan-copy-prompts").hidden = !plan.official_url || spec.platform !== "libtv";
    if (plan.official_url) $("plan-official").href = plan.official_url;
    else $("plan-official").removeAttribute("href");
    $("consent-label").textContent = plan.unknown_charge
      ? "我确认使用本人 LibTV 账号，仅提交本次所列内容和数量。我知道费用未知，可能扣费且无法保证积分上限。"
      : spec.mode === "live"
      ? "我确认提交到第三方，按本次账号、镜头、素材、数量和预算计费"
      : "我确认模拟范围、账号、素材和数量";
    $("confirm-submit").textContent = plan.unknown_charge ? "确认未知费用并提交" : "确认提交";
    $("confirm-submit").disabled = !plan.can_submit;
    openDialog("confirm-dialog");
  }
  $("plan-copy-prompts").onclick = () => run(() => copyPrompt(plan.spec.shots
    .map(shot => shot.raw ? shot.prompt : [shot.prompt, shot.visual, shot.dialogue].join("\n")).join("\n\n")), $("plan-copy-prompts"));
  onForm("confirm-form", async () => {
    if (!plan?.can_submit) return;
    const workspace = app;
    const projectId = renderId();
    const job = await api("/jobs", {plan:plan.id, budget:plan.unknown_charge ? null : Number($("budget").value),
      confirm:$("consent").checked, unknown_charge:Boolean(plan.unknown_charge)});
    if (workspace !== app || projectId !== renderId()) return;
    setRenderJobs([job, ...renderJobs().filter(item => item.id !== job.id)]);
    $("confirm-dialog").close();
    $("job-panel").scrollIntoView({block:"nearest"});
  });
  setInterval(async () => {
    if (loading || polling || switching || !renderId() || document.hidden) return;
    const pending = renderJobs().filter(job => job.items.some(item => ["queued", "confirmed", "running", "submitting", "checking"].includes(item.state)));
    if (!pending.length) return;
    polling = true;
    try { for (const job of pending) await advance(job.id); }
    catch (error) { if (!switching && error.name !== "AbortError") console.warn("生成任务自动回查暂不可用"); }
    finally { polling = false; }
  }, 3600);
  run(start);
})();
