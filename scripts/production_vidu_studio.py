"""Workbench adapter for the Vidu AI Studio v3.0.0 binding and job workflow.

Workflow reference: Zeno-Zhu/VIDU-CLI-SKILL b44a277c (internal use).
The workbench constructs its own job documents and uses its installed Vidu CLI.
"""

import re
import json
from pathlib import Path

from production_auth import WorkbenchError, digest


MODEL = "3.4"
VERSION = "3.0.0"
PROMPT_LIMIT = 8000


def job_draft(project, controls, spec, refs):
    group, source = controls.get("group"), controls.get("prompt")
    if not isinstance(group, str) or not 1 <= len(group.strip()) <= 80 or "\0" in group:
        raise WorkbenchError("请填写分组名称")
    if not isinstance(source, str) or not source.strip() or len(source) > PROMPT_LIMIT or "\0" in source:
        raise WorkbenchError("请填写有效提示词，最多 8000 字符")
    if re.search(r"(?im)\bpn[0-9]+[,，][^\n=]+=[@＠]", source):
        raise WorkbenchError("请保留草稿中的 pn 引用，删除原绑定声明，由作业单按当前素材顺序生成")

    images = []
    for index, ref in enumerate(refs, 1):
        name = re.sub(r"[\x00-\x1f=@,，]", " ", Path(ref["name"]).stem).strip()[:80]
        images.append({"pn": f"pn{index}", "name": name or f"图片 {index}", "asset": ref["id"], "filename": ref["name"]})
    bindings = "\n".join(f"{image['pn']},{image['name']}=@图{index}" for index, image in enumerate(images, 1))
    prompt = f"【素材绑定】\n{bindings}\n\n{source}" if bindings else source
    used_numbers = {int(value) for value in re.findall(r"(?i)\bpn([0-9]{1,4})\b", source)}
    if used_numbers - set(range(1, len(images) + 1)):
        raise WorkbenchError("提示词中的 pn 编号没有对应图片，请检查素材顺序")
    if len(prompt) > PROMPT_LIMIT:
        raise WorkbenchError("绑定后的提示词超过 8000 字符，请缩短原提示词")

    job = {"workflow":"Vidu AI Studio", "version":VERSION, "project":project["title"], "revision":project["head"],
           "group":group.strip(), "type":"character2video", "model_version":MODEL, "ratio":spec["ratio"],
           "resolution":spec["size"], "duration":spec["duration"], "count":spec["count"], "images":images,
           "schedule_mode":spec["schedule_mode"], "prompt":prompt}
    shot = {"id":digest(f"{project['id']}:{project['head']}:studio:{group.strip()}:{prompt}")[:32],
            "timing":group.strip(), "prompt":prompt, "visual":"", "dialogue":"", "raw":True}
    fingerprint = digest(json.dumps([job, [ref["blob"] for ref in refs]], ensure_ascii=False, sort_keys=True))
    return {"job":job, "shot":shot, "ready":bool(images), "preview_hash":fingerprint}
