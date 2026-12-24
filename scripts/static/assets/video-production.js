(() => {
  "use strict";
  const base = "/api/video-production";
  const $ = id => document.getElementById(id);
  const fields = {timing:"时间", visual:"画面与动作", dialogue:"对白与字幕", prompt:"生成提示词"};
  const statuses = {queued:"排队", running:"进行中", checking:"正在回查", submitting:"正在提交", succeeded:"已完成",
    query_error:"可续查", failed:"失败", unknown:"待核对原提交", connected:"授权有效", expired:"授权过期",
    not_logged_in:"未登录", unconnected:"未连接", scope_limited:"权限受限", unavailable:"服务不可用", mock:"模拟账号"};
  let app, project, shots = [], assets = [], jobs = [], plan, shotId, dirty = false, loading = false;
  let selection = 0, polling = false, switching = false;
  let requests = new AbortController();
  const selectionKey = "video-production.selection-change";

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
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
      throw error;
    }
    return value;
  }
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
    return !dirty || window.confirm("当前有未保存的脚本编辑，确定放弃？");
  }
  async function start() {
    try {
      app = await api("/bootstrap");
    } catch (error) {
      if (error.status !== 401) throw error;
      const auth = await api("/auth");
      $("signin").hidden = false;
      $("signin-link").hidden = !auth.oauth;
      if (auth.selection) {
        $("signin-note").textContent = "选择飞书人员进入对应工作区。内网选人模式使用模拟平台账号。";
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
    $("basic-label").hidden = !app.manage;
    $("live-state").textContent = app.live ? "真实生成可用，需账号授权" : "当前仅模拟生成";
    $("rewrite-mode").textContent = app.text_live ? "调用文本服务，仅更新选中镜头。" : "本地模式会把重制要求写入该镜头提示词，不调用文本模型。";
    options($("asset-visibility"), Object.entries(app.visibility), "private");
    options($("platform"), Object.entries(app.platforms).map(([key, value]) => [key, value.label]));
    options($("ratio"), app.ratios, "9:16");
    platformChanged();
    drawProjects();
    await refreshAssets();
    if (app.projects.length) await loadProject(app.projects[0].id);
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
    requests.abort();
    $("workspace").hidden = true;
    $("identity").textContent = "";
    for (const id of ["projects", "shots", "asset-list", "scope", "reference-list", "jobs", "comparison",
      "project-title", "source", "brief", "rules", "plan-summary", "plan-prompts"]) $(id).replaceChildren();
    document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
    app = project = plan = undefined;
    shots = assets = jobs = [];
  }
  async function selectPerson(id) {
    if (switching || !canLeave()) return;
    clearWorkspace();
    try {
      const response = await fetch(base + "/select", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({id})});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "人员选择失败");
      localStorage.setItem(selectionKey, String(Date.now()));
      location.replace("/video-production");
    } catch (error) {
      requests = new AbortController();
      switching = false;
      await start();
      throw error;
    }
  }
  addEventListener("storage", event => {
    if (event.key !== selectionKey || switching) return;
    clearWorkspace();
    location.reload();
  });
  function drawProjects() {
    $("projects").replaceChildren(...app.projects.map(item => {
      const action = button(item.title, () => { if (canLeave()) return loadProject(item.id); });
      action.className = "project-button";
      action.setAttribute("aria-current", String(item.id === project?.id));
      return action;
    }));
    if (!app.projects.length) $("projects").append(node("p", "从模板新建第一个项目", "muted"));
  }
  async function loadProject(id) {
    const operation = ++selection;
    loading = true;
    try {
      const [detail, list] = await Promise.all([api("/projects/" + id), api("/projects/" + id + "/jobs")]);
      if (operation !== selection) return;
      jobs = list;
      showProject(detail);
      drawJobs();
    } finally { if (operation === selection) loading = false; }
  }
  function showProject(detail) {
    project = detail;
    shots = project.versions[0].shots.map(shot => ({...shot}));
    dirty = false;
    $("editor").hidden = $("generation").hidden = $("job-panel").hidden = false;
    $("project-title").textContent = project.title;
    $("revision-label").textContent = "版本 " + project.head;
    $("brief").textContent = project.brief ? "项目简述：" + project.brief : "项目简述未填写";
    $("rules").replaceChildren(...project.rules.map(rule => node("li", rule)));
    $("source").textContent = project.source;
    drawProjects();
    drawShots();
    drawScope();
    drawAssets();
  }
  function drawShots() {
    $("shots").replaceChildren(...shots.map((shot, index) => {
      const card = node("article", undefined, "shot");
      const heading = node("div", undefined, "section-heading");
      const actions = node("div", undefined, "actions");
      actions.append(button("重制此镜头", () => {
        if (dirty) throw new Error("请先保存当前脚本，再重制此镜头");
        shotId = shot.id;
        $("rewrite-note").value = "";
        openDialog("rewrite-dialog");
      }), button("删除镜头", () => {
        if (shots.length <= 1) throw new Error("至少保留一个镜头");
        shots.splice(index, 1);
        dirty = true;
        drawShots();
      }));
      heading.append(node("h3", "镜头 " + (index + 1)), actions);
      const edit = node("div", undefined, "shot-fields");
      Object.entries(fields).forEach(([key, label]) => {
        const wrap = node("label", label);
        const input = node(key === "timing" ? "input" : "textarea");
        input.value = shot[key];
        input.maxLength = 3000;
        input.oninput = () => { shot[key] = input.value; dirty = true; };
        wrap.append(input);
        edit.append(wrap);
      });
      card.append(heading, edit);
      return card;
    }));
  }
  function drawScope() {
    $("scope").replaceChildren(...project.versions[0].shots.map((shot, index) =>
      checkbox("镜头 " + (index + 1) + " · " + shot.timing, shot.id, index === 0)));
  }
  function drawComparison() {
    const current = project.versions[0];
    const original = project.versions.find(version => version.number === Number($("history-select").value));
    $("restore").disabled = original.number === current.number;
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
  async function refreshAssets() {
    assets = await api("/assets");
    drawAssets();
  }
  function drawAssets() {
    $("asset-list").replaceChildren(...assets.map(asset => {
      const row = node("article", undefined, "asset");
      const title = node("div", undefined, "asset-title");
      title.append(node("strong", asset.name), node("span", app.visibility[asset.visibility], "status-pill"));
      if (asset.basic) title.append(node("span", "N1 基础素材", "status-pill"));
      const actions = node("div", undefined, "actions");
      const uri = base + "/assets/" + asset.id;
      actions.append(button("预览", () => preview(asset.name, asset.kind, uri + "/preview", asset.use ? uri + "/download" : "")));
      if (asset.use) {
        const link = node("a", "下载", "button");
        link.href = uri + "/download";
        actions.append(link);
        if (project) {
          const linked = project.assets.includes(asset.id);
          actions.append(button(linked ? "从项目移除" : "引用到当前项目", async () => {
            const id = project.id;
            const detail = await api("/projects/" + id + "/assets", {asset:asset.id, add:!linked});
            if (id === project?.id) { project.assets = detail.assets; drawAssets(); }
          }));
        }
      }
      if (asset.manage) {
        const visibility = node("select");
        visibility.setAttribute("aria-label", asset.name + " 共享范围");
        options(visibility, Object.entries(app.visibility), asset.visibility);
        visibility.onchange = () => run(async () => {
          try { await api("/assets/" + asset.id + "/visibility", {visibility:visibility.value}); }
          finally { await refreshAssets(); }
        }, visibility);
        const replace = node("input");
        replace.type = "file";
        replace.hidden = true;
        replace.accept = asset.kind === "image" ? ".jpg,.jpeg,.png" : ".mp4";
        replace.onchange = () => run(async () => {
          const file = replace.files[0];
          if (!file) return;
          await api("/assets/" + asset.id + "/replace?" + new URLSearchParams({name:file.name}), file, true);
          await refreshAssets();
        });
        actions.append(visibility, replace, button("替换原件", () => replace.click()), button("删除", async () => {
          if (!window.confirm("删除素材「" + asset.name + "」？")) return;
          await api("/assets/" + asset.id + "/delete", {});
          await refreshAssets();
        }));
      }
      row.append(title, actions);
      return row;
    }));
    if (!assets.length) $("asset-list").append(node("p", "暂无素材", "muted"));
    drawRefs();
  }
  function platformChanged() {
    const key = $("platform").value;
    const contract = app.platforms[key];
    options($("account"), app.accounts.filter(item => item.platform === key).map(item =>
      [item.id, item.label + (item.mode === "live" ? " · 真实授权" : "")]));
    options($("model"), contract.models);
    options($("duration"), contract.durations);
    options($("size"), contract.sizes, "720p");
    $("platform-note").textContent = contract.note;
    accountChanged();
    drawRefs();
  }
  function accountChanged() {
    const mock = $("account").value.startsWith("mock-");
    $("account-note").textContent = mock
      ? (app.fixture ? "模拟使用测试视频，预计 0 积分" : "模拟已启用，播放样片待配置")
      : "可核查当前授权。真实生成仍需确认单。";
    $("transient-label").hidden = !mock;
  }
  function drawRefs() {
    const contract = app?.platforms[$("platform").value];
    if (!contract) return;
    const keep = new Set(project?.assets || []);
    const available = assets.filter(item => item.use && contract.refs.includes(item.kind));
    $("reference-list").replaceChildren(...available.map(asset => checkbox(asset.name, asset.id, keep.has(asset.id))));
    if (!available.length) $("reference-list").append(node("span", contract.limit
      ? "暂无该平台可引用的素材" : "这个平台的首版入口使用纯文本", "muted"));
  }
  function drawJobs() {
    $("jobs").replaceChildren(...jobs.map(job => {
      const spec = job.spec;
      const card = node("article", undefined, "job");
      const head = node("div", undefined, "section-heading");
      head.append(node("h3", app.platforms[spec.platform].label + " · " + spec.account_label + " · " +
        (spec.mode === "mock" ? "模拟" : "真实") + " · " + job.items.filter(item => item.state === "succeeded").length +
        "/" + job.items.length + " 完成"),
        button("回查原任务", () => advance(job.id)));
      card.append(head, node("p", "脚本版本 " + spec.revision + " · " + spec.model + " · " +
        spec.duration + " 秒 · 预算 " + spec.budget + " 积分", "muted"));
      job.items.forEach(item => {
        const row = node("div", undefined, "item");
        const shot = spec.shots.find(candidate => candidate.id === item.shot);
        row.append(node("span", (shot?.timing || "片段") + " · 第 " + item.sample + " 份 · " +
          (statuses[item.state] || item.state) + (item.message ? " · " + item.message : "")));
        if (item.state === "succeeded") {
          const uri = base + "/jobs/" + job.id + "/media/" + item.id;
          const link = node("a", "下载", "button");
          link.href = uri + "?download=1";
          const actions = node("div", undefined, "actions");
          actions.append(button("预览成片", () => preview(spec.mode === "mock" ? "模拟成片 · 测试视频" : "平台成片",
            "video", uri, link.href)), link);
          row.append(actions);
        }
        card.append(row);
      });
      return card;
    }));
    if (!jobs.length) $("jobs").append(node("p", "当前项目暂无生成任务", "muted"));
  }
  async function advance(id) {
    const current = project?.id;
    const value = await api("/jobs/" + id + "/advance", {});
    if (current !== project?.id) return;
    jobs = jobs.map(job => job.id === id ? value : job);
    drawJobs();
  }
  function preview(title, kind, src, download) {
    $("media-title").textContent = title;
    $("player").hidden = kind !== "video";
    $("image-preview").hidden = kind !== "image";
    $(kind === "video" ? "player" : "image-preview").src = src;
    $("download").hidden = !download;
    if (download) $("download").href = download;
    openDialog("media-dialog");
  }
  $("media-dialog").onclose = () => {
    $("player").pause();
    $("player").removeAttribute("src");
    $("player").load();
    $("image-preview").removeAttribute("src");
  };
  document.querySelectorAll("[data-close]").forEach(control => { control.onclick = () => control.closest("dialog").close(); });
  $("platform").onchange = platformChanged;
  $("account").onchange = accountChanged;
  $("asset-basic").onchange = () => { $("asset-visibility").value = $("asset-basic").checked ? "shared" : "private"; };
  $("reload-assets").onclick = () => run(refreshAssets, $("reload-assets"));
  $("new-project").onclick = () => { if (canLeave()) openDialog("create-dialog"); };
  $("save").onclick = () => run(async () => {
    await changeProject("save", {shots});
    message("脚本已保存");
  }, $("save"));
  $("add-shot").onclick = () => {
    if (shots.length >= 20) return message("最多添加 20 个镜头", true);
    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
    shots.push({id, timing:"", visual:"", dialogue:"", prompt:""});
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
      result.scope, result.detail || result.error].filter(Boolean).join(" · ");
  }, $("account-status"));
  $("reload-jobs").onclick = () => run(async () => {
    const current = project.id;
    const list = await api("/projects/" + current + "/jobs");
    if (current === project?.id) { jobs = list; drawJobs(); }
  }, $("reload-jobs"));
  $("logout").onclick = () => run(async () => { if (canLeave()) { await api("/logout", {}); location.reload(); } }, $("logout"));
  $("switch-person").onclick = () => run(async () => {
    await loadPeople("switch-people");
    openDialog("people-dialog");
  }, $("switch-person"));
  onForm("create-form", async () => {
    const detail = await api("/projects", {title:$("title").value, brief:$("new-brief").value, source:$("new-source").value});
    app.projects.unshift(detail);
    await loadProject(detail.id);
    $("create-form").reset();
    $("create-dialog").close();
  });
  onForm("rewrite-form", async () => {
    await changeProject("rewrite", {shot:shotId, instruction:$("rewrite-note").value});
    $("rewrite-dialog").close();
  });
  onForm("asset-upload", async () => {
    const file = $("asset-file").files[0];
    if (!file) return;
    const query = new URLSearchParams({name:file.name, basic:$("asset-basic").checked ? "1" : "0",
      visibility:$("asset-visibility").value});
    await api("/assets?" + query, file, true);
    $("asset-upload").reset();
    $("asset-visibility").value = "private";
    await refreshAssets();
    message("素材已保存");
  });
  onForm("generation-form", async () => {
    if (dirty) throw new Error("请先保存脚本");
    plan = await api("/plans", {project:project.id, revision:project.head, account:$("account").value,
      model:$("model").value, ratio:$("ratio").value, size:$("size").value,
      duration:Number($("duration").value), count:Number($("count").value),
      shots:selected("scope"), refs:selected("reference-list"), transient:$("transient").checked});
    const spec = plan.spec;
    const price = plan.price === null ? "报价未知" : "预计 " + plan.price + " 积分";
    $("plan-summary").replaceChildren(node("p", app.platforms[spec.platform].label + " · " + spec.account_label +
      " · " + (spec.mode === "mock" ? "受控模拟" : "真实平台") + " · " + price),
    node("p", spec.model + " · " + spec.ratio + " · " + spec.size + " · " + spec.duration + " 秒"),
    node("p", spec.title + " · 脚本版本 " + spec.revision + " · " + spec.shots.length + " 个镜头 · 共 " + plan.quantity + " 份"),
    node("p", "参考素材：" + (spec.refs.map(ref => ref.name).join("、") || "无")),
    node("p", plan.can_submit ? "" : "当前没有可确认的真实生成报价，或真实生成未开启。", "muted"));
    $("plan-prompts").textContent = spec.shots.map(shot => [shot.timing, shot.prompt, shot.visual, shot.dialogue].join("\n")).join("\n\n");
    $("budget").value = plan.price === null ? "" : String(plan.price);
    $("consent").checked = false;
    $("confirm-submit").disabled = !plan.can_submit;
    openDialog("confirm-dialog");
  });
  onForm("confirm-form", async () => {
    if (!plan?.can_submit) return;
    const job = await api("/jobs", {plan:plan.id, budget:Number($("budget").value), confirm:$("consent").checked});
    jobs = [job, ...jobs.filter(item => item.id !== job.id)];
    drawJobs();
    $("confirm-dialog").close();
    $("job-panel").scrollIntoView({block:"nearest"});
  });
  setInterval(async () => {
    if (loading || polling || switching || !project || document.hidden) return;
    const pending = jobs.filter(job => job.items.some(item => ["queued", "running", "submitting", "checking"].includes(item.state)));
    if (!pending.length) return;
    polling = true;
    try { for (const job of pending) await advance(job.id); }
    catch (error) { if (!switching && error.name !== "AbortError") message(error.message, true); }
    finally { polling = false; }
  }, 3600);
  run(start);
})();
