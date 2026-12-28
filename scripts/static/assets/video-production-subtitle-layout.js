(() => {
  "use strict";

  const PORTRAIT = Object.freeze({layout:"portrait", x:367, y:913, size:38, color:"#FFFFFF", machine_color:"#FFF1AF"});
  const LEGACY = Object.freeze({layout:"legacy", x:540, y:1560, size:60, color:"#FFFFFF", machine_color:"#FFFFFF"});
  const FONT = 'Arial, "Liberation Sans", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif';
  const LIMIT = 500;
  const OUTLINE = 2.5;
  const SHADOW = 0.6;
  // Measure in reference pixels, independent of zoom and of the player's letterboxing.
  const canvas = document.createElement("canvas").getContext("2d");
  const graphemes = new Intl.Segmenter(undefined, {granularity:"grapheme"});
  const wordCount = text => (text.toLowerCase().normalize("NFKD").replace(/\p{M}/gu, "").match(/[\p{L}\p{N}]+/gu) || []).length;
  const boundary = (token, next) => {
    if (!next || next.hard || /[.!?;:…]["'”’)]?$/.test(token)) return 5;
    if (/[,–—]["'”’)]?$/.test(token)) return 3;
    if (/^(and|but|because|if|so|y|pero|porque|si|aunque|cuando)$/i.test(next.value)) return 2;
    return 0;
  };
  const groupTogether = (first, second) =>
    (/^\d[\d.,]*$/.test(first) && /^(cm|mm|km|m|kg|mg|g|ml|l|mph|ft|in|lb|lbs|oz|USD|EUR|s|min|h|segundos|metros|libras|[%°])[.,!?]?$/i.test(second))
    || (/^\p{Lu}\p{Ll}+$/u.test(first) && /^\p{Lu}\p{Ll}{1,}[.!?,]?$/u.test(second));

  function measure(text, size) {
    canvas.font = "700 " + size + "px " + FONT;
    const metrics = canvas.measureText(text);
    const ink = Math.max(0, metrics.actualBoundingBoxLeft) + Math.max(0, metrics.actualBoundingBoxRight);
    return Math.max(metrics.width, ink) + OUTLINE * 2;
  }

  function tokens(text, fits) {
    const result = [];
    let offset = 0;
    for (const match of text.matchAll(/\S+/gu)) {
      const value = match[0];
      const hard = text.slice(offset, match.index).includes("\n");
      offset = match.index + value.length;
      const previous = result.at(-1);
      if (previous && !hard && groupTogether(previous.value, value) && fits(previous.value + " " + value)) {
        previous.value += " " + value;
      } else if (fits(value)) {
        result.push({value, hard, space:true});
      } else {
        let chunk = "";
        let beginsWord = true;
        for (const {segment} of graphemes.segment(value)) {
          if (chunk && !fits(chunk + segment)) {
            result.push({value:chunk, hard:beginsWord && hard, space:beginsWord});
            beginsWord = false;
            chunk = "";
          }
          if (!fits(segment)) throw new Error("当前字号下有单个字符超过字幕宽度，请减小字号");
          chunk += segment;
        }
        if (chunk) result.push({value:chunk, hard:beginsWord && hard, space:beginsWord});
      }
    }
    return result;
  }

  function wraps(text, size) {
    const widths = new Map();
    const width = value => {
      if (!widths.has(value)) widths.set(value, measure(value, size));
      return widths.get(value);
    };
    const fits = value => width(value) <= LIMIT;
    const atoms = tokens(text, fits);
    function linesAt(start) {
      const lines = [];
      let line = "";
      for (let index = start; index < atoms.length; index++) {
        const token = atoms[index];
        if (index > start && token.hard) break;
        line += (line && token.space ? " " : "") + token.value;
        if (!fits(line)) break;
        lines.push({line, end:index + 1, pause:boundary(token.value, atoms[index + 1])});
      }
      return lines;
    }
    const blocks = [];
    for (let offset = 0; offset < atoms.length;) {
      const first = linesAt(offset);
      const last = first.at(-1);
      if (last.end === atoms.length) {
        blocks.push([last.line]);
        break;
      }
      const choices = first.flatMap(line => linesAt(line.end).map(second => ({line, second})));
      const farthest = Math.max(...choices.map(option => option.second.end));
      const final = farthest === atoms.length;
      const score = ({line, second}) => {
        const reach = (second.end - offset) / (farthest - offset);
        const balance = 1 - Math.abs(width(line.line) - width(second.line)) / LIMIT;
        return 12 * reach + line.pause * .6 + second.pause * .75 + balance;
      };
      const {line, second} = choices.filter(option => final ? option.second.end === farthest
        : option.second.end - offset >= (farthest - offset) * .72).sort((a, b) => score(b) - score(a))[0];
      blocks.push([line.line, second.line]);
      offset = second.end;
    }
    return blocks;
  }

  function format(cues, style, duration) {
    const ordered = [...cues].filter(cue => cue.text.trim()).sort((a, b) => a.start - b.start);
    if (style.layout !== "portrait") return ordered;
    const result = [];
    let previous = 0;
    ordered.forEach((cue, index) => {
      const blocks = wraps(cue.text, style.size);
      const start = Math.max(cue.start, previous);
      const end = Math.max(start + 10 * blocks.length, Math.min(cue.end, ordered[index + 1]?.start ?? duration));
      if (end > duration) throw new Error("片尾时间不足以容纳全部字幕，请提前该句或调整相邻区间");
      const counts = blocks.map(lines => wordCount(lines.join(" ")));
      const words = cue.words || [];
      const measured = start === cue.start && end === cue.end && words.length > 0
        && words.length === counts.reduce((total, value) => total + value, 0) && counts.every(Boolean);
      const weights = blocks.map(lines => lines.join("").length);
      const weight = weights.reduce((total, value) => total + value, 0);
      let wordIndex = 0, used = 0, cursor = start;
      blocks.forEach((lines, part) => {
        used += weights[part];
        wordIndex += counts[part];
        const last = part === blocks.length - 1;
        const suggested = last ? end : measured ? (words[wordIndex - 1][1] + words[wordIndex][0]) / 2
          : start + (end - start) * used / weight;
        const boundary = Math.max(cursor + 10, Math.min(end - 10 * (blocks.length - part - 1), Math.round(suggested)));
        const estimated = cue.estimated || (blocks.length > 1 && !measured) || start !== cue.start
          || end !== cue.end || boundary !== Math.round(suggested);
        result.push({...cue, start:cursor, end:boundary, text:lines.join("\n"),
          words:[], timing:estimated && cue.timing === "audio" ? "script" : cue.timing,
          estimated, split:blocks.length > 1});
        cursor = boundary;
      });
      previous = end;
    });
    return result;
  }

  function assColor(color) {
    return "&H00" + color.slice(1).match(/../g).reverse().join("").toUpperCase();
  }

  function assTime(ms) {
    const centiseconds = Math.round(ms / 10);
    const two = value => String(value).padStart(2, "0");
    return Math.floor(centiseconds / 360000) + ":" + two(Math.floor(centiseconds / 6000) % 60)
      + ":" + two(Math.floor(centiseconds / 100) % 60) + "." + two(centiseconds % 100);
  }

  function ass(cues, style, dimensions) {
    const {width, height, duration} = dimensions;
    const playY = Math.round(720 * height / width) || 1280;
    const y = Math.round(style.y * playY / 1280);
    const safe = value => value.replace(/\\/g, "\\\u2060").replace(/[{}]/g, brace => "\\" + brace);
    const styles = [["Human", style.color], ["Machine", style.machine_color]].map(([name, color]) =>
      "Style: " + name + ",Arial," + style.size + "," + assColor(color)
      + ",&H00FFFFFF,&H000F0F0F,&H000F0F0F,-1,0,0,0,100,100,0,0,1,2.5,0.6,5,0,0,0,1");
    const endLimit = Math.floor(duration / 10) * 10;
    const events = cues.map(cue => {
      const end = Math.min(Math.floor(cue.end / 10) * 10, endLimit);
      const beginning = Math.floor(cue.start / 10) * 10;
      const text = cue.text.split("\n").map(safe).join("\\N");
      return "Dialogue: 0," + assTime(beginning) + "," + assTime(end) + ","
        + (cue.speaker === "machine" ? "Machine" : "Human")
        + ",,0,0,0,,{\\an5\\pos(" + style.x + "," + y + ")}" + text;
    });
    return ["[Script Info]", "ScriptType: v4.00+", "PlayResX: 720", "PlayResY: " + playY,
      "WrapStyle: 2", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
      "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
      ...styles, "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
      ...events, ""].join("\n");
  }

  window.productionSubtitleLayout = {PORTRAIT, LEGACY, FONT, OUTLINE, SHADOW, measure, format, ass};
})();
