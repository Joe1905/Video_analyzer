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

  function wraps(text, size, limit) {
    const widths = new Map();
    const width = value => {
      if (!widths.has(value)) widths.set(value, measure(value, size));
      return widths.get(value);
    };
    const fits = value => width(value) <= limit;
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
        const balance = 1 - Math.abs(width(line.line) - width(second.line)) / limit;
        return 12 * reach + line.pause * .6 + second.pause * .75 + balance;
      };
      const {line, second} = choices.filter(option => final ? option.second.end === farthest
        : option.second.end - offset >= (farthest - offset) * .72).sort((a, b) => score(b) - score(a))[0];
      blocks.push([line.line, second.line]);
      offset = second.end;
    }
    return blocks;
  }

  function balancedBlocks(text, size, limit) {
    const blocks = wraps(text, size, limit);
    if (blocks.length < 2 || text.includes("\n")) return blocks;
    const midpoint = Math.floor(blocks.length / 2);
    const target = midpoint / blocks.length;
    const words = [...text.matchAll(/\S+/gu)];
    const boundaries = words.slice(1).flatMap((word, index) => {
      const delta = Math.abs(word.index / text.length - target);
      if (delta > .24) return [];
      const pause = /[,.!?;:…][”’")]*$/.test(words[index][0]) ? .12
        : /^(in|on|at|near|with|from|and|but|because|en|con|por|para|y|pero|porque)$/i.test(word[0]) ? .08 : 0;
      return [{index:word.index, score:delta - pause}];
    }).sort((a, b) => a.score - b.score);
    for (const {index} of boundaries.slice(0, 16)) {
      const left = text.slice(0, index).trimEnd();
      const right = text.slice(index);
      if (wraps(left, size, limit).length <= midpoint && wraps(right, size, limit).length <= blocks.length - midpoint) {
        return [...balancedBlocks(left, size, limit), ...balancedBlocks(right, size, limit)];
      }
    }
    return blocks;
  }

  function format(cues, style, duration) {
    const ordered = [...cues].filter(cue => cue.text.trim()).sort((a, b) => a.start - b.start);
    if (style.layout !== "portrait") return ordered;
    const result = [];
    let previous = 0;
    ordered.forEach((cue, index) => {
      const limit = Math.min(LIMIT, 2 * Math.min(style.x, 720 - style.x)) - 3;
      const blocks = balancedBlocks(cue.text, style.size, limit);
      const start = Math.max(cue.start, previous);
      const end = Math.min(cue.end, ordered[index + 1]?.start ?? duration);
      if (end - start < 10 * blocks.length) throw new Error("第 " + (index + 1) + " 条字幕的时间不足或与下一句重叠，请校时");
      const minimum = Math.min(900, Math.floor((end - start) / blocks.length));
      const weights = blocks.map(lines => lines.join("").length);
      const weight = weights.reduce((total, value) => total + value, 0);
      let used = 0, cursor = start;
      blocks.forEach((lines, part) => {
        used += weights[part];
        const last = part === blocks.length - 1;
        const suggested = last ? end : start + (end - start) * used / weight;
        const boundary = Math.max(cursor + minimum, Math.min(end - minimum * (blocks.length - part - 1), Math.round(suggested)));
        const estimated = cue.estimated || blocks.length > 1 || start !== cue.start
          || end !== cue.end || boundary !== Math.round(suggested);
        result.push({...cue, start:cursor, end:boundary, text:lines.join("\n"),
          words:[], estimated, split:blocks.length > 1});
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
