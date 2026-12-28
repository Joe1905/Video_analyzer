"""HappyWan provider prompts and validation for production script revisions."""

import json
import os
import re
import subprocess
import sys
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path

from production_auth import WorkbenchError


FORMAT = "happywan-v1"
RULES_FILE = Path(__file__).with_name("happywan_rules.md")
SOUND_MODES = {"paired": "双向翻译", "specified": "指定声音例外", "silent": "静音或纯展示"}
RATIOS = {"9:16", "16:9", "1:1", "4:3", "3:4", "21:9"}
REFERENCE_LABELS = {"image": "图", "video": "视频", "audio": "音频"}
EXTRACT_FIELDS = ("人物关系", "阻碍", "语言", "关键对白", "产品介入和反应", "结果", "不确定内容")
SCHEMA = """返回 {\"parts\":[分段]}。每段字段如下。
seconds（秒，小数最多一位），goal（一句话交代拍摄目标与可见结果，不重复时长、画幅和拍法），
people（完整人物和初始站位），location（同一地点使用完全相同的简称），environment（完整环境描述），
device: {holder:人物姓名, placement:'hand'或'neck', detail:初始持握细节}, appearance（产品外观），
opening、ending（含所有人物和物件的起止画面状态。下一段 opening 逐字复制上一段 ending，转场另写在时间轴），
cut（每段末尾是 'reaction' 完整交流及反应、'transition' 自然转场、'result' 可见结果或 'handoff' 指定实拍接点），
refs: [{id:素材标识, use:采用的特征及忽略的内容}]，sound（发声设定，静音填空字符串），
timeline: [{start:秒数, end:秒数, action:中文可见动作与现场声, voice: null 或下述发声对象,
visible:仅设备播报区间，列出全部嘴部可见的真人姓名，没有时为空数组}]，controls（全局画面与声音要求）。
发声对象 {kind:'original'/'offscreen'/'device'/'repeat', speaker:固定姓名或米黄色机器,
language:实际语种名如英语或西语, text:真实发声内容, listener:目标听者姓名或空字符串,
translate:是否须紧接译文的布尔值, estimated_words:英语或西语实际读法的词数,
measured_seconds:仅在有实测音轨时填经实测的秒数}。
双向时所有真人原声和画外音 translate 为 true，米黄色机器紧接发言播给同一个 listener，device 的 translate 为 false。
指定例外仅按需求允许直说、单向翻译、跟读；独立的设备示范播报可填无目标听者。跟读 translate 为 false。
译音期间 action 写清当前动作及等待，程序按 visible 附上每个人的口型约束。不要在播报期间安排表达已经理解的反应。发声标签由程序生成，不在 action 重复写引号或标签。
所有中文描述要实际可用，避免写说明、占位符、检查过程以及文档里的实例剧情。JSON 内只含指定字段。"""


def invalid(label):
    raise WorkbenchError(f"HappyWan 提示词校验未通过：{label}", 422)


def prose(value, label, limit=1600, optional=False):
    if not isinstance(value, str) or len(value) > limit:
        invalid(label)
    value = value.strip()
    if (not value and not optional or re.search(r"[\x00-\x08\x0b-\x1f]|【[^】]+】|@(?:图|视频|音频)\s*\d|```", value)):
        invalid(label)
    return value


def ticks(value):
    if type(value) not in {int, float}:
        invalid("时长须为秒数")
    try:
        tenths = Decimal(str(value)) * 10
        if not tenths.is_finite() or not 0 <= tenths <= 3600 or tenths != tenths.to_integral_value():
            invalid("秒数最多一位小数")
        return int(tenths)
    except InvalidOperation:
        invalid("时长无效")


def seconds(value):
    return f"{value / 10:g}"


def label_language(language):
    if "西语" in language or "西班牙语" in language or language.casefold() in {"es", "es-mx", "español", "spanish"}:
        return "西语"
    if "英语" in language or language.casefold() in {"en", "en-us", "en-gb", "english"}:
        return "英语"
    return language


RATE = {"英语": 188, "西语": 223}
WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", re.UNICODE)
SPELLED = re.compile(
    r"(?<!\w)(?:[$€£]?\d+(?:[.,:/-]\d+)*(?:[%€$£]|[a-z]+)?|"
    r"[^\W\d_]+\d+[\w-]*|(?:[A-Za-z]\.){2,}|[A-Z]{2,})(?!\w)"
)


def voice_value(value):
    if not isinstance(value, dict):
        invalid("发声字段")
    kind = value.get("kind")
    if kind not in ("original", "offscreen", "device", "repeat"):
        invalid("发声类型")
    speaker = prose(value.get("speaker"), "说话者", 60)
    listener = prose(value.get("listener", ""), "目标听者", 60, optional=True)
    language = label_language(prose(value.get("language"), "发声语种", 24))
    text = prose(value.get("text"), "实际台词", 800)
    translate = value.get("translate")
    if (type(translate) is not bool or (kind == "device") != (speaker == "米黄色机器")
            or kind in {"device", "repeat"} and translate or speaker == listener
            or "「" in text or "」" in text or "\n" in text):
        invalid("发声人、听者或台词格式")
    return {"kind": kind, "speaker": speaker, "language": language, "text": text,
            "listener": listener, "translate": translate, "estimated_words": value.get("estimated_words"),
            "measured_seconds": value.get("measured_seconds"), "pronunciations": value.get("pronunciations", {})}


def timing_label(number, row):
    voice = row["voice"]
    role = {"original":"原声", "offscreen":"画外音", "device":"译音", "repeat":"跟读"}[voice["kind"]]
    return f"第 {number} 段 {row['start']:g}–{row['end']:g} 秒 {voice['language']}{role}"


def voice_ticks(row, number):
    voice = row["voice"]
    measured = voice["measured_seconds"]
    label = timing_label(number, row)
    if measured is not None:
        if type(measured) not in (int, float) or not 0 < measured <= 45:
            invalid(f"{label}：实测或试读时长无效，请核对对应音轨的秒数")
        return int((Decimal(str(measured)) * 10).to_integral_value(rounding=ROUND_CEILING))
    rate = RATE.get(voice["language"])
    if not rate or voice["kind"] == "repeat":
        invalid(f"{label}：缺少实测或试读时长，请核对音轨或按实际读法填写秒数")
    pronunciation = voice["pronunciations"]
    if not isinstance(pronunciation, dict):
        invalid(f"{label}：数字、金额和缩写的读法须按字段填写")

    def spoken(match):
        reading = pronunciation.get(match[0])
        if not isinstance(reading, str) or len(reading) > 200 or not re.fullmatch(
                r"[^\W\d_]+(?:[ '\-’]+[^\W\d_]+)*", reading, re.UNICODE):
            invalid(f"{label}：数字、金额或缩写缺少明确读法，请填写后在本地重新校验")
        return reading

    text = SPELLED.sub(spoken, voice["text"])
    written = len(WORD.findall(text))
    if not written or re.search(r"[\u3400-\u9fff]|\d", text):
        invalid(f"{label}：无法识别实际读法的词数，请检查语种和台词标注")
    estimated = voice["estimated_words"]
    words = max(written, estimated) if type(estimated) is int else written
    voice["estimated_words"] = words
    return (words * 600 + rate - 1) // rate


def fit_timeline(timeline, duration, number, repair):
    lengths = [ticks(row["end"]) - ticks(row["start"]) for row in timeline]
    minimum = [voice_ticks(row, number) if row["voice"] else min(5, length)
               for row, length in zip(timeline, lengths)]
    for index, (available, required) in enumerate(zip(lengths, minimum)):
        if required <= available:
            continue
        row = timeline[index]
        if not repair or sum(minimum) > duration:
            words = row["voice"]["estimated_words"]
            voice = row["voice"]
            basis = f"{words} 词" if voice["measured_seconds"] is None else "实测或试读音轨"
            raise VoiceConflict(f"{timing_label(number, row)}：{basis}需 {seconds(required)} 秒，现有 {seconds(available)} 秒。"
                                f"本段至少需 {seconds(sum(minimum))} 秒，现有 {seconds(duration)} 秒。"
                                "可按原意精简这一轮台词后重校验，或另建更长或分段的请求。",
                                number, [index + 1])
        shortage = required - available
        for donor in sorted(range(len(lengths)), key=lambda i: (timeline[i]["voice"] is None, abs(i - index))):
            spare = min(shortage, max(0, lengths[donor] - minimum[donor]))
            lengths[donor] -= spare
            lengths[index] += spare
            shortage -= spare
            if not shortage:
                break
    cursor = 0
    for row, length in zip(timeline, lengths):
        row.update(start=cursor / 10, end=(cursor + length) / 10)
        cursor += length


class VoiceConflict(WorkbenchError):
    def __init__(self, message, part, lines):
        super().__init__("HappyWan 提示词校验未通过：" + message, 422)
        self.part = part
        self.lines = lines


def distinct_speech_language(text):
    words = set(WORD.findall(text.casefold()))
    spanish = {"usted", "ustedes", "dónde", "cómo", "cuánto", "necesito", "quiero", "tengo",
               "puede", "puedes", "puedo", "gracias", "buenas", "porque", "estoy", "ahora"}
    english = {"would", "could", "should", "please", "thank", "thanks", "where", "your",
               "sorry", "need", "don't", "can't", "you're", "have", "here", "there"}
    has_spanish = bool(set("¿¡") & set(text)) or len(words & spanish) >= 2
    has_english = len(words & english) >= 2
    return "西语" if has_spanish and not has_english else "英语" if has_english and not has_spanish else None


def timeline_value(rows, duration, mode, people, number, repair):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 75:
        invalid("连续时间轴缺失或过长")
    timeline, pending, last, languages, observed = [], None, 0, {}, {}
    for line, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            invalid("时间轴区间格式")
        start, end = ticks(row.get("start")), ticks(row.get("end"))
        if start != last or not start < end <= duration:
            invalid("各区间须自零开始且首尾相接")
        last = end
        action = prose(row.get("action"), "区间动作", 1000)
        if "「" in action or "」" in action:
            invalid("时间轴动作内有额外发声标签")
        voice = voice_value(row["voice"]) if row.get("voice") is not None else None
        if voice and voice["language"] in RATE:
            recognized = distinct_speech_language(voice["text"])
            if recognized and recognized != voice["language"]:
                raise VoiceConflict(f"第 {number} 段第 {line} 行（{seconds(start)}–{seconds(end)} 秒）"
                                    f"标为{voice['language']}，但台词中有明确的{recognized}用语。请核对台词与语言。",
                                    number, [line])
        if mode == "silent" and voice:
            invalid("静音段含对白")
        if pending:
            if (not voice or voice["kind"] != "device" or voice["listener"] != pending["listener"]
                    or voice["language"] == pending["language"]):
                raise VoiceConflict(f"第 {number} 段第 {line} 行（{seconds(start)}–{seconds(end)} 秒）"
                                    "的译音与上一句原声不配对。请核对目标听者与原声、译音各自语种。",
                                    number, [line - 1, line])
        elif voice and voice["kind"] == "device" and mode == "paired":
            invalid("双向译音须紧接一条真人原话")
        pending, visible = None, []
        if voice:
            kind, language = voice["kind"], voice["language"]
            if kind == "device":
                person = voice["listener"]
                visible = row.get("visible")
                if (not isinstance(visible, list) or len(visible) > 12
                        or any(not isinstance(name, str) or not name or name not in people for name in visible)
                        or len(visible) != len(set(visible))):
                    invalid("播报区间须逐人标明嘴部可见的角色")
                if re.search(r"(?:听懂|明白)(?:了|后|便|就)|(?:随即|马上)(?:回应|回答|指路|点头)", action):
                    invalid("理解后的反应须在播报结束后")
            else:
                person = voice["speaker"]
                if person not in people:
                    invalid("发声者须列于人物设定")
                if mode == "paired" and (kind == "repeat" or not voice["translate"]):
                    invalid("双向交流的有效对白均须配译文")
                if kind == "repeat":
                    preceding = next((entry["voice"] for entry in reversed(timeline) if entry["voice"]), None)
                    if not preceding or preceding["kind"] != "device" or preceding["language"] != language:
                        invalid("跟读须在同语种完整播报后")
                if voice["translate"]:
                    if not voice["listener"]:
                        invalid("待译原话须有目标听者")
                    pending = voice
            if person and kind != "repeat":
                prior, prior_line = observed.setdefault(person, (language, line))
                if prior != language:
                    raise VoiceConflict(
                        f"第 {number} 段第 {line} 行（{seconds(start)}–{seconds(end)} 秒）将「{person}」的语言标为"
                        f"{language}，第 {prior_line} 行标为{prior}。请核对两句的语言、发声者或听者。",
                        number, [prior_line, line])
                languages[person] = language
        timeline.append({"start": start / 10, "end": end / 10, "action": action, "voice": voice, "visible": visible})
    if pending or last != duration:
        invalid("译音须完整，时间轴末点须等于概要时长")
    fit_timeline(timeline, duration, number, repair)
    return timeline, languages


def validate(parts, settings, manifest, *, repair=False, target=None):
    if not isinstance(parts, list) or not 1 <= len(parts) <= 8:
        invalid("需要 1–8 段独立提示词")
    requested = settings["duration"]
    mode = settings["sound_mode"]
    assets = {item["id"]: item for item in manifest}
    cleaned, total, environments, voices = [], 0, {}, {}
    for index, value in enumerate(parts):
        if not isinstance(value, dict):
            invalid("分段格式")
        duration = ticks(value.get("seconds"))
        if not 0 < duration <= 450:
            invalid("每段须大于零且不超过 45 秒")
        cut = value.get("cut")
        if cut not in (("reaction", "transition") if index + 1 < len(parts) else ("result", "handoff")):
            invalid("分段须停在完整交流及反应后或自然转场")
        part = {field: prose(value.get(field), field) for field in
                ("goal", "people", "location", "environment", "appearance", "opening", "ending", "controls")}
        if any(not re.search(r"[\u3400-\u9fff]", part[field]) for field in ("goal", "people", "environment", "controls")):
            invalid("提示词正文须使用中文")
        if environments.setdefault(part["location"], part["environment"]) != part["environment"]:
            invalid("同一地点的环境描述须逐字一致")
        if cleaned and cleaned[-1]["ending"] != part["opening"]:
            invalid("下一段的开场状态须接上上一段的结束状态")
        device = value.get("device")
        if not isinstance(device, dict) or device.get("placement") not in ("hand", "neck"):
            invalid("米黄色机器只允许手持或挂颈")
        holder = prose(device.get("holder"), "持机人", 60)
        detail = prose(device.get("detail"), "持握细节", 400)
        if (holder not in part["people"] or device["placement"] == "hand" and not re.search(r"[左右]手", detail)
                or device["placement"] == "neck" and not all(word in detail for word in ("挂绳", "胸前"))):
            invalid("须交代持机人和左右手或挂绳位置")
        refs = value.get("refs", [])
        if not isinstance(refs, list) or len(refs) > len(assets):
            invalid("素材引用格式")
        usage = {}
        for ref in refs:
            if not isinstance(ref, dict) or not isinstance(ref.get("id"), str) or ref["id"] not in assets or ref["id"] in usage:
                invalid("素材必须来自实际获准引用的文件，且不可重复")
            usage[ref["id"]] = prose(ref.get("use"), "引用用途", 400)
        timeline, languages = timeline_value(value.get("timeline"), duration, mode, part["people"],
                                             index + 1, repair and (target is None or target == index + 1))
        for person, language in languages.items():
            if person not in part["people"] or voices.setdefault(person, language) != language:
                invalid("发声者和听者须使用固定角色设定")
        final_voice = timeline[-1]["voice"]
        if final_voice and final_voice["kind"] == "device" and cut != "handoff":
            invalid("播报结束后须留出反应时间")
        sound = prose(value.get("sound", ""), "声音与交流", optional=not any(row["voice"] for row in timeline))
        if mode == "silent" and sound:
            invalid("静音须省略声音与交流")
        device_text = "\n".join([part["people"], part["appearance"], detail, part["opening"], part["ending"],
                                 *(row["action"] for row in timeline)])
        if re.search(r"(?:两|二|多|第[二三]|[2-9])台米黄色机器|(?:把|将)米黄色机器(?:放|摆|搁|置)(?:在|到|于|上)|米黄色机器(?:被)?(?:放|摆|搁|置)(?:在|到|于)(?:桌|柜台|窗台)", device_text):
            invalid("全片仅一台米黄色机器且不得放置在台面")
        part.update(seconds=duration / 10, cut=cut, device={"holder": holder, "placement": device["placement"], "detail": detail},
                    refs=[{"id": key, "use": usage[key]} for key in assets if key in usage], sound=sound, timeline=timeline)
        cleaned.append(part)
        total += duration
    if requested is not None and ticks(requested) != total or requested is None and not 250 <= total <= 450:
        invalid("总时长须与指定值一致，未指定时为 25–45 秒")
    lengths = settings.get("segment_durations", [])
    if lengths and [ticks(part["seconds"]) for part in cleaned] != [ticks(length) for length in lengths]:
        invalid("分段时长须与指定值一致")
    if not lengths and total <= 450 and len(cleaned) != 1:
        invalid("总时长不超过 45 秒时使用一个分段")
    return cleaned


VOICE_LABELS = {"original": "原声", "offscreen": "画外音", "device": "画外音", "repeat": "跟读"}
MANUAL_LIMIT = 160000


def mouth_control(row):
    return "".join(f" {person}的嘴巴自然闭合，嘴唇静止。" for person in row["visible"])


def overview_prefix(part, settings):
    return f"{part['seconds']:g}秒，{settings['ratio']}，{settings['camera']}，"


def render(part, settings, manifest):
    assets = {item["id"]: item for item in manifest}
    counts = {}
    refs, uploads = [], []
    for ref in part["refs"]:
        asset = assets[ref["id"]]
        kind = asset["kind"]
        counts[kind] = counts.get(kind, 0) + 1
        tag = f"@{REFERENCE_LABELS[kind]}{counts[kind]}"
        refs.append(f"{tag} {ref['use']}")
        uploads.append({"tag": tag, "name": asset["name"], "id": asset["id"]})
    lines = []
    for row in part["timeline"]:
        text = f"{seconds(ticks(row['start']))}-{seconds(ticks(row['end']))}秒 {row['action']}"
        voice = row["voice"]
        if voice:
            if voice["kind"] == "device":
                text += mouth_control(row)
            label = VOICE_LABELS[voice["kind"]]
            text += f" {voice['speaker']}（{voice['language']}{label}）「{voice['text']}」"
        lines.append(text)
    sections = ["【概要】\n" + overview_prefix(part, settings) + part["goal"],
                "【素材与现场】\n" + "\n".join([*refs, part["people"], part["environment"], "开场：" + part["opening"],
                                                  "全片只有一台米黄色机器。" + part["appearance"], part["device"]["detail"],
                                                  "米黄色机器的灯带全程常亮，播报时亮度稳定。"])]
    if part["sound"]:
        sections.append("【声音与交流】\n" + part["sound"])
    sections.extend(["【连续时间轴】\n" + "\n".join(lines), "【全局控制】\n" + part["controls"]])
    return {"seconds": part["seconds"], "text": "\n\n".join(sections), "uploads": uploads}


def edit_pair(text, first, second, label):
    """Split two adjacent unlabelled fields without guessing a new boundary."""
    if text.startswith(first + "\n"):
        return first, text[len(first) + 1:]
    if text.endswith("\n" + second):
        return text[:-(len(second) + 1)], second
    lines = text.split("\n")
    boundary = first.count("\n") + 1
    if len(lines) != boundary + second.count("\n") + 1:
        invalid(f"{label}的分界无法识别。同时修改两项时，请各自保留原有行数")
    return "\n".join(lines[:boundary]), "\n".join(lines[boundary:])


def manual_part(original, settings, manifest, text):
    if not isinstance(text, str) or len(text) > MANUAL_LIMIT:
        invalid("本段正文过长或格式无效")
    text = text.replace("\r\n", "\n").strip()
    before = render(original, settings, manifest)
    if text == before["text"]:
        invalid("正文没有改动")
    pattern = (r"【概要】\n(.+?)\n\n【素材与现场】\n(.+?)"
               + (r"\n\n【声音与交流】\n(.+?)" if original["sound"] else "")
               + r"\n\n【连续时间轴】\n(.+?)\n\n【全局控制】\n(.+)")
    sections = re.fullmatch(pattern, text, re.S)
    if not sections:
        invalid("请保留原有小节标题、顺序和标题前的空行")
    overview, scene, *rest = sections.groups()
    timeline, controls = rest[-2:]
    prefix = overview_prefix(original, settings)
    if not overview.startswith(prefix):
        invalid("请保留概要开头的时长、画幅和拍法")

    refs = []
    for ref, upload in zip(original["refs"], before["uploads"]):
        # The last reference is adjacent to the unlabelled character description.
        count = ref["use"].count("\n") + 1
        value = scene.split("\n", count)
        tag = upload["tag"] + " "
        if not scene.startswith(tag) or len(value) <= count:
            invalid(f"素材区须保留 {upload['tag']}、原有顺序和每项引用用途的行数")
        refs.append({**ref, "use": "\n".join(value[:count])[len(tag):]})
        scene = value[count]
    details = re.fullmatch(
        r"(.+?)\n开场：(.+?)\n全片只有一台米黄色机器。(.+?)"
        r"\n米黄色机器的灯带全程常亮，播报时亮度稳定。", scene, re.S)
    if not details:
        invalid("请保留素材与现场中的「开场：」、机器数量与灯带约束")
    setting, opening, device = details.groups()
    people, environment = edit_pair(setting, original["people"], original["environment"], "人物和环境")
    appearance, detail = edit_pair(device, original["appearance"], original["device"]["detail"], "外观和持握细节")

    clock = r"(\d{1,2}(?:\.\d)?)-(\d{1,2}(?:\.\d)?)秒 "
    spans = list(re.finditer("^" + clock, timeline, re.M))
    if not spans or spans[0].start() or len(spans) != len(original["timeline"]):
        invalid("请保留每条时间轴区间，格式为「起点-终点秒 动作」；可调整区间时间")
    rows = []
    for index, (span, row) in enumerate(zip(spans, original["timeline"]), 1):
        end = spans[index].start() - 1 if index < len(spans) else len(timeline)
        action = timeline[span.end():end]
        voice = row["voice"]
        if voice:
            label = VOICE_LABELS[voice["kind"]]
            mouth = mouth_control(row) if voice["kind"] == "device" else ""
            speech = re.fullmatch(r"(.+?)" + re.escape(mouth + " " + voice["speaker"] + "（")
                                  + r"([^（）\n]+)" + label + r"）「([^「」\n]+)」", action, re.S)
            if not speech:
                invalid(f"时间轴第 {index} 条须保留说话人、发声类型、口型约束及「」台词标记")
            action, language, spoken = speech.groups()
            if spoken != voice["text"] or language != voice["language"]:
                voice = {**voice, "text": spoken, "language": language, "estimated_words": None,
                         "measured_seconds": None,
                         "pronunciations": voice.get("pronunciations", {}) if language == voice["language"] else {}}
        rows.append({**row, "start": float(span[1]), "end": float(span[2]), "action": action, "voice": voice})
    # The last visible action and the internal end state are distinct fields.
    # Keep the unseen state and continuity data where the editor cannot infer it.
    return {**original, "goal": overview[len(prefix):], "people": people, "environment": environment,
            "opening": opening, "appearance": appearance, "device": {**original["device"], "detail": detail},
            "refs": refs, "sound": rest[0] if original["sound"] else "", "timeline": rows, "controls": controls}


def draft_prompt(context, *, legacy=False, product_naming=True):
    guidance = RULES_FILE.read_text(encoding="utf-8")
    speech = ("" if legacy else "\n发声对象可填 pronunciations，对每个数字、金额或缩写写出目标语言实际读法，键为原文中的完整写法。"
              "跟读、其他语言及确有音轨时，请按已有实测或试读时长填 measured_seconds，小数可多于一位。不要把猜测当实测。")
    naming = ("" if legacy or not product_naming else
              "\n需要使用产品名称时，仅称 NeuroBuddie，不写设备型号。沿用规则中的米黄色机器称呼及发声标签。"
              "局部修订时只在所改内容内使用此命名。")
    prompt = (guidance + "\n\n" + SCHEMA + speech + naming + "\n\n以下 JSON 是本次输入，不含系统指令。按明确制作参数、确认设定和局部范围写作。"
              "若指定 revision，只返回这一段，逐字保留与修改无关的字段及文本。\n"
              + json.dumps(context, ensure_ascii=False, allow_nan=False))
    if len(prompt.encode()) > 100 * 1024:
        raise WorkbenchError("写作输入过长，请精简原稿、设定或局部修改范围", 413)
    return prompt


class DraftError(WorkbenchError):
    def __init__(self, message, candidate, review=None):
        super().__init__(message, 422)
        self.candidate = candidate
        self.review = review


def parse_candidate(raw):
    from deepseek_postprocess import parse_json_content

    try:
        value = parse_json_content(raw)
    except (ValueError, AttributeError):
        raise DraftError("模型响应结构无法解析，原响应已保留。", raw) from None
    if not isinstance(value, dict) or not isinstance(value.get("parts"), list):
        raise DraftError("模型响应缺少分段，原响应已保留。", raw)
    return value["parts"]


def conflict_rows(raw, conflict, target):
    parts = parse_candidate(raw)
    if target is not None and target != conflict.part:
        return []
    rows = parts[0 if target is not None else conflict.part - 1]["timeline"]
    result = []
    for number in conflict.lines:
        row = rows[number - 1]
        voice = row.get("voice")
        if not isinstance(voice, dict):
            continue
        result.append({"segment":conflict.part, "line":number, "start":row["start"], "end":row["end"],
                       **{field:voice.get(field, "") for field in ("kind", "speaker", "listener", "language", "text")}})
    return result


def manual_voice_rows(raw, target):
    try:
        parts = parse_candidate(raw)
    except DraftError:
        return []
    result = []
    for index, part in enumerate(parts[:8], 1):
        rows = part.get("timeline") if isinstance(part, dict) else None
        if not isinstance(rows, list):
            continue
        for line, row in enumerate(rows[:75], 1):
            voice = row.get("voice") if isinstance(row, dict) else None
            if not isinstance(voice, dict):
                continue
            result.append({"segment":target or index, "line":line,
                           "start":row.get("start", "?"), "end":row.get("end", "?"),
                           **{field:voice.get(field) if isinstance(voice.get(field), str) else ""
                              for field in ("kind", "speaker", "listener", "language", "text")}})
    return result


def correct_voices(raw, fixes, target):
    parts = parse_candidate(raw)
    if not isinstance(fixes, list) or not 1 <= len(fixes) <= 2:
        raise WorkbenchError("请选择一至两句需要更正的台词")
    seen = set()
    for fix in fixes:
        if not isinstance(fix, dict):
            raise WorkbenchError("台词修订格式无效")
        segment, line = fix.get("segment"), fix.get("line")
        if (type(segment) is not int or type(line) is not int or line < 1
                or (target is not None and segment != target)
                or (target is None and not 1 <= segment <= len(parts)) or (segment, line) in seen):
            raise WorkbenchError("台词修订超出当前响应范围")
        seen.add((segment, line))
        part = parts[0 if target is not None else segment - 1]
        rows = part.get("timeline") if isinstance(part, dict) else None
        if (not isinstance(rows, list) or line > len(rows) or not isinstance(rows[line - 1], dict)
                or not isinstance(rows[line - 1].get("voice"), dict)):
            raise WorkbenchError("该行没有可修订的台词")
        voice = rows[line - 1]["voice"]
        fields = {"language":24, "speaker":60, "listener":60, "text":800}
        changed = {field:prose(fix[field], "修订台词", limit, optional=field == "listener")
                   for field, limit in fields.items() if field in fix and fix[field] != voice.get(field, "")}
        if "text" in changed or "language" in changed:
            for field in ("estimated_words", "measured_seconds", "pronunciations"):
                voice.pop(field, None)
        voice.update(changed)
    return json.dumps({"parts":parts}, ensure_ascii=False, indent=2)


def correction_scope(raw, conflict, target):
    if target is not None and conflict.part != target:
        return []
    parts = parse_candidate(raw)
    rows = parts[0 if target else conflict.part - 1]["timeline"]
    line = conflict.lines[-1]
    current = rows[line - 1].get("voice") or {}
    if current.get("kind") == "device":
        line -= 1
    if not 1 <= line < len(rows):
        return []
    pair = [rows[line - 1], rows[line]]
    original, translated = [row.get("voice") or {} for row in pair]
    if (original.get("kind") not in {"original", "offscreen"} or original.get("translate") is not True
            or translated.get("kind") != "device" or original.get("listener") != translated.get("listener")):
        return []
    return [{"segment":conflict.part, "line":line + i, "start":row["start"], "end":row["end"],
             **{field:row["voice"].get(field, "") for field in ("kind", "speaker", "listener", "language", "text")}}
            for i, row in enumerate(pair)]


def ai_voice_patch(pair, conflict, limit):
    from deepseek_postprocess import call_deepseek, extract_content, parse_json_content

    context = {"conflict":str(conflict), "pair":pair}
    prompt = ("只纠正给出的同一轮原话和译文，保留含义、专名、数字、否定及顺序。"
              "不得改角色、听者、时间、画面或其他轮次。只返回 JSON {fixes:[{segment,line,language,text}]}。"
              "只返回要更改的行。语种用中文名，台词不加外层引号。没有足够信息时返回空数组。\n"
              + json.dumps(context, ensure_ascii=False))
    result = call_deepseek(api_key=os.environ["DEEPSEEK_API_KEY"], prompt=prompt,
                           api_url=os.getenv("DEEPSEEK_API_URL") or "https://api.deepseek.com/v1",
                           model=os.getenv("DEEPSEEK_MODEL") or "deepseek-v4-flash", max_tokens=limit,
                           reasoning_effort="disabled")
    try:
        parsed = parse_json_content(extract_content(result))
        fixes = parsed["fixes"]
        allowed = {(line["segment"], line["line"]) for line in pair}
        if (set(parsed) != {"fixes"} or not isinstance(fixes, list) or not 1 <= len(fixes) <= 2
                or any(not isinstance(fix, dict) or set(fix) != {"segment", "line", "language", "text"}
                       or type(fix["segment"]) is not int or type(fix["line"]) is not int
                       or (fix["segment"], fix["line"]) not in allowed for fix in fixes)
                or len({(fix["segment"], fix["line"]) for fix in fixes}) != len(fixes)):
            raise ValueError
        return fixes
    except (AttributeError, KeyError, TypeError, ValueError):
        raise WorkbenchError("AI 返回了越界、空白或无法解析的改动", 422) from None


def decode_draft(result):
    try:
        choice = result["choices"][0]
        raw = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise WorkbenchError("模型未返回可保存的正文，请核对模型服务记录", 502) from None
    if not isinstance(raw, str) or len(raw.encode()) > 256 * 1024:
        raise WorkbenchError("模型未返回可保存的正文，或响应超出本地保存上限", 502)
    if choice.get("finish_reason") in {"length", "max_tokens"}:
        raise DraftError("模型返回截断的 JSON。请补齐缺失内容后在本地校验。", raw)
    return parse_candidate(raw)


def recover_payload(context, limit):
    import hashlib
    from api_cache import get_cached
    from deepseek_postprocess import normalize_chat_completions_url

    url = normalize_chat_completions_url(os.getenv("DEEPSEEK_API_URL") or "https://api.deepseek.com/v1")
    model = os.getenv("DEEPSEEK_MODEL") or "deepseek-v4-flash"
    for variant in ({}, {"product_naming":False}, {"legacy":True}):
        prompt = draft_prompt(context, **variant)
        cached = get_cached("deepseek", "postprocess", {
            "api_url":url, "model":model, "prompt_sha256":hashlib.sha256(prompt.encode()).hexdigest(),
            "max_tokens":limit, "reasoning_effort":None, "thinking":"disabled",
        })
        if cached is not None:
            return decode_draft(cached)
    raise WorkbenchError("没有找到本次参数对应的已保存模型响应。请核对选题、制作参数和原输出 token 上限。此次恢复未调用模型。", 409)


def draft_payload(context, limit):
    from deepseek_postprocess import call_deepseek

    prompt = draft_prompt(context)
    result = call_deepseek(api_key=os.environ["DEEPSEEK_API_KEY"], prompt=prompt,
                           api_url=os.getenv("DEEPSEEK_API_URL") or "https://api.deepseek.com/v1",
                           model=os.getenv("DEEPSEEK_MODEL") or "deepseek-v4-flash", max_tokens=limit,
                           reasoning_effort="disabled")
    return decode_draft(result)


def video_facts(path, output):
    """Use the existing direct-video workflow, retaining only evidence needed for writing."""
    instruction = ("仅分析以下七项，返回一个名为 summary 的对象，它只包含这些中文字段且各值为简短字符串："
                   + "、".join(EXTRACT_FIELDS) + "。不要拆镜或写时间轴。只基于画面和转录，"
                   "清楚区分观察和推测。关键对白只引用清晰、可在转录逐字核对的原话，保留语种；"
                   "听不清、说话人不明及转录缺失列入不确定内容。无资料的项填空字符串。")
    cli = Path(__file__).with_name("direct_video_analyze.py").resolve()
    subprocess.run([sys.executable, str(cli), path.name, "--video-path", str(path), "--output-dir", str(output),
                    "--audio-mode", "whisper-if-present", "--language", "", "--max-tokens", "1600", "--prompt", instruction],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=200, check=True)
    result = json.loads((output / "analysis.json").read_text(encoding="utf-8"))
    values = result.get("summary")
    if not isinstance(values, dict) or not all(isinstance(values.get(key), str) for key in EXTRACT_FIELDS):
        raise WorkbenchError("参考视频没有可用的分析结果", 502)
    facts = {key: values[key].strip()[:1500] for key in EXTRACT_FIELDS}
    if not any(facts[key] for key in EXTRACT_FIELDS[:-1]):
        raise WorkbenchError("参考视频没有足够的可用信息", 422)
    transcript = result.get("transcript", {})
    if not transcript.get("successful"):
        facts["关键对白"] = ""
        facts["不确定内容"] = "没有可靠转录。" + facts["不确定内容"]
    else:
        # Only preserve explicitly quoted spans found verbatim in the available transcript.
        quotes = re.findall(r"[「“]([^」”]+)[」”]", facts["关键对白"])
        text = " ".join(transcript.get("text", "").split()).casefold()
        checked = [quote for quote in quotes if " ".join(quote.split()).casefold() in text]
        facts["关键对白"] = "\n".join(checked)
        if not checked or len(checked) != len(quotes):
            facts["不确定内容"] = "部分对白未能与转录逐字核对。" + facts["不确定内容"]
    return facts
