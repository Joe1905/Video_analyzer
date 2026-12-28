(() => {
  "use strict";

  const $ = id => document.getElementById("subtitle-" + id);
  const maxCues = 500;
  const maxBytes = 160000;
  const layout = window.productionSubtitleLayout;
  const styleFields = ["x", "y", "size", "color", "machine_color"];
  const styleInput = key => $(key.replace("_", "-"));
  const timingLabels = {script:"脚本预估", audio:"音频匹配", manual:"手动校对", imported:"导入时码"};
  const encoder = new TextEncoder();
  const byStart = cues => [...cues].sort((a, b) => a.start - b.start);
  const seconds = ms => (ms / 1000).toFixed(3).replace(/\.?0+$/, "");
  const clock = (ms, separator = ".") => {
    const groups = [Math.floor(ms / 3600000), Math.floor(ms / 60000) % 60, Math.floor(ms / 1000) % 60];
    return groups.map(value => String(value).padStart(2, "0")).join(":") + separator + String(ms % 1000).padStart(3, "0");
  };
  const escapeVtt = text => text.replace(/[&<>]/g, char => ({"&":"&amp;", "<":"&lt;", ">":"&gt;"})[char]);

  function timecode(value, vtt) {
    const result = value.match(vtt ? /^(?:(\d{2,}):)?([0-5]\d):([0-5]\d)\.(\d{3})$/ :
      /^(\d{2,}):([0-5]\d):([0-5]\d)[,.](\d{3})$/);
    if (!result) throw new Error("时间戳格式无效");
    return (((Number(result[1] || 0) * 60 + Number(result[2])) * 60 + Number(result[3])) * 1000) + Number(result[4]);
  }

  function parse(text, extension) {
    text = text.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
    const vtt = extension === "vtt";
    if (vtt) {
      const header = /^WEBVTT(?:[ \t].*)?\n(?:[^\n]+\n)*?[ \t]*\n/.exec(text);
      if (!header || header[0].includes("-->")) throw new Error("WebVTT 文件须以 WEBVTT 开头，并在头部后留空行");
      text = text.slice(header[0].length);
    }
    text = text.replace(/^\n+|\n+$/g, "");
    const entities = {amp:"&", lt:"<", gt:">", nbsp:"\u00a0", lrm:"\u200e", rlm:"\u200f"};
    const cues = [];
    for (const block of text.split(/\n(?:[ \t]*\n)+/)) {
      const lines = block.split("\n");
      if (vtt && /^(?:NOTE(?:[ \t]|$)|STYLE$|REGION$)/.test(lines[0])) continue;
      if (!lines[0].includes("-->") && (vtt || /^\d+$/.test(lines[0].trim()))) lines.shift();
      try {
        const times = /^\s*(\S+)\s+-->\s+(\S+)(?:[ \t]+.*)?$/.exec(lines.shift() || "");
        if (!times) throw new Error("缺少开始或结束时间");
        const content = lines.map(line => line === "\u00a0" ? "" : line).join("\n");
        cues.push({start:timecode(times[1], vtt), end:timecode(times[2], vtt),
          text:vtt ? content.replace(/&(amp|lt|gt|nbsp|lrm|rlm);/g, (_, name) => entities[name]) : content, timing:"imported"});
      } catch (error) {
        throw new Error("第 " + (cues.length + 1) + " 条字幕：" + error.message);
      }
    }
    return byStart(cues);
  }

  function checkTrack(cues, duration) {
    if (cues.length > maxCues) throw new Error("每份成片最多保存 500 条字幕");
    let bytes = 0;
    cues.forEach((cue, index) => {
      const label = "第 " + (index + 1) + " 条字幕";
      if (!Number.isSafeInteger(cue.start) || !Number.isSafeInteger(cue.end) || cue.start < 0 || cue.start >= cue.end ||
          (duration && cue.end > duration)) {
        throw new Error(label + "的起止时间无效" + (duration ? "，有效区间为 0 至 " + seconds(duration) + " 秒" : ""));
      }
      if (!cue.text.trim() || cue.text.length > 2000 || /[\x00-\x08\x0b-\x1f]/.test(cue.text)) {
        throw new Error(label + "的文字为空、过长或含无效字符");
      }
      bytes += encoder.encode(cue.text).length;
    });
    if (bytes > maxBytes) throw new Error("字幕文字总量超过 160 KB");
  }

  function serialize(cues, vtt) {
    const blocks = byStart(cues).map((cue, index) => {
      const separator = vtt ? "." : ",";
      const text = (vtt ? escapeVtt(cue.text) : cue.text).split("\n").map(line => line || "\u00a0").join("\n");
      return (vtt ? "" : String(index + 1) + "\n") + clock(cue.start, separator) + " --> " + clock(cue.end, separator) + "\n" + text;
    });
    return (vtt ? "WEBVTT\n\n" : "") + blocks.join("\n\n") + "\n";
  }

  function assExport(cues, style, video) {
    const scale = Math.min(video.videoWidth / 1080, video.videoHeight / 1920) || 1;
    const width = Math.round(video.videoWidth / scale) || 1080;
    const height = Math.round(video.videoHeight / scale) || 1920;
    const x = Math.round(style.x * width / 1080);
    const y = Math.round(style.y * height / 1920);
    const colors = [style.color, style.machine_color].map(color => color.slice(1).match(/../g).reverse().join(""));
    const assTime = ms => clock(ms).slice(1, -1);
    const events = byStart(cues).flatMap(cue => {
      const lines = cue.text.split("\n");
      return lines.map((line, index) => {
        const bottom = Math.round(y - (lines.length - index - 1) * style.size * 1.12);
        const text = line.replace(/\\/g, "\\\u2060").replace(/[{}]/g, brace => "\\" + brace);
        return "Dialogue: 0," + assTime(Math.floor(cue.start / 10) * 10) + ","
          + assTime(Math.ceil(cue.end / 10) * 10) + "," + (cue.speaker === "machine" ? "Machine" : "Caption")
          + ",,0,0,0,,{\\an2\\pos(" + x + "," + bottom + ")}" + text;
      });
    });
    return [
      "[Script Info]", "ScriptType: v4.00+", "PlayResX: " + width, "PlayResY: " + height, "ScaledBorderAndShadow: yes", "",
      "[V4+ Styles]",
      "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
      ...["Caption", "Machine"].map((name, index) => "Style: " + name + ",Arial Unicode MS," + style.size
        + ",&H00" + colors[index] + ",&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,4,0,2,0,0,0,1"), "",
      "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text", ...events, "",
    ].join("\n");
  }

  window.createProductionSubtitles = (player, api) => {
    const dialog = player.closest("dialog");
    const frame = document.getElementById("player-frame");
    let state, track, duration = 0, nextFrame, nativeFullscreen = false;
    const rows = new Map();
    const portraitMedia = () => player.videoHeight > 0 && Math.abs(player.videoWidth / player.videoHeight - 9 / 16) < .006;
    const signature = (cues, style) => JSON.stringify({
      cues:byStart(cues).map(cue => [cue.start, cue.end, cue.text, cue.timing || "manual", cue.speaker || "unknown",
        Boolean(cue.speaker_checked), cue.language || "", cue.words || [], Boolean(cue.estimated)]),
      style:[style.layout, ...styleFields.map(key => style[key])],
    });
    const snapshot = () => signature(state.cues, state.style);
    const dirty = () => state?.ready && (state.saved !== snapshot() || Boolean(state.invalid));

    function showMessage(text, error = false) {
      $("message").textContent = text;
      $("message").hidden = !text;
      $("message").dataset.error = String(error);
    }

    function applyTrack() {
      if (state?.ready && duration) {
        try {
          state.preview = layout.format(state.cues, state.style, duration);
          state.layoutError = "";
        } catch (error) {
          state.preview = [];
          state.layoutError = error.message;
        }
      }
      const preview = state?.preview || [];
      const originals = byStart(state?.cues || []).filter(cue => cue.text.trim());
      const splits = preview.length !== originals.length;
      const changedTimes = preview.some(cue => cue.split) || preview.some((cue, index) => {
        const original = originals[index];
        return original && (original.start !== cue.start || original.end !== cue.end);
      });
      $("layout-options").hidden = state?.style?.layout !== "portrait" || !preview.length || !(splits || changedTimes);
      const layoutNote = state?.layoutError || (state?.style?.layout === "portrait" && (splits || changedTimes || preview.some(cue => cue.estimated))
        ? "预览和导出已按两行上限排版。带估时的拆分请逐句听校。" : "");
      $("layout-note").textContent = layoutNote;
      $("layout-note").hidden = !layoutNote;
      if (!track && state?.cues.length) {
        track = player.addTextTrack("subtitles", "外挂字幕");
        track.addEventListener("cuechange", paint);
      }
      paint();
      if (!track) return;
      // Hidden mode still exposes cues for removal when display is toggled off.
      track.mode = "hidden";
      for (const cue of Array.from(track.cues || [])) track.removeCue(cue);
      for (const cue of preview) {
        if (cue.text.trim()) track.addCue(new VTTCue(cue.start / 1000, cue.end / 1000, escapeVtt(cue.text)));
      }
      track.mode = preview.length && $("visible").checked ? (nativeFullscreen ? "showing" : "hidden") : "disabled";
    }

    function paint() {
      const now = player.currentTime * 1000;
      const cues = state?.preview?.filter(cue => cue.start <= now && now < cue.end) || [];
      const paintbox = $("paint");
      const text = $("overlay");
      paintbox.hidden = nativeFullscreen || !$("visible").checked || !cues.length || !player.videoWidth;
      if (paintbox.hidden) {
        text.textContent = "";
        return;
      }
      const bounds = player.getBoundingClientRect();
      const base = frame.getBoundingClientRect();
      const ratio = Math.min(bounds.width / player.videoWidth, bounds.height / player.videoHeight);
      const width = player.videoWidth * ratio;
      const height = player.videoHeight * ratio;
      const portrait = state.style.layout === "portrait";
      const scale = portrait ? width / 720 : Math.min(width / 1080, height / 1920);
      Object.assign(paintbox.style, {
        left:bounds.left - base.left + (bounds.width - width) / 2 + "px",
        top:bounds.top - base.top + (bounds.height - height) / 2 + "px",
        width:width + "px", height:height + "px",
      });
      const {x, y, size, color, machine_color} = state.style;
      text.toggleAttribute("data-portrait", portrait);
      Object.assign(text.style, {left:x / (portrait ? 720 : 1080) * 100 + "%",
        top:y / (portrait ? 1280 : 1920) * 100 + "%",
        fontSize:size * scale + "px", fontFamily:portrait ? layout.FONT : "",
        color:cues[0].speaker === "machine" ? machine_color : color});
      text.style.setProperty("--subtitle-stroke", (portrait ? layout.OUTLINE * 2 : 8) * scale + "px");
      text.style.setProperty("--subtitle-shadow", layout.SHADOW * scale + "px");
      text.textContent = cues.map(cue => cue.text).join("\n");
    }

    function updatePlayback() {
      const ms = player.currentTime * 1000;
      $("playhead").style.left = Math.min(100, duration ? ms * 100 / duration : 0) + "%";
      for (const [cue, row] of rows) row.toggleAttribute("data-playing", cue.start <= ms && ms < cue.end);
      paint();
    }

    function updateButtons() {
      const count = state?.cues.length || 0;
      const ready = state?.ready && duration > 0;
      $("state").textContent = !state?.ready ? "正在读取或等待重试" :
        (dirty() ? "尚未保存" : state.revision ? "已保存" : "无字幕") + " · " + count + " 条";
      $("display").hidden = !count;
      $("import").disabled = !ready || state.importing;
      $("extract").disabled = !ready || !state.source?.cues.length || state.importing;
      $("align").disabled = !ready || !state.source?.cues.length || state.aligning;
      $("add").disabled = !ready || count >= maxCues;
      $("save").disabled = !ready || !dirty() || state.saving || state.importing;
      $("earlier").disabled = $("later").disabled = !ready || !count;
      $("srt").disabled = $("vtt").disabled = $("ass").disabled = !count;
      for (const field of styleFields) styleInput(field).disabled = !ready;
      $("default-style").disabled = $("portrait-style").disabled = !ready;
    }

    function updateTimes(typing) {
      const cue = state?.selected;
      $("duration").textContent = duration ? seconds(duration) + " 秒" : "";
      $("selected").hidden = !cue || !duration;
      if (cue && duration) {
        for (const edge of ["start", "end"]) {
          const input = $(edge);
          const range = $(edge + "-range");
          if (state.invalid !== edge && typing !== edge) input.value = seconds(cue[edge]);
          input.max = seconds(duration);
          range.max = duration;
          range.value = cue[edge];
          range.setAttribute("aria-valuetext", seconds(cue[edge]) + " 秒");
        }
      }
      $("markers").replaceChildren(...(duration ? byStart(state?.cues || []).map(entry => {
        const mark = document.createElement("span");
        mark.toggleAttribute("data-selected", entry === cue);
        mark.style.left = entry.start * 100 / duration + "%";
        mark.style.width = (Math.min(entry.end, duration) - entry.start) * 100 / duration + "%";
        return mark;
      }) : []));
      updatePlayback();
    }

    function drawList() {
      rows.clear();
      const ordered = byStart(state?.cues || []);
      $("cues").replaceChildren(...ordered.map((cue, index) => {
        const row = document.createElement("li");
        row.toggleAttribute("data-selected", cue === state.selected);
        const time = document.createElement("button");
        time.type = "button";
        cueLabel(time, cue);
        time.setAttribute("aria-label", "跳转第 " + (index + 1) + " 条字幕");
        time.onclick = () => { if (select(cue) && duration) player.currentTime = cue.start / 1000; };
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "删除";
        remove.setAttribute("aria-label", "删除第 " + (index + 1) + " 条字幕");
        remove.onclick = () => {
          if (state.invalid && state.selected !== cue) return;
          const position = byStart(state.cues).indexOf(cue);
          state.cues = state.cues.filter(entry => entry !== cue);
          if (state.selected === cue) state.selected = byStart(state.cues)[Math.min(position, state.cues.length - 1)];
          state.invalid = "";
          showMessage("");
          draw();
          (rows.get(state.selected)?.querySelector("button") || $("add")).focus({preventScroll:true});
        };
        const text = document.createElement("textarea");
        text.rows = 2;
        text.maxLength = 2000;
        text.placeholder = "输入字幕正文";
        text.setAttribute("aria-label", "第 " + (index + 1) + " 条字幕正文");
        text.value = cue.text;
        text.onfocus = () => select(cue);
        text.oninput = () => {
          cue.text = text.value;
          if (cue.timing === "audio") cue.timing = "manual";
          cue.words = [];
          cueLabel(time, cue);
          applyTrack();
          updateButtons();
        };
        const speaker = document.createElement("select");
        speaker.setAttribute("aria-label", "第 " + (index + 1) + " 条字幕声源");
        if (!cue.speaker_checked && cue.speaker && cue.speaker !== "unknown") {
          speaker.add(new Option((cue.speaker === "machine" ? "机器播报" : "真人原声") + " · 待核对", "inferred"));
        }
        for (const [value, label] of [["unknown", "声源待核对"], ["person", "已核对 · 真人原声"], ["machine", "已核对 · 机器播报"]]) {
          speaker.add(new Option(label, value));
        }
        speaker.value = cue.speaker_checked ? cue.speaker : cue.speaker && cue.speaker !== "unknown" ? "inferred" : "unknown";
        speaker.onchange = () => {
          if (speaker.value === "inferred") return;
          speaker.querySelector('[value="inferred"]')?.remove();
          cue.speaker = speaker.value;
          cue.speaker_checked = cue.speaker !== "unknown";
          applyTrack();
          updateButtons();
        };
        row.append(time, remove, text, speaker);
        rows.set(cue, row);
        return row;
      }));
      if (state?.selected) $("selected-label").textContent = "第 " + (ordered.indexOf(state.selected) + 1) + " 条字幕区间";
    }

    function cueLabel(element, cue) {
      const timing = document.createElement("small");
      timing.textContent = [cue.language, cue.estimated ? "拆分估时 · 待核对" : timingLabels[cue.timing] || timingLabels.manual]
        .filter(Boolean).join(" · ");
      element.replaceChildren(seconds(cue.start) + " – " + seconds(cue.end) + " 秒", timing);
    }

    function refreshListTimes() {
      const list = $("cues");
      const ordered = byStart(state.cues);
      ordered.forEach((cue, index) => {
        const row = rows.get(cue);
        const [time, remove, text, speaker] = row.children;
        cueLabel(time, cue);
        time.setAttribute("aria-label", "跳转第 " + (index + 1) + " 条字幕");
        remove.setAttribute("aria-label", "删除第 " + (index + 1) + " 条字幕");
        text.setAttribute("aria-label", "第 " + (index + 1) + " 条字幕正文");
        speaker.setAttribute("aria-label", "第 " + (index + 1) + " 条字幕声源");
        if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
      });
      $("selected-label").textContent = "第 " + (ordered.indexOf(state.selected) + 1) + " 条字幕区间";
    }

    function select(cue) {
      if (state.invalid && state.selected !== cue) {
        $(state.invalid).focus();
        return false;
      }
      state.selected = cue;
      for (const [entry, row] of rows) row.toggleAttribute("data-selected", entry === cue);
      $("selected-label").textContent = "第 " + (byStart(state.cues).indexOf(cue) + 1) + " 条字幕区间";
      updateTimes();
      return true;
    }

    function draw() {
      drawList();
      updateTimes();
      updateButtons();
      applyTrack();
    }

    function replace(cues) {
      state.cues = cues;
      state.selected = cues[0];
      state.invalid = "";
      $("visible").checked = true;
      draw();
    }

    function fitted(cues) {
      return cues.filter(cue => cue.start < duration).map(cue => {
        const end = Math.min(cue.end, duration);
        return {...cue, end, words:cue.end === end ? cue.words || [] : []};
      });
    }

    function extract(automatic = false) {
      const source = state.source;
      if (!source?.cues.length || !duration) return;
      if (!automatic && (state.cues.length || dirty()) && !window.confirm("用脚本台词替换当前字幕草稿？保存后才会更新已保存轨道。")) return;
      const cues = fitted(source.cues);
      if (!cues.length) return showMessage("脚本台词均落在成片时长之外，可导入字幕或手动添加。", true);
      replace(cues);
      const adjusted = cues.length < source.cues.length || source.cues.some(cue => cue.end > duration);
      showMessage("已从提交的脚本提取 " + cues.length + " 条台词，时间为脚本预估。"
        + (adjusted ? "已裁齐片尾，片外台词未加入。" : "") + " 请按成片试听核对。");
    }

    function maybeExtract() {
      if (!state?.ready || !duration || $("editor").hidden || state.autoHandled) return;
      state.autoHandled = true;
      if (!state.revision && !state.cues.length && state.source?.cues.length) {
        extract(true);
        if (state.cues.length) alignAudio(true);
      }
    }

    async function load(session) {
      $("retry").hidden = true;
      showMessage("");
      try {
        const result = await api(session.path);
        if (state !== session) return;
        Object.assign(session, {cues:result.cues, source:result.source, revision:result.revision,
          style:result.style || {...(portraitMedia() ? layout.PORTRAIT : layout.LEGACY)}, needsDefault:!result.style && !duration,
          selected:result.cues[0], ready:true});
        session.saved = snapshot();
        writeStyle();
        $("source").textContent = result.source?.cues.length
          ? result.source.source_version ? "提交来源：原稿版本 " + result.source.source_version
            : "提交来源：脚本版本 " + result.source.revision + " · 第 " + result.source.segment + " 段"
          : result.source?.reason || "";
        $("visible").checked = true;
        draw();
        maybeExtract();
      } catch (error) {
        if (state !== session || error.name === "AbortError") return;
        $("retry").hidden = false;
        $("state").textContent = "字幕读取失败";
        showMessage(error.message, true);
      }
    }

    function reset() {
      state = undefined;
      duration = 0;
      if (document.fullscreenElement === frame) document.exitFullscreen().catch(() => {});
      nativeFullscreen = false;
      cancelAnimationFrame(nextFrame);
      $("offset").value = "0.1";
      $("toggle").hidden = true;
      $("fullscreen").hidden = true;
      $("toggle").setAttribute("aria-expanded", "false");
      $("editor").hidden = true;
      $("style").open = false;
      dialog.removeAttribute("data-subtitle-editor");
      $("file").value = "";
      $("source").textContent = "";
      showMessage("");
      draw();
    }

    function open(path) {
      reset();
      if (!path) return;
      state = {path, cues:[], ready:false};
      $("toggle").hidden = false;
      $("fullscreen").hidden = false;
      load(state);
    }

    function changeTime(edge, ms, fromRange = false, typing) {
      const cue = state.selected;
      if (!cue || !duration) return false;
      const min = edge === "start" ? 0 : cue.start + 1;
      const max = edge === "start" ? cue.end - 1 : duration;
      if (fromRange) ms = Math.max(min, Math.min(max, ms));
      if (!Number.isSafeInteger(ms) || ms < min || ms > max) {
        state.invalid = edge;
        showMessage("该字幕须在成片时长内，且开始时间早于结束时间。", true);
        updateButtons();
        return false;
      }
      cue[edge] = ms;
      cue.timing = "manual";
      cue.words = [];
      cue.estimated = false;
      state.invalid = "";
      showMessage("");
      updateTimes(typing);
      updateButtons();
      cancelAnimationFrame(nextFrame);
      nextFrame = requestAnimationFrame(applyTrack);
      return true;
    }

    function shift(direction) {
      if (state.invalid) return $(state.invalid).focus();
      const step = $("offset").valueAsNumber;
      const delta = Math.round(step * 1000) * direction;
      if (!Number.isSafeInteger(delta) || !delta) return showMessage("请输入大于零的偏移秒数。", true);
      const cues = byStart(state.cues).map(cue => ({...cue, start:cue.start + delta, end:cue.end + delta,
        timing:"manual", words:[], estimated:false}));
      try {
        checkTrack(cues, duration);
      } catch (error) {
        return showMessage("整轨未移动：" + error.message, true);
      }
      const index = byStart(state.cues).indexOf(state.selected);
      const visible = $("visible").checked;
      replace(cues);
      if (index >= 0) select(cues[index]);
      $("visible").checked = visible;
      applyTrack();
      showMessage("已偏移整条字幕轨。");
    }

    $("toggle").onclick = () => {
      const show = $("editor").hidden;
      $("editor").hidden = !show;
      $("toggle").setAttribute("aria-expanded", String(show));
      dialog.toggleAttribute("data-subtitle-editor", show);
      if (show) maybeExtract();
    };
    $("visible").onchange = applyTrack;
    $("retry").onclick = () => load(state);
    $("extract").onclick = () => extract();
    async function alignAudio(automatic = false) {
      const session = state;
      const original = snapshot();
      const revision = session.revision;
      if (!automatic && session.cues.length &&
          !window.confirm("对齐会重新以提交时的台词为底稿。保留当前字幕请先保存或导出。继续对齐？")) return;
      session.aligning = true;
      updateButtons();
      showMessage(automatic ? "暂按脚本预估，可边听边改。正在后台匹配本地音轨。" : "正在本地识别音轨并逐句匹配，可能需要片刻。");
      try {
        const result = await api(session.path.replace("/subtitles/", "/subtitle-align/"), {});
        if (state !== session) return;
        if (snapshot() !== original || session.invalid || session.revision !== revision) return;
        if (!result.matched) return showMessage("音轨没有可靠的逐句匹配，当前字幕未替换。请按成片听校。");
        const cues = fitted(result.cues);
        replace(cues);
        showMessage("按音轨匹配 " + cues.filter(cue => cue.timing === "audio").length
          + " 条；其余时码仍为脚本预估，请逐句听校。");
      } catch (error) {
        if (state === session && snapshot() === original && session.revision === revision && !session.invalid &&
            error.name !== "AbortError") showMessage(error.message, !automatic);
      } finally {
        session.aligning = false;
        if (state === session) updateButtons();
      }
    }
    $("align").onclick = () => alignAudio();
    $("import").onclick = () => $("file").click();
    $("file").onchange = async () => {
      const session = state;
      const file = $("file").files[0];
      $("file").value = "";
      if (!file || !session?.ready) return;
      session.importing = true;
      updateButtons();
      try {
        const extension = file.name.split(".").at(-1).toLowerCase();
        if (!["srt", "vtt"].includes(extension)) throw new Error("请选择 .srt 或 .vtt 文件");
        if (file.size > maxBytes * 4) throw new Error("字幕文件过大");
        const bytes = new Uint8Array(await file.arrayBuffer());
        if (state !== session) return;
        const encoding = bytes[0] === 255 && bytes[1] === 254 ? "utf-16le"
          : bytes[0] === 254 && bytes[1] === 255 ? "utf-16be" : "utf-8";
        let text;
        try { text = new TextDecoder(encoding, {fatal:true}).decode(bytes); }
        catch { throw new Error("无法读取字幕编码，请另存为 UTF-8 后导入"); }
        const cues = parse(text, extension);
        if (!cues.length) throw new Error("文件没有可导入的字幕");
        checkTrack(cues, duration);
        if ((session.cues.length || dirty()) && !window.confirm("用导入文件替换当前字幕草稿？保存后才会更新已保存轨道。")) return;
        replace(cues);
        showMessage("已导入 " + cues.length + " 条字幕。");
      } catch (error) {
        if (state === session) showMessage("导入失败，已保留当前字幕。" + error.message, true);
      } finally {
        session.importing = false;
        if (state === session) updateButtons();
      }
    };
    $("add").onclick = () => {
      if (state.invalid) return $(state.invalid).focus();
      const start = Math.max(0, Math.min(duration - 1, Math.round(player.currentTime * 1000)));
      const cue = {start, end:Math.min(start + 2000, duration), text:"", timing:"manual"};
      state.cues.push(cue);
      state.selected = cue;
      $("visible").checked = true;
      draw();
      rows.get(cue).querySelector("textarea").focus();
    };
    for (const edge of ["start", "end"]) {
      $(edge).oninput = event => { changeTime(edge, Math.round(event.target.valueAsNumber * 1000), false, edge); };
      $(edge).onchange = () => {
        if (!state.invalid) { updateTimes(); refreshListTimes(); }
      };
      $(edge + "-range").oninput = event => changeTime(edge, Number(event.target.value), true);
      $(edge + "-range").onchange = refreshListTimes;
    }
    dialog.querySelectorAll("[data-edge]").forEach(button => {
      button.onclick = () => {
        const edge = button.dataset.edge;
        if (changeTime(edge, state.selected[edge] + Number(button.dataset.step), true)) refreshListTimes();
      };
    });
    $("timeline").onclick = event => {
      if (!duration) return;
      const box = $("timeline").getBoundingClientRect();
      player.currentTime = Math.max(0, Math.min(1, (event.clientX - box.left) / box.width)) * duration / 1000;
    };
    $("earlier").onclick = () => shift(-1);
    $("later").onclick = () => shift(1);
    for (const edge of ["start", "end"]) {
      $("use-" + edge).onclick = () => {
        if (changeTime(edge, Math.round(player.currentTime * 1000))) refreshListTimes();
      };
    }
    function writeStyle() {
      const portrait = state.style.layout === "portrait";
      $("x").max = portrait ? 720 : 1080;
      $("y").max = portrait ? 1280 : 1920;
      $("y-label").textContent = portrait ? "中心 Y" : "底边 Y";
      $("style-note").textContent = portrait ? "720×1280 竖屏规范 · 字幕块居中 · 每条最多两行"
        : "1080×1920 旧版参数 · 沿用原字幕底边";
      for (const key of styleFields) styleInput(key).value = state.style[key];
    }
    for (const key of styleFields) {
      const input = styleInput(key);
      input.oninput = () => {
        if (!input.validity.valid || !input.value) return;
        state.style[key] = input.type === "color" ? input.value.toUpperCase() : input.valueAsNumber;
        updateButtons();
        applyTrack();
      };
      input.onchange = () => { if (!input.validity.valid || !input.value) input.value = state.style[key]; };
    }
    function setStyle(preset) {
      state.style = {...preset};
      writeStyle();
      updateButtons();
      applyTrack();
    }
    $("default-style").onclick = () => setStyle(state.style.layout === "portrait" ? layout.PORTRAIT : layout.LEGACY);
    $("portrait-style").onclick = () => {
      if (window.confirm("应用新版中心坐标、字号和颜色？字幕原文与保存版本会保留，点击保存后才更新样式。")) setStyle(layout.PORTRAIT);
    };
    $("split").onclick = () => {
      const cues = state.preview;
      try {
        checkTrack(state.cues, duration);
        checkTrack(cues, duration);
        if (window.confirm("把预览中的分句和时码写入编辑列表？可逐句校对，保存前不会修改已保存轨道。")) {
          replace(cues.map(({split, ...cue}) => cue));
        }
      } catch (error) { showMessage(error.message, true); }
    };
    $("fullscreen").onclick = async () => {
      try {
        if (frame.requestFullscreen) await frame.requestFullscreen();
        else if (player.webkitEnterFullscreen) player.webkitEnterFullscreen();
        else showMessage("当前浏览器未提供页内全屏。", true);
      } catch {
        if (player.webkitEnterFullscreen) player.webkitEnterFullscreen();
        else showMessage("当前浏览器无法进入全屏。", true);
      }
    };
    $("save").onclick = async () => {
      const session = state;
      if (session.invalid) return $(session.invalid).focus();
      const cues = byStart(session.cues).map(cue => ({...cue}));
      const style = {...session.style};
      session.saving = true;
      updateButtons();
      try {
        checkTrack(cues, duration);
        layout.format(cues, style, duration);
        const result = await api(session.path, {revision:session.revision, cues, style});
        if (state !== session) return;
        session.revision = result.revision;
        session.saved = signature(cues, style);
        showMessage("字幕已保存。");
      } catch (error) {
        if (state === session && error.name !== "AbortError") showMessage(error.message, true);
      } finally {
        session.saving = false;
        if (state === session) updateButtons();
      }
    };
    for (const extension of ["srt", "vtt", "ass"]) {
      $(extension).onclick = () => {
        try {
          if (state.invalid) return $(state.invalid).focus();
          checkTrack(byStart(state.cues), duration);
          const formatted = layout.format(state.cues, state.style, duration);
          const text = extension !== "ass" ? serialize(formatted, extension === "vtt") : state.style.layout === "portrait"
            ? layout.ass(formatted, state.style, {width:player.videoWidth, height:player.videoHeight, duration})
            : assExport(formatted, state.style, player);
          const blob = new Blob([text], {type:extension === "vtt" ? "text/vtt;charset=utf-8" : "text/plain;charset=utf-8"});
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = "成片-" + state.path.split("/").at(-1).slice(0, 8) + "." + extension;
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) { showMessage(error.message, true); }
      };
    }

    player.addEventListener("loadedmetadata", () => {
      if (!state) return;
      duration = Number.isFinite(player.duration) ? Math.floor(player.duration * 1000 + 0.000001) : 0;
      if (state.needsDefault) {
        state.style = {...(portraitMedia() ? layout.PORTRAIT : layout.LEGACY)};
        state.saved = snapshot();
        state.needsDefault = false;
        writeStyle();
      }
      updateTimes();
      updateButtons();
      applyTrack();
      maybeExtract();
    });
    player.addEventListener("timeupdate", updatePlayback);
    player.addEventListener("seeking", updatePlayback);
    player.addEventListener("webkitbeginfullscreen", () => { nativeFullscreen = true; applyTrack(); });
    player.addEventListener("webkitendfullscreen", () => { nativeFullscreen = false; applyTrack(); });
    new ResizeObserver(paint).observe(player);
    document.addEventListener("fullscreenchange", paint);
    window.addEventListener("beforeunload", event => {
      if (dirty()) { event.preventDefault(); event.returnValue = ""; }
    });
    return {open, reset, canClose: () => !dirty() || window.confirm("字幕还有未保存的修改，放弃修改并关闭？")};
  };
})();
