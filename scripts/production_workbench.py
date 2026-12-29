"""NeuroBuddie projects, revisions, shared assets and budgeted platform jobs."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from queue import Queue
from urllib.parse import parse_qs

from production_auth import API, PAGE, SESSION, STATE, WorkbenchError
import production_auth as auth
import production_happywan as happywan
import production_source_file as source_file
import production_duration as durations
import production_subtitles as subtitles
import production_vidu_studio as vidu_studio
import production_libtv_browser as libtv_browser
import observation_proxy
from libtv_accounts import _operator
import production_platforms as platforms
from production_account_status import PlatformStatus


TEMPLATE_VERSION = "N1-v1.0-20261224"
SOURCE_FILE = Path(__file__).parent / "production_n1.md"
PRODUCT_NAME = "NeuroBuddie"
DEFAULT_PROJECT_TITLE = f"{PRODUCT_NAME} 视频项目"
# Exact fingerprints of the previous built-in source and shots. User edits do not match.
LEGACY_TEMPLATE_SOURCE = "615c00bce21b22d587d13603fa2baf9d5cf07faff17a7c6aa32561d7e052c815"
LEGACY_TEMPLATE_SHOTS = {
    "167a0856f2631a4ee9967ad1cf5e881414192c06fc0f0584b56ba264bf092bef",
    "1c11339c60b14737f3611b0ece7d759c50663d2e8db96ad8bfd2655b2d80d93e",
    "b47cd31cedd95a8c20d807d232664863dcb864cb8985a1afa4265e2d41ee1e74",
    "61fb5cb8f0a3bfed3946aecc0e950d9cfb691b732baae1fe1678273b64ece992",
}
RULES = (
    f"固定产品 {PRODUCT_NAME}。美国取餐柜台，面向美国西语用户，9:16，约 25–30 秒。",
    "只演示已验证的英西双向翻译。初次通过 App 配对、配置联网 Wi-Fi。",
    f"双人主镜头保留两句人声、两次 {PRODUCT_NAME} 实机播报及实际等待。字幕按实录核对。",
    "机身与灯态对照实机。片尾使用已核实商品页。删去离线、免手机、零延迟和未核实宣传。",
)
FIELDS = ("timing", "visual", "dialogue", "prompt")
DEFAULT_SHOTS = [
    ("0–3 秒", "美国餐厅取餐柜台。收据、两个取餐窗口和顾客的视线。",
     "字幕：¿Dónde recojo mi pedido?", "9:16 手持实拍，特写取餐收据和两个窗口，切到顾客的视线。"),
    ("3–6 秒", f"顾客把拍前已配对并联网的 {PRODUCT_NAME} 放在收据旁。给实机近景。",
     "字幕：Tras configurarlo en la app, traduce con Wi-Fi e internet.",
     f"近景跟拍手把 {PRODUCT_NAME} 放在柜台上。按真实参考保持机身、Logo、按键、灯态。"),
    ("6–20 秒", "同一个双人镜头录完两次提问与回答及设备播报，保留现场等待。",
     f"顾客：¿En qué ventanilla recojo mi pedido?\n{PRODUCT_NAME}：英语播报，留实录\n店员：At window two, please.\n{PRODUCT_NAME}：西语播报，留实录",
     "固定双人中景，保留柜台环境声以及实际播报间隔。字幕按现场回放校对。"),
    ("20–25 秒", f"顾客走向二号窗口取餐，镜头切回 {PRODUCT_NAME} 实机。片尾挂已核实商品页。",
     f"字幕：Conoce {PRODUCT_NAME}", f"跟拍取餐与自然反应，收尾拍真实 {PRODUCT_NAME} 和片尾文字。"),
]
VISIBILITY = {"private": "仅自己可见", "preview": "可查阅共享", "shared": "完全共享"}
N1_PRODUCT = "neurobuddie-n1"
ASSET_PRODUCTS = {N1_PRODUCT: PRODUCT_NAME}
ASSET_TYPES = {"jpg": "image", "jpeg": "image", "png": "image", "mp4": "video"}
MAX_UPLOAD = 50 * 1024 * 1024
TABLES = """
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, tenant TEXT, subject TEXT, name TEXT, expires REAL,
                                    verified INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS oauth_states(token TEXT PRIMARY KEY, verifier TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, title TEXT, brief TEXT,
                                    source TEXT, head INTEGER, updated REAL);
CREATE INDEX IF NOT EXISTS project_owner ON projects(tenant, owner, updated);
CREATE TABLE IF NOT EXISTS project_trash(project TEXT PRIMARY KEY, deleted REAL NOT NULL);
CREATE TABLE IF NOT EXISTS production_collections(project TEXT PRIMARY KEY, revision INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS production_drafts(project TEXT PRIMARY KEY, revision INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS revisions(project TEXT, number INTEGER, script TEXT, reason TEXT, created REAL,
                                     PRIMARY KEY(project, number));
CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, name TEXT, kind TEXT, blob TEXT,
                                  visibility TEXT DEFAULT 'private', basic INTEGER DEFAULT 0, created REAL,
                                  product_id TEXT);
CREATE INDEX IF NOT EXISTS asset_tenant ON assets(tenant, created);
CREATE TABLE IF NOT EXISTS asset_uploads(tenant TEXT, owner TEXT, upload_id TEXT, asset TEXT,
                                       PRIMARY KEY(tenant, owner, upload_id));
CREATE TABLE IF NOT EXISTS platform_account_status(id TEXT PRIMARY KEY, state TEXT, balance NUMERIC, checked_at REAL,
                                                  balance_at REAL, attempted_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_assets(project TEXT, asset TEXT, created REAL, PRIMARY KEY(project, asset));
CREATE TABLE IF NOT EXISTS plans(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, spec TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS rewrite_attempts(project TEXT, base INTEGER, shot TEXT, instruction TEXT, state TEXT,
                                            PRIMARY KEY(project, base, shot, instruction));
CREATE TABLE IF NOT EXISTS happywan_analysis(asset TEXT PRIMARY KEY, blob TEXT, facts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS happywan_failed(project TEXT, base INTEGER, fingerprint TEXT, candidate TEXT NOT NULL,
    PRIMARY KEY(project, base, fingerprint));
CREATE TABLE IF NOT EXISTS happywan_runs(project TEXT, base INTEGER, fingerprint TEXT, created REAL NOT NULL,
    context TEXT NOT NULL, original TEXT, PRIMARY KEY(project, base, fingerprint));
CREATE TABLE IF NOT EXISTS happywan_repairs(project TEXT, base INTEGER, fingerprint TEXT, number INTEGER,
    batch TEXT NOT NULL, state TEXT NOT NULL, changes TEXT,
    PRIMARY KEY(project, base, fingerprint, number));
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, project TEXT, spec TEXT,
                                fingerprint TEXT, items TEXT, created REAL);
CREATE UNIQUE INDEX IF NOT EXISTS job_dedup ON jobs(tenant, owner, fingerprint);
CREATE INDEX IF NOT EXISTS job_project ON jobs(tenant, owner, project, created);
CREATE INDEX IF NOT EXISTS job_recent ON jobs(tenant, owner, created);
CREATE TABLE IF NOT EXISTS job_subtitles(job TEXT, item TEXT, revision INTEGER NOT NULL, cues TEXT NOT NULL, style TEXT,
                                         PRIMARY KEY(job, item));
"""


def uid():
    return uuid.uuid4().hex


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def clean(value, limit, label, required=True):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise WorkbenchError(f"{label}格式无效或超长")
    value = value.strip()
    if required and not value:
        raise WorkbenchError(f"请填写{label}")
    return value


def check_id(value):
    if not platforms.valid_id(value):
        raise WorkbenchError("找不到该内容", 404)
    return value


SOURCE_MARKER = re.compile(r"(?im)^[ \t#>*-]*(?:(?:镜头|分镜|场景|shot|scene)[ \t]*[0-9一二三四五六七八九十]+\b|[0-9]+[.)、][ \t]+)")
SOURCE_TIME = re.compile(r"[0-9:]+(?:\.[0-9]+)?\s*(?:–|—|-|至|~)\s*[0-9:]+(?:\.[0-9]+)?\s*(?:秒|s)?")


def source_shots(source, salt):
    if len(re.sub(r"\W", "", source)) < 20:
        raise WorkbenchError("原稿内容太短，请先补录至少 20 个文字或数字后再拆分镜", 409)
    marks = [match.start() for match in SOURCE_MARKER.finditer(source)]
    if len(marks) >= 2:
        positions = sorted({0, *marks, len(source)})
        chunks = [source[start:end] for start, end in zip(positions, positions[1:])]
    else:
        chunks = re.split(r"\n\s*\n+", source)
        if len(chunks) == 1:
            chunks = re.split(r"(?<=[。！？!?；;])\s*|\n+", source)
    chunks = [part.strip() for part in chunks if part.strip()]
    if len(chunks) > 20 or any(len(part) > 2600 for part in chunks):
        # Keep all source text while respecting the editor's field and shot limits.
        combined = "\n\n".join(chunks)
        chunks = [combined[start:start + 2600] for start in range(0, len(combined), 2600)]
    shots = []
    for index, part in enumerate(chunks, start=1):
        first = part.splitlines()[0]
        timing = SOURCE_TIME.search(first)
        dialogue = [match for match in re.findall(r"(?im)^\s*(?:对白|台词|旁白|字幕|dialogue|voiceover)\s*[：:]\s*(.+)$", part)]
        shots.append({"id": auth.digest(f"{salt}:{index}")[:32],
                      "timing": timing.group(0).strip() if timing else f"镜头 {index} · 时长待定",
                      "visual": part, "dialogue": "\n".join(dialogue), "prompt": part})
    return script_value(shots)


def template_shot(shot):
    values = (shot["timing"], shot["visual"], shot["dialogue"], shot["prompt"].split("\n重制简述：", 1)[0])
    return values in DEFAULT_SHOTS or auth.digest(pack(values)) in LEGACY_TEMPLATE_SHOTS


def template_source(source):
    return auth.digest(source) == LEGACY_TEMPLATE_SOURCE or source == SOURCE_FILE.read_text(encoding="utf-8")


def asset_product(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value not in ASSET_PRODUCTS:
        raise WorkbenchError("找不到该产品归属")
    return value


def script_value(shots):
    if not isinstance(shots, list) or not 1 <= len(shots) <= 20:
        raise WorkbenchError("请保留 1–20 个镜头")
    cleaned = []
    seen = set()
    for shot in shots:
        if not isinstance(shot, dict):
            raise WorkbenchError("镜头格式无效")
        key = check_id(shot.get("id"))
        if key in seen:
            raise WorkbenchError("镜头标识重复")
        seen.add(key)
        cleaned.append({"id": key, **{field: clean(shot.get(field), 3000, field, field != "dialogue")
                                      for field in FIELDS}})
    return cleaned


class Workbench:
    def __init__(self, data_dir, pool=None):
        self.root = data_dir / "production-workbench"
        self.pool = pool
        self.initialize_lock = threading.Lock()
        self.asset_lock = threading.RLock()
        self.thumbnail_lock = threading.Lock()
        self.subtitle_lock = threading.Lock()
        self.subtitle_queue = Queue()
        self.subtitle_pending = {}
        self.subtitle_worker = None
        self.source_import_slots = threading.BoundedSemaphore(2)
        self.worker_slots = threading.BoundedSemaphore(2)
        self.batch_queue = Queue()
        self.batch_queue_lock = threading.Lock()
        self.batch_pending = set()
        self.batch_dispatcher = None
        self.libtv_browser = libtv_browser.LoginBrowser()
        self.account_login_lock = threading.Lock()
        self.account_logins = {}
        self.script_slots = threading.BoundedSemaphore(2)
        self.script_lock = threading.Lock()
        self.script_projects = set()
        self.initialized = False
        self.platform_status = PlatformStatus(self.root, self.db, pool)

    @contextmanager
    def db(self):
        with self.initialize_lock:
            if not self.initialized:
                self.root.mkdir(mode=0o755, parents=True, exist_ok=True)
                (self.root / "blobs").mkdir(mode=0o755, exist_ok=True)
                (self.root / "results").mkdir(mode=0o700, exist_ok=True)
                with closing(sqlite3.connect(self.root / "workbench.sqlite")) as init, init:
                    init.execute("PRAGMA journal_mode=WAL")
                    init.executescript(TABLES)
                    if "verified" not in {row[1] for row in init.execute("PRAGMA table_info(sessions)")}:
                        init.execute("ALTER TABLE sessions ADD COLUMN verified INTEGER DEFAULT 0")
                    init.execute("BEGIN IMMEDIATE")
                    if "product_id" not in {row[1] for row in init.execute("PRAGMA table_info(assets)")}:
                        init.execute("ALTER TABLE assets ADD COLUMN product_id TEXT")
                        init.execute("UPDATE assets SET product_id=? WHERE basic=1", (N1_PRODUCT,))
                    if "source_hash" not in {row[1] for row in init.execute("PRAGMA table_info(revisions)")}:
                        init.execute("ALTER TABLE revisions ADD COLUMN source_hash TEXT")
                    if "style" not in {row[1] for row in init.execute("PRAGMA table_info(job_subtitles)")}:
                        init.execute("ALTER TABLE job_subtitles ADD COLUMN style TEXT")
                    if "grant" not in {row[1] for row in init.execute("PRAGMA table_info(platform_account_status)")}:
                        init.execute("ALTER TABLE platform_account_status ADD COLUMN grant TEXT")
                (self.root / "workbench.sqlite").chmod(0o600)
                self.initialized = True
        conn = sqlite3.connect(self.root / "workbench.sqlite", timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def config(self):
        try:
            path = self.root / "runtime.json"
            if path.is_symlink() or (os.name == "posix" and path.stat().st_mode & 0o077):
                raise WorkbenchError("工作台配置需要管理员检查文件权限", 503)
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                return value
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            pass
        raise WorkbenchError("工作台配置无效", 503)

    @staticmethod
    def principal(user):
        return user["tenant"], user["subject"]

    @staticmethod
    def can_manage(user, config):
        matches = config.get("asset_managers", {}).get(user["tenant"], [])
        return user.get("verified") is True and isinstance(matches, list) and user["subject"] in matches

    @staticmethod
    def text_allowed(user, config):
        owners = config.get("text_owners", {}).get(user["tenant"], [])
        return config.get("text_live") is True and (user.get("team_live") is True or
                user.get("verified") is True and isinstance(owners, list) and user["subject"] in owners)

    def project(self, conn, user, key):
        row = conn.execute("""SELECT * FROM projects WHERE id=? AND tenant=? AND owner=?
                           AND NOT EXISTS (SELECT 1 FROM project_trash WHERE project=projects.id)""",
                           (check_id(key), *self.principal(user))).fetchone()
        if not row:
            raise WorkbenchError("找不到该项目", 404)
        return row

    def projects(self, user):
        with self.db() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT p.id, p.title, p.head, p.updated FROM projects AS p WHERE p.tenant=? AND p.owner=?
                AND NOT EXISTS (SELECT 1 FROM project_trash WHERE project=p.id)
                AND NOT EXISTS (SELECT 1 FROM production_collections WHERE project=p.id) ORDER BY p.updated DESC
                """, self.principal(user))]

    def project_details(self, user, key):
        config = self.config()
        with self.db() as conn:
            project = self.project(conn, user, key)
            versions = [dict(row) for row in conn.execute(
                "SELECT * FROM revisions WHERE project=? ORDER BY number DESC", (key,))]
            refs = []
            for row in conn.execute("SELECT asset FROM project_assets WHERE project=? ORDER BY created", (key,)):
                try:
                    self.asset(conn, user, row["asset"], "use", config)
                except WorkbenchError:
                    continue
                refs.append(row["asset"])
            available = {row["id"]: row["blob"] for row in conn.execute(
                "SELECT id, blob FROM assets WHERE tenant=? AND (owner=? OR visibility='shared')", self.principal(user))}
        for version in versions:
            script = json.loads(version.pop("script"))
            version["shots"] = script if isinstance(script, list) else []
            if isinstance(script, dict) and script.get("format") == happywan.FORMAT:
                stale = {ref["id"] for ref in script["manifest"] if available.get(ref["id"]) != ref["blob"]}
                parts = self.render_happywan(key, script)
                for part in parts:
                    if any(ref["id"] in stale for ref in part["uploads"]):
                        part.update(unavailable=True, uploads=[])
                version["happywan"] = {"parts": parts, "settings": script["settings"], "input": script["input"],
                                       "references": [ref["id"] for ref in script["manifest"] if ref["id"] not in stale]}
            version.pop("project")
        source_hash = auth.digest(project["source"])
        return {"id": key, "title": project["title"], "brief": project["brief"], "source": project["source"],
                "source_hash": source_hash, "custom_source": bool(project["source"] and not template_source(project["source"])),
                "head": project["head"], "updated":project["updated"], "versions": versions, "rules": RULES, "assets": refs}

    @staticmethod
    def render_happywan(project, script):
        return [happywan.render(part, script["settings"], script["manifest"]) | {
            "id": auth.digest(f"{project}:happywan:{index}")[:32], "number": index,
        } for index, part in enumerate(script["parts"], 1)]

    def edit_happywan(self, user, key, body):
        target = body.get("segment")
        if type(target) is not int or target < 1:
            raise WorkbenchError("请选择要手动编辑的分段")
        with self.script_lock, self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self.project(conn, user, key)
            source_hash = auth.digest(project["source"])
            if type(body.get("base")) is not int or body["base"] != project["head"] or body.get("source_hash") != source_hash:
                raise WorkbenchError("原稿或提示词已在其他页面更新。请先复制本次编辑内容，再刷新并核对新版本", 409)
            if key in self.script_projects:
                raise WorkbenchError("脚本正在处理，请等结果返回后再保存", 409)
            row = conn.execute("SELECT script, source_hash FROM revisions WHERE project=? AND number=?",
                               (key, project["head"])).fetchone()
            script = json.loads(row["script"])
            if not isinstance(script, dict) or script.get("format") != happywan.FORMAT or target > len(script["parts"]):
                raise WorkbenchError("当前版本没有可手动编辑的 HappyWan 分段", 404)
            parts, settings, manifest = list(script["parts"]), script["settings"], script["manifest"]
            text = body.get("text")
            parts[target - 1] = happywan.manual_part(parts[target - 1], settings, manifest, text)
            parts[target - 1] = happywan.validate(parts, settings, manifest)[target - 1]
            if happywan.render(parts[target - 1], settings, manifest)["text"] != text.replace("\r\n", "\n").strip():
                raise WorkbenchError("部分文字不符合当前分段格式。请核对区间、语种标记及各行首尾空格", 422)
            number, now = project["head"] + 1, time.time()
            conn.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?)",
                         (key, number, pack({**script, "parts": parts}), f"手动编辑 HappyWan 第 {target} 段",
                          now, row["source_hash"]))
            conn.execute("UPDATE projects SET head=?, updated=? WHERE id=?", (number, now, key))
        return self.project_details(user, key)

    def happywan_failures(self, user, key):
        with self.db() as conn:
            project = self.project(conn, user, key)
            matches = conn.execute("""SELECT f.fingerprint, r.created, r.context FROM happywan_failed AS f
                LEFT JOIN happywan_runs AS r ON (r.project, r.base, r.fingerprint)=(f.project, f.base, f.fingerprint)
                WHERE f.project=? AND f.base=? ORDER BY r.created DESC""", (key, project["head"]))
            result = []
            for item in matches:
                provenance = json.loads(item["context"]) if item["context"] else {}
                replay = provenance.get("replay")
                if replay and replay["source_hash"] != auth.digest(project["source"]):
                    continue
                result.append({"id":item["fingerprint"][:12], "created":provenance.get("created"), "topic":provenance.get("topic"),
                               "segment":provenance.get("segment"), "replay":replay})
            return result

    def project_asset(self, user, key, body):
        config = self.config()
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.project(conn, user, key)
            asset = check_id(body.get("asset"))
            if body.get("add") is True:
                self.asset(conn, user, asset, "use", config)
                conn.execute("INSERT OR IGNORE INTO project_assets VALUES (?, ?, ?)", (key, asset, time.time()))
            elif body.get("add") is False:
                conn.execute("DELETE FROM project_assets WHERE project=? AND asset=?", (key, asset))
            else:
                raise WorkbenchError("素材操作无效")
        return self.project_details(user, key)

    def create(self, user, body):
        title = clean(body.get("title", DEFAULT_PROJECT_TITLE), 100, "项目名称")
        brief = clean(body.get("brief", ""), 2000, "简述", False)
        source = source_file.source_text(body.get("source", ""))
        key = uid()
        with self.db() as conn:
            conn.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                         (key, *self.principal(user), title, brief, source, time.time()))
            conn.execute("INSERT INTO revisions(project, number, script, reason, created) VALUES (?, 1, ?, ?, ?)",
                         (key, pack([]), "建立脚本项目", time.time()))
        return self.project_details(user, key)

    def collections(self, user):
        with self.db() as conn:
            return [dict(row) for row in conn.execute(
                """SELECT p.id, p.title, c.revision FROM production_collections c JOIN projects p ON p.id=c.project
                   WHERE p.tenant=? AND p.owner=? ORDER BY p.updated DESC""", self.principal(user))]

    def collection(self, conn, user, key):
        project = self.project(conn, user, key)
        row = conn.execute("SELECT revision, body FROM production_collections WHERE project=?", (key,)).fetchone()
        if not row:
            raise WorkbenchError("找不到制作集合", 404)
        return {"id":key, "title":project["title"], "revision":row["revision"], **json.loads(row["body"])}

    def production_payload(self, conn, user, body, config):
        entries = body.get("entries", [])
        settings = body.get("settings")
        if not isinstance(entries, list):
            raise WorkbenchError("集合文案格式无效", 422)
        if settings is not None and not isinstance(settings, dict):
            raise WorkbenchError("集合参数格式无效", 422)
        documents = []
        for entry in entries:
            if not isinstance(entry, dict) or type(entry.get("checked")) is not bool:
                raise WorkbenchError("集合文案格式无效", 422)
            item = {"text":source_file.source_text(entry.get("text")), "checked":entry["checked"],
                    "name":clean(entry.get("name", ""), 160, "文案名称", False)}
            if entry.get("kind") in {"original", "prompt", "legacy", "file"}:
                item["kind"] = entry["kind"]
            if entry.get("origin"):
                item["origin"] = clean(entry["origin"], 100, "文案来源", False)
            override = entry.get("duration_override")
            if override is not None:
                if not platforms.valid_duration_input(override):
                    raise WorkbenchError(f"单条时长须为 1–{platforms.MAX_DURATION_INPUT} 的整数秒", 422)
                item["duration_override"] = override
            documents.append(item)
        if settings is not None:
            account_id = clean(settings.get("account"), 64, "平台账号", False)
            account = self.account(user, account_id, config) if account_id else None
            platform = account["platform"] if account else clean(settings.get("platform"), 32, "制作平台")
            values = platforms.parameters(platform, settings, draft_duration=True)
            if settings.get("duration_mode") not in {"auto", "manual"}:
                raise WorkbenchError("请选择制作时长策略", 422)
            refs = self.refs(conn, user, settings.get("refs"), platform, config, values["model"])
            settings = {**values, "platform":platform, "account":account_id, "duration_mode":settings["duration_mode"],
                        "refs":[ref["id"] for ref in refs]}
        return {"entries":documents, "settings":settings}

    def production_draft(self, conn, user, key):
        project = self.project(conn, user, key)
        if conn.execute("SELECT 1 FROM production_collections WHERE project=?", (key,)).fetchone():
            raise WorkbenchError("旧集合可导入到视频项目", 409)
        row = conn.execute("SELECT revision, body FROM production_drafts WHERE project=?", (key,)).fetchone()
        if row:
            return {"id":key, "title":project["title"], "head":project["head"], "revision":row["revision"], **json.loads(row["body"])}
        source = project["source"]
        entries = [{"text":source, "checked":True, "name":project["title"], "kind":"original",
                    "origin":key + ":" + auth.digest(source)}] if source.strip() else []
        return {"id":key, "title":project["title"], "head":project["head"], "revision":0, "entries":entries, "settings":None}

    def save_production(self, user, key, body):
        config = self.config()
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self.production_draft(conn, user, key)
            if type(body.get("revision")) is not int or body["revision"] != current["revision"]:
                raise WorkbenchError("制作清单已在其他页面更新，请重新打开项目核对", 409)
            payload = self.production_payload(conn, user, body, config)
            if any(payload[field] != current[field] for field in payload):
                conn.execute("""INSERT INTO production_drafts VALUES (?, 1, ?) ON CONFLICT(project)
                                DO UPDATE SET revision=revision+1, body=excluded.body""", (key, pack(payload)))
            return self.production_draft(conn, user, key)

    def originals(self, user):
        with self.db() as conn:
            return [dict(row) for row in conn.execute("""SELECT p.id, p.title, substr(p.source,1,160) AS summary FROM projects p
                      WHERE p.tenant=? AND p.owner=? AND trim(p.source) <> ''
                      AND NOT EXISTS (SELECT 1 FROM project_trash WHERE project=p.id)
                      AND NOT EXISTS (SELECT 1 FROM production_collections WHERE project=p.id)
                      ORDER BY p.updated DESC""", self.principal(user))]

    def original(self, user, key):
        with self.db() as conn:
            row = self.project(conn, user, key)
            if not row["source"].strip():
                raise WorkbenchError("该项目尚未保存原稿", 404)
            return {"title":row["title"], "text":row["source"], "origin":key + ":" + auth.digest(row["source"])}

    def save_collection(self, user, body):
        name = clean(body.get("title"), 100, "集合名称")
        config = self.config()
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            payload = self.production_payload(conn, user, body, config)
            key = body.get("id")
            now = time.time()
            data = pack(payload)
            if key is None:
                key = uid()
                conn.execute("INSERT INTO projects VALUES (?, ?, ?, ?, '', '', 1, ?)",
                             (key, *self.principal(user), name, now))
                conn.execute("INSERT INTO production_collections VALUES (?, 1, ?)", (key, data))
            else:
                current = self.collection(conn, user, key)
                if type(body.get("revision")) is not int or body["revision"] != current["revision"]:
                    raise WorkbenchError("集合已在其他页面修改，请重新打开核对", 409)
                if current["title"] != name or any(payload[field] != current[field] for field in payload):
                    conn.execute("UPDATE projects SET title=?, updated=? WHERE id=?", (name, now, key))
                    conn.execute("UPDATE production_collections SET body=?, revision=revision+1 WHERE project=?",
                                 (data, key))
            return self.collection(conn, user, key)

    def manage_project(self, user, key, action, body):
        if action == "delete" and body.get("confirm_permanent") is not True:
            raise WorkbenchError("请确认永久删除项目")
        with self.script_lock, self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self.project(conn, user, key)
            if conn.execute("SELECT 1 FROM production_collections WHERE project=?", (key,)).fetchone():
                raise WorkbenchError("请在制作集合中管理该内容", 409)
            if body.get("updated") != project["updated"]:
                raise WorkbenchError("项目已在其他页面更新，请刷新后再操作", 409)
            if key in self.script_projects:
                raise WorkbenchError("脚本正在处理，请等结果返回后再操作", 409)
            if action == "delete":
                active = {"queued", "confirmed", "submitting", "running", "checking", "query_error", "unknown"}
                jobs = conn.execute("SELECT items FROM jobs WHERE project=?", (key,))
                if any(item["state"] in active for job in jobs for item in json.loads(job["items"])):
                    raise WorkbenchError("此项目有在途或未核对的任务，请先回查到终态再删除", 409)
                conn.execute("DELETE FROM job_subtitles WHERE job IN (SELECT id FROM jobs WHERE project=?)", (key,))
                for table in ("revisions", "project_assets", "rewrite_attempts", "happywan_failed", "production_drafts",
                              "happywan_runs", "happywan_repairs", "jobs"):
                    conn.execute(f"DELETE FROM {table} WHERE project=?", (key,))
                conn.execute("""DELETE FROM plans WHERE tenant=? AND owner=?
                    AND CASE WHEN json_valid(spec) THEN json_extract(spec, '$.project') END=?""",
                             (*self.principal(user), key))
                conn.execute("DELETE FROM projects WHERE id=? AND tenant=? AND owner=?", (key, *self.principal(user)))
                return {"deleted":key}
            title = clean(body.get("title"), 100, "项目名称")
            brief = clean(body.get("brief"), 2000, "项目简述", False)
            conn.execute("UPDATE projects SET title=?, brief=?, updated=? WHERE id=?", (title, brief, time.time(), key))
        return self.project_details(user, key)

    @contextmanager
    def script_operation(self, key):
        with self.script_lock:
            if key in self.script_projects:
                raise WorkbenchError("此项目已有脚本请求在处理，请稍后查看版本", 409)
            if not self.script_slots.acquire(blocking=False):
                raise WorkbenchError("正在处理其他脚本，本次尚未提交模型，请稍后再试", 503)
            self.script_projects.add(key)
        try:
            yield
        finally:
            with self.script_lock:
                self.script_projects.remove(key)
                self.script_slots.release()

    def revise(self, user, key, body, action):
        if action == "rewrite" and body.get("mode") == "deepseek":
            with self.script_operation(key):
                return self.apply_revision(user, key, body, action)
        return self.apply_revision(user, key, body, action)

    def apply_revision(self, user, key, body, action):
        with self.db() as conn:
            project = self.project(conn, user, key)
            if type(body.get("base")) is not int or body["base"] != project["head"]:
                raise WorkbenchError("项目已有新版本，请先重新加载", 409)
            old = conn.execute("SELECT script, source_hash FROM revisions WHERE project=? AND number=?",
                               (key, project["head"])).fetchone()
            shots = json.loads(old["script"])
            source_hash = old["source_hash"]
            if action == "restore":
                if type(body.get("number")) is not int:
                    raise WorkbenchError("版本编号无效")
                selected = conn.execute("SELECT * FROM revisions WHERE project=? AND number=?",
                                        (key, body.get("number"))).fetchone()
                if not selected:
                    raise WorkbenchError("找不到该版本", 404)
                shots = json.loads(selected["script"])
                source_hash = selected["source_hash"]
                reason = f"恢复版本 {selected['number']}"
            elif action == "save":
                shots = script_value(body.get("shots"))
                reason = "手动编辑"
            else:
                if not isinstance(shots, list):
                    raise WorkbenchError("请在脚本区修订 HappyWan 提示词", 409)
                note = clean(body.get("instruction"), 2000, "重制要求")
                target = next((shot for shot in shots if shot["id"] == body.get("shot")), None)
                if target is None:
                    raise WorkbenchError("找不到该镜头", 404)
                if body.get("mode", "local") == "local":
                    edited = {**target, "prompt": clean(target["prompt"] + "\n重制要求：" + note, 3000, "提示词")}
                    reason = "记录重制要求：" + note
                elif body["mode"] == "deepseek":
                    edited = self.rewrite(user, project, target, note, body)
                    reason = "DeepSeek 重制镜头：" + note
                else:
                    raise WorkbenchError("文本重制模式无效")
                shots[shots.index(target)] = edited
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            live = self.project(conn, user, key)
            if live["head"] != body["base"]:
                raise WorkbenchError("项目已有新版本，请先重新加载", 409)
            number = live["head"] + 1
            conn.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?)",
                         (key, number, pack(shots), reason, time.time(), source_hash))
            conn.execute("UPDATE projects SET head=?, updated=? WHERE id=?", (number, time.time(), key))
        return self.project_details(user, key)

    def script_assets(self, conn, user, ids, config):
        if (not isinstance(ids, list) or len(ids) > 12 or any(not platforms.valid_id(id_) for id_ in ids)
                or len(ids) != len(set(ids))):
            raise WorkbenchError("请选择不重复的获准引用素材，最多 12 个")
        rows = [self.asset(conn, user, id_, "use", config) for id_ in ids]
        return [{key: row[key] for key in ("id", "name", "kind", "blob")} for row in rows]

    def draft_happywan(self, user, key, body):
        config = self.config()
        with self.db() as conn:
            project = self.project(conn, user, key)
            base, source_hash = project["head"], auth.digest(project["source"])
            if type(body.get("base")) is not int or body["base"] != base or body.get("source_hash") != source_hash:
                raise WorkbenchError("原稿或脚本版本已更新，请重新加载", 409)
            row = conn.execute("SELECT script FROM revisions WHERE project=? AND number=?", (key, base)).fetchone()
            previous = json.loads(row["script"])
            target = body.get("segment")
            if target is not None:
                if (not isinstance(previous, dict) or previous.get("format") != happywan.FORMAT
                        or type(target) is not int or not 1 <= target <= len(previous["parts"])):
                    raise WorkbenchError("请选择有效的 HappyWan 分段", 409)
                note = clean(body.get("instruction"), 2000, "局部修改要求")
                inputs, settings = previous["input"], previous["settings"]
                manifest = self.script_assets(conn, user, [ref["id"] for ref in previous["manifest"]], config)
                if manifest != previous["manifest"]:
                    raise WorkbenchError("原素材已有变化，请用当前素材重新构建脚本", 409)
                reference = None
            else:
                mode = body.get("input_mode")
                if mode not in ("topic", "reference"):
                    raise WorkbenchError("请选择选题或参考视频")
                topic = clean(body.get("topic", ""), 4000, "选题或制作要求", False)
                use_source = body.get("use_source") is True
                original = project["source"] if use_source and not template_source(project["source"]) else ""
                old_shots = ([{field: shot[field] for field in FIELDS} for shot in previous if not template_shot(shot)]
                             if use_source and isinstance(previous, list) else [])
                if len(pack([original, old_shots]).encode()) > 72 * 1024:
                    raise WorkbenchError("已有原稿与脚本过长，请精简或取消复用原稿", 413)
                if mode == "topic" and not (topic or original or old_shots):
                    raise WorkbenchError("请填写选题，或复用项目已有原稿或已编辑分镜")
                ratio = body.get("ratio", "9:16")
                sound_mode = body.get("sound_mode", "paired")
                duration = body.get("duration")
                lengths = body.get("segment_durations", [])
                if not isinstance(ratio, str) or ratio not in happywan.RATIOS or not isinstance(sound_mode, str) or sound_mode not in happywan.SOUND_MODES:
                    raise WorkbenchError("画幅或声音模式无效")
                if duration is not None and not happywan.ticks(duration):
                    raise WorkbenchError("指定时长须大于零且不超过 360 秒")
                if not isinstance(lengths, list) or len(lengths) > 8:
                    raise WorkbenchError("可指定最多 8 段时长")
                if lengths:
                    tenths = [happywan.ticks(length) for length in lengths]
                    if not all(0 < length <= 450 for length in tenths):
                        raise WorkbenchError("指定分段时长须大于零且不超过 45 秒")
                    if duration is not None and happywan.ticks(duration) != sum(tenths):
                        raise WorkbenchError("各段时长之和须等于总时长")
                    duration = sum(tenths) / 10
                settings = {"ratio": ratio, "sound_mode": sound_mode, "duration": duration,
                            "segment_durations": lengths,
                            "camera": clean(body.get("camera", "写实手机拍摄"), 120, "拍法"),
                            "confirmed": clean(body.get("confirmed", ""), 4000, "已确认设定与例外", False)}
                if sound_mode == "specified" and not (topic or settings["confirmed"]):
                    raise WorkbenchError("请写明直说、单向翻译或跟读的具体范围")
                manifest = self.script_assets(conn, user, body.get("refs", []), config)
                reference = None
                if mode == "reference":
                    video_id = body.get("reference")
                    if not video_id:
                        raise WorkbenchError("请选择有权使用的参考视频")
                    reference = self.script_assets(conn, user, [video_id], config)[0]
                    if reference["kind"] != "video":
                        raise WorkbenchError("参考素材须为视频")
                note = ""
                inputs = {"mode": mode, "topic": topic, "use_source": use_source,
                          "reference": reference["id"] if reference else None}
            cached = (conn.execute("SELECT facts FROM happywan_analysis WHERE asset=? AND blob=?",
                                   (reference["id"], reference["blob"])).fetchone() if reference else None)
        limit = body.get("output_tokens")
        recover = body.get("recover_only") is True
        fixes, review_token = body.get("voice_fixes"), body.get("review_token")
        ai_repair = body.get("ai_repair")
        if ai_repair is not None:
            if (not isinstance(ai_repair, dict) or ai_repair.get("confirm") is not True
                    or type(ai_repair.get("max_calls")) is not int or not 1 <= ai_repair["max_calls"] <= 2
                    or type(ai_repair.get("output_tokens")) is not int or not 512 <= ai_repair["output_tokens"] <= 2048
                    or fixes is not None):
                raise WorkbenchError("请确认最多两次额外文本请求及单次输出上限")
            if not self.text_allowed(user, config) or not os.getenv("DEEPSEEK_API_KEY"):
                raise WorkbenchError("当前工作区未开放 AI 台词纠错", 403)
        if body.get("candidate") is not None or (not recover and (fixes is not None or review_token is not None)):
            raise WorkbenchError("请从对应请求的恢复窗口修订")
        if not recover and not self.text_allowed(user, config):
            raise WorkbenchError("当前工作区未启用文本制作", 403)
        if (not recover and body.get("confirm") is not True) or type(limit) is not int or not 1024 <= limit <= 12288:
            raise WorkbenchError("请确认一次文本请求与 1024 至 12288 个输出 token 的预算")
        if not recover and not os.getenv("DEEPSEEK_API_KEY"):
            raise WorkbenchError("文本服务尚未配置", 503)
        if reference and not cached:
            if recover:
                raise WorkbenchError("没有本次请求对应的参考视频分析，无法定位模型响应。此次恢复未调用模型。", 409)
            if not os.getenv("VISION_API_KEY"):
                raise WorkbenchError("没有可复用的参考视频分析，且视频理解服务尚未开放", 503)
            if body.get("confirm_vision") is not True:
                raise WorkbenchError("该视频无已有分析，请确认调用视频理解服务后再继续", 409)
        with self.script_operation(key):
            return self.run_happywan(user, project, source_hash, target, note, previous, inputs, settings, manifest,
                                    reference, cached, limit, original if target is None else "", old_shots if target is None else [],
                                    recover, fixes, review_token, ai_repair)

    def run_happywan(self, user, project, source_hash, target, note, previous, inputs, settings, manifest,
                     reference, cached, limit, original, old_shots, recover=False, fixes=None, review_token=None,
                     ai_repair=None):
        key, base = project["id"], project["head"]
        attempt = (key, base, "happywan", auth.digest(pack([source_hash, target, note, inputs, settings, manifest, reference])))
        provenance = {"project":project["title"], "base":base, "id":attempt[-1][:12], "topic":inputs.get("topic", ""),
                      "mode":"局部修订" if target else inputs["mode"], "use_source":inputs.get("use_source"),
                      "source_included":bool(original or old_shots) if not target else None,
                      "segment":target, "duration":settings["duration"], "output_tokens":limit,
                      "brief_hash":auth.digest(project["brief"])}
        replay = {"base":base, "source_hash":source_hash, "output_tokens":limit, "recover_only":True}
        if target:
            replay.update(segment=target, instruction=note)
        else:
            replay.update(settings, input_mode=inputs["mode"], topic=inputs["topic"], use_source=inputs["use_source"],
                          reference=inputs["reference"], refs=[item["id"] for item in manifest])
        provenance["replay"] = replay

        def check(conn):
            live = self.project(conn, user, key)
            if live["head"] != base or auth.digest(live["source"]) != source_hash or live["brief"] != project["brief"]:
                raise WorkbenchError("原稿或脚本版本已更新，请重新加载", 409)
            now = time.time()
            session = conn.execute("SELECT verified FROM sessions WHERE token=? AND expires>?",
                                   (user["context"], now)).fetchone()
            if not session:
                raise WorkbenchError("工作区会话已结束，请重新登录", 401)
            config = self.config()
            if (not recover or ai_repair) and not self.text_allowed({**user, "verified": bool(session["verified"])}, config):
                raise WorkbenchError("文本制作授权已结束", 403)
            for item in [*manifest, *([reference] if reference else [])]:
                row = self.asset(conn, user, item["id"], "use", config)
                if row["blob"] != item["blob"]:
                    raise WorkbenchError("引用素材已更新，请重新选择", 409)

        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            check(conn)
            recorded = conn.execute("SELECT 1 FROM rewrite_attempts WHERE project=? AND base=? AND shot=? AND instruction=?",
                                    attempt).fetchone()
            saved = conn.execute("SELECT candidate FROM happywan_failed WHERE project=? AND base=? AND fingerprint=?",
                                 (key, base, attempt[-1])).fetchone()
            run = conn.execute("SELECT created, context, original FROM happywan_runs WHERE project=? AND base=? AND fingerprint=?",
                               (key, base, attempt[-1])).fetchone()
            if recover and not recorded:
                raise WorkbenchError(f"项目「{project['title']}」第 {base} 版没有与当前选题、复用原稿及素材等设置相同的请求。"
                                     "请恢复原请求参数。没有读取其他响应，也没有调用模型。", 409)
            if not recover:
                if recorded:
                    raise WorkbenchError("同一输入已有调用记录，请点「恢复上次响应」；工作台未再次请求模型。", 409)
                conn.execute("INSERT INTO rewrite_attempts VALUES (?, ?, ?, ?, 'started')", attempt)
                provenance["created"] = time.time()
                conn.execute("INSERT INTO happywan_runs VALUES (?, ?, ?, ?, ?, NULL)",
                             (key, base, attempt[-1], provenance["created"], pack(provenance)))
            elif run:
                provenance = json.loads(run["context"])
                if provenance.get("brief_hash", auth.digest(project["brief"])) != auth.digest(project["brief"]):
                    raise WorkbenchError("项目简述已改变，无法恢复此请求", 409)
                if provenance["output_tokens"] != limit:
                    raise WorkbenchError("输出 token 上限与原请求不同，未读取响应", 409)
                if not saved and run["original"] is None:
                    raise WorkbenchError("本项目的这次请求没有已留存的响应。没有读取其他模型缓存，也没有重新调用模型。", 409)
            elif not saved and conn.execute("SELECT 1 FROM rewrite_attempts WHERE shot=? AND instruction=? AND project<>?",
                                            (attempt[2], attempt[3], key)).fetchone():
                raise WorkbenchError("旧缓存有多个项目的相同输入，无法确认响应归属，未恢复", 409)
        raw = saved["candidate"] if saved else run["original"] if run else None
        original_response = raw
        provenance["response_source"] = "当前模型响应" if not recover else (
            "项目保留的响应" if raw is not None else "与历史请求完整匹配的模型缓存")

        def token(payload, purpose):
            return auth.digest(pack([key, base, source_hash, attempt[-1], limit, user["context"], purpose, payload]))

        repair_key = (key, base, attempt[-1])
        if ai_repair and recover and (not saved or review_token != token(raw, "voice")):
            raise WorkbenchError("请先打开当前失败台词，确认额外请求后再纠错", 409)

        def validate_raw(payload):
            candidate = happywan.parse_candidate(payload)
            if target is not None:
                if len(candidate) != 1:
                    happywan.invalid("局部修订只能返回选中的一段")
                current = previous["parts"]
                candidate = [*current[:target - 1], *candidate, *current[target:]]
            return happywan.validate(candidate, settings, manifest, repair=True, target=target)

        def repair_review():
            with self.db() as conn:
                rows = conn.execute("SELECT state, changes FROM happywan_repairs WHERE project=? AND base=? AND fingerprint=? ORDER BY number", repair_key).fetchall()
            return {"used":len(rows), "available":0 if any(row["state"] in {"started", "uncertain"} for row in rows) else 2 - len(rows),
                    "changes":[json.loads(row["changes"]) for row in rows if row["changes"]],
                    "uncertain":any(row["state"] in {"started", "uncertain"} for row in rows)}

        repair_note = ""
        repaired_with_ai = False

        def validate_or_repair(payload):
            nonlocal raw, repair_note, repaired_with_ai
            from requests import RequestException

            batch = token(payload, "ai-repair")
            for iteration in range((ai_repair or {}).get("max_calls", 0) + 1):
                try:
                    return validate_raw(raw)
                except happywan.VoiceConflict as issue:
                    if not ai_repair or iteration >= ai_repair["max_calls"]:
                        raise
                    pair = happywan.correction_scope(raw, issue, target)
                    if not pair:
                        raise
                    with self.db() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        check(conn)
                        used = conn.execute("SELECT state, batch FROM happywan_repairs WHERE project=? AND base=? AND fingerprint=?", repair_key).fetchall()
                        if (len(used) >= 2 or any(item["state"] in {"started", "uncertain"} for item in used)
                                or iteration == 0 and any(item["batch"] == batch for item in used)):
                            repair_note = "本次草稿的 AI 纠错额度已用完、请求已处理或结果待核对。请本地修订。"
                            raise
                        number = len(used) + 1
                        conn.execute("INSERT INTO happywan_repairs VALUES (?, ?, ?, ?, ?, 'started', NULL)", (*repair_key, number, batch))
                        conn.execute("INSERT OR IGNORE INTO happywan_runs VALUES (?, ?, ?, ?, ?, ?)",
                                     (*repair_key, time.time(), pack(provenance), original_response))
                        conn.execute("UPDATE happywan_runs SET original=COALESCE(original,?) WHERE project=? AND base=? AND fingerprint=?",
                                     (original_response, *repair_key))
                        conn.execute("INSERT OR REPLACE INTO happywan_failed VALUES (?, ?, ?, ?)", (*repair_key, raw))
                    state, changes = "rejected", None
                    try:
                        patch = happywan.ai_voice_patch(pair, issue, ai_repair["output_tokens"])
                        raw = happywan.correct_voices(raw, patch, target)
                        changes = pack({"before":pair, "after":patch})
                        state = "received"
                        repaired_with_ai = True
                        repair_note = ""
                    except (TimeoutError, RequestException):
                        state = "uncertain"
                        repair_note = "AI 纠错未返回可靠结果，可能已计费。工作台不会重新发送，请本地修订。"
                        raise issue from None
                    except WorkbenchError:
                        repair_note = "已拒绝 AI 返回的越界或无效改动。"
                    finally:
                        with self.db() as conn:
                            conn.execute("UPDATE happywan_repairs SET state=?, changes=? WHERE project=? AND base=? AND fingerprint=? AND number=?",
                                         (state, changes, *repair_key, number))
                            if state == "received":
                                conn.execute("INSERT OR REPLACE INTO happywan_failed VALUES (?, ?, ?, ?)", (*repair_key, raw))
        if fixes is not None:
            manual = review_token == token(raw, "manual")
            if not saved or (not manual and review_token != token(raw, "voice")):
                raise WorkbenchError("待修订响应已改变，请重新打开恢复预览", 409)
            if not manual:
                try:
                    validate_raw(raw)
                except happywan.VoiceConflict as conflict:
                    allowed = {(conflict.part, line) for line in conflict.lines}
                    if not isinstance(fixes, list) or any(not isinstance(fix, dict) or
                            (fix.get("segment"), fix.get("line")) not in allowed for fix in fixes):
                        raise WorkbenchError("请只修订当前显示的冲突台词", 409) from None
                else:
                    raise WorkbenchError("当前响应没有待修订的语言冲突", 409)
            raw = happywan.correct_voices(raw, fixes, target)
            review_token = None
        try:
            facts = json.loads(cached["facts"]) if cached else None
            if reference and facts is None:
                with tempfile.TemporaryDirectory(dir=self.root) as directory:
                    path = Path(directory) / "reference.mp4"
                    with self.asset_lock, self.db() as conn:
                        check(conn)
                        source = self.asset_paths(reference["blob"], reference["name"])[0]
                        if not source.is_file():
                            raise WorkbenchError("参考视频文件暂不可用", 404)
                        shutil.copyfile(source, path)
                    facts = happywan.video_facts(path, Path(directory))
                with self.db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    check(conn)
                    conn.execute("INSERT OR REPLACE INTO happywan_analysis VALUES (?, ?, ?)",
                                 (reference["id"], reference["blob"], pack(facts)))
            context = {"selection": inputs, "settings": settings, "project_brief": project["brief"],
                       "material": [{field: ref[field] for field in ("id", "name", "kind")} for ref in manifest],
                       "source": original, "edited_legacy": old_shots, "reference_facts": facts}
            if target is not None:
                current = previous["parts"]
                context["revision"] = {"part": target, "instruction": note, "current": current[target - 1],
                                       "previous_ending": current[target - 2]["ending"] if target > 1 else None,
                                       "next_opening": current[target]["opening"] if target < len(current) else None}
            if raw is None:
                candidate = happywan.recover_payload(context, limit) if recover else happywan.draft_payload(context, limit)
                raw = json.dumps({"parts":candidate}, ensure_ascii=False, indent=2)
                original_response = raw
            parts = validate_or_repair(raw)
            if recover or repaired_with_ai:
                confirm = token(raw, "apply")
                if review_token != confirm:
                    with self.db() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        check(conn)
                        conn.execute("INSERT OR IGNORE INTO happywan_runs VALUES (?, ?, ?, ?, ?, ?)",
                                     (key, base, attempt[-1], time.time(), pack(provenance), original_response))
                        conn.execute("INSERT OR REPLACE INTO happywan_failed VALUES (?, ?, ?, ?)",
                                     (key, base, attempt[-1], raw))
                    preview = parts[target - 1:target] if target else parts
                    return {"happywan_review":{"source":provenance, "token":confirm, "ai":repair_review(),
                            "preview":[{"goal":part["goal"], "seconds":part["seconds"]} for part in preview]}}
            with self.db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                check(conn)
                conn.execute("UPDATE happywan_runs SET original=COALESCE(original,?) WHERE project=? AND base=? AND fingerprint=?",
                             (original_response, key, base, attempt[-1]))
                script = {"format": happywan.FORMAT, "input": inputs, "settings": settings, "manifest": manifest, "parts": parts}
                reason = f"修订 HappyWan 第 {target} 段" if target else "构建 HappyWan 提示词"
                conn.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?)", (key, base + 1, pack(script), reason, time.time(), source_hash))
                conn.execute("UPDATE projects SET head=?, updated=? WHERE id=?", (base + 1, time.time(), key))
                conn.execute("UPDATE rewrite_attempts SET state='received' WHERE project=? AND base=? AND shot=? AND instruction=?", attempt)
                conn.execute("DELETE FROM happywan_failed WHERE project=? AND base=? AND fingerprint=?", (key, base, attempt[-1]))
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise WorkbenchError("模型请求超时，可能已计费。同一输入已保留调用记录", 504) from exc
        except WorkbenchError as exc:
            if isinstance(exc, happywan.DraftError):
                raw = exc.candidate
            if exc.status == 422 and isinstance(raw, str) and len(raw.encode()) <= 256 * 1024:
                with self.db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    check(conn)
                    conn.execute("INSERT OR REPLACE INTO happywan_failed VALUES (?, ?, ?, ?)",
                                 (key, base, attempt[-1], raw))
                    conn.execute("INSERT OR IGNORE INTO happywan_runs VALUES (?, ?, ?, ?, ?, NULL)",
                                 (key, base, attempt[-1], time.time(), pack(provenance)))
                    conn.execute("UPDATE happywan_runs SET original=COALESCE(original,?) WHERE project=? AND base=? AND fingerprint=?",
                                 (original_response or raw, key, base, attempt[-1]))
                    conn.execute("UPDATE rewrite_attempts SET state='invalid' WHERE project=? AND base=? AND shot=? AND instruction=?", attempt)
                review = {"source":provenance, "ai":repair_review(), "ai_note":repair_note}
                if isinstance(exc, happywan.VoiceConflict):
                    review.update(rows=happywan.conflict_rows(raw, exc, target), token=token(raw, "voice"),
                                  ai_eligible=bool(happywan.correction_scope(raw, exc, target)))
                if not review.get("rows"):
                    manual_rows = happywan.manual_voice_rows(raw, target)
                    if manual_rows:
                        review.update(manual_rows=manual_rows, token=token(raw, "manual"))
                raise happywan.DraftError(str(exc), raw, review) from None
            raise
        except Exception as exc:
            from requests import Timeout
            if isinstance(exc, Timeout):
                raise WorkbenchError("模型请求超时，可能已计费。同一输入已保留调用记录", 504) from exc
            raise WorkbenchError("未收到可保存的模型结果，可能已计费。请核对模型服务或账单", 502) from exc
        return self.project_details(user, key)

    def source(self, user, key, body, action):
        with self.db() as conn:
            if action != "source-preview":
                conn.execute("BEGIN IMMEDIATE")
            project = self.project(conn, user, key)
            current_hash = auth.digest(project["source"])
            if body.get("source_hash") != current_hash or body.get("base") != project["head"]:
                raise WorkbenchError("原稿或分镜已在其他页面更新，请刷新后重试", 409)
            if action == "source":
                value = source_file.source_text(body.get("source"))
                conn.execute("UPDATE projects SET source=?, updated=? WHERE id=?", (value, time.time(), key))
            else:
                shots = source_shots(project["source"], f"{key}:{project['head']}:{current_hash}")
                if action == "source-preview":
                    return {"base": project["head"], "source_hash": current_hash, "shots": shots}
                if body.get("confirm") is not True:
                    raise WorkbenchError("请先预览拆镜并确认应用")
                number = project["head"] + 1
                conn.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?)",
                             (key, number, pack(shots), "由原稿预览拆分镜", time.time(), current_hash))
                conn.execute("UPDATE projects SET head=?, updated=? WHERE id=?", (number, time.time(), key))
        return self.project_details(user, key)

    def rewrite(self, user, project, target, note, body):
        config = self.config()
        if not self.text_allowed(user, config):
            raise WorkbenchError("当前工作区未启用真实改写", 403)
        limit = body.get("output_tokens")
        if body.get("confirm") is not True or type(limit) is not int or not 512 <= limit <= 1600:
            raise WorkbenchError("请确认一次计费改写及 512 至 1600 个输出 token 的预算")
        api_key = os.getenv("DEEPSEEK_API_KEY")
        if not api_key:
            raise WorkbenchError("文本服务尚未配置", 503)
        from deepseek_postprocess import call_deepseek, extract_content, parse_json_content

        prompt = pack({"instruction": "只重写指定镜头，保留语言、产品事实与时间衔接。返回 timing、visual、dialogue、prompt 四个字符串字段。不要以重制要求作为输出。",
                       "rules": RULES, "brief": project["brief"], "target": target, "revision_request": note})
        if len(prompt.encode()) > 16384:
            raise WorkbenchError("镜头、简述及重制要求合计超过 16 KiB 输入上限")
        attempt = (project["id"], project["head"], target["id"], auth.digest(note))
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self.project(conn, user, project["id"])["head"] != project["head"]:
                raise WorkbenchError("项目已有新版本，请先重新加载", 409)
            if not conn.execute("INSERT OR IGNORE INTO rewrite_attempts VALUES (?, ?, ?, ?, 'started')", attempt).rowcount:
                raise WorkbenchError("该版本的同一镜头和要求已有改写记录，可核对版本或文本服务账单", 409)
        try:
            result = call_deepseek(api_key=api_key, prompt=prompt, api_url=os.getenv("DEEPSEEK_API_URL") or
                                   "https://api.deepseek.com/v1", model=os.getenv("DEEPSEEK_MODEL") or
                                   "deepseek-v4-flash", max_tokens=limit, reasoning_effort="disabled")
            candidate = parse_json_content(extract_content(result))
            edited = script_value([{**candidate, "id": target["id"]}])[0]
        except Exception as exc:
            raise WorkbenchError("未收到可保存的改写结果，可能已计费。请核对文本服务，或手动编辑", 502) from exc
        with self.db() as conn:
            conn.execute("UPDATE rewrite_attempts SET state='received' WHERE project=? AND base=? AND shot=? AND instruction=?", attempt)
        return edited

    def asset(self, conn, user, key, operation, config):
        row = conn.execute("SELECT * FROM assets WHERE id=? AND tenant=?",
                           (check_id(key), user["tenant"])).fetchone()
        if not row:
            raise WorkbenchError("找不到该素材", 404)
        owner = row["owner"] == user["subject"]
        manage = owner or self.can_manage(user, config)
        visibility = row["visibility"]
        if ((visibility == "private" and not owner and operation != "manage") or (operation == "manage" and not manage)
                or (operation in {"original", "use"} and not owner and visibility != "shared")):
            raise WorkbenchError("素材不存在或当前权限不可访问", 404)
        return row

    def asset_view(self, row, user, config):
        owner = row["owner"] == user["subject"]
        return {"id": row["id"], "name": row["name"], "kind": row["kind"], "visibility": row["visibility"],
                "product_id": row["product_id"],
                "basic": bool(row["basic"]), "owned": owner, "manage": owner or self.can_manage(user, config),
                "use": owner or row["visibility"] == "shared"}

    def assets(self, user):
        config = self.config()
        with self.db() as conn:
            return [self.asset_view(row, user, config) | {
                "happywan_analysis": bool(row["has_analysis"] and (row["owner"] == user["subject"] or row["visibility"] == "shared"))
            } for row in conn.execute(
                """SELECT assets.*, analysis.asset IS NOT NULL AS has_analysis FROM assets
                   LEFT JOIN happywan_analysis AS analysis ON analysis.asset=assets.id AND analysis.blob=assets.blob
                   WHERE tenant=? AND (owner=? OR visibility IN ('preview','shared'))
                   ORDER BY basic DESC, created DESC""", self.principal(user))]

    def previous_upload(self, conn, user, upload_id, config):
        if not upload_id:
            return None
        receipt = conn.execute("SELECT asset FROM asset_uploads WHERE tenant=? AND owner=? AND upload_id=?",
                               (*self.principal(user), upload_id)).fetchone()
        if not receipt:
            return None
        try:
            return self.asset_view(self.asset(conn, user, receipt["asset"], "manage", config), user, config)
        except WorkbenchError as exc:
            raise WorkbenchError("这次上传已完成，已上传的素材后来被删除", 409) from exc

    def upload(self, user, handler, query, length, key=None):
        config = self.config()
        name = clean(query.get("name"), 200, "文件名")
        ext = name.rsplit(".", 1)[-1].lower()
        if ext not in ASSET_TYPES or "/" in name or "\\" in name or not 1 <= length <= MAX_UPLOAD:
            raise WorkbenchError("支持 JPG、PNG 和 MP4，单个文件最大 50 MB", 413)
        basic = query.get("basic") == "1"
        if basic and not self.can_manage(user, config):
            raise WorkbenchError(f"仅素材管理员可以标记 {PRODUCT_NAME} 基础素材", 403)
        product = asset_product(query.get("product_id")) or (N1_PRODUCT if basic else None)
        visibility = query.get("visibility", "shared" if product else "private")
        upload_id = query.get("upload_id") if key is None else None
        if upload_id is not None and not platforms.valid_id(upload_id):
            raise WorkbenchError("上传请求标识无效")
        if visibility not in VISIBILITY:
            raise WorkbenchError("共享选项无效")
        blob = uid()
        kind = ASSET_TYPES[ext]
        directory = self.root / "blobs"
        with self.db() as conn:
            duplicate = self.previous_upload(conn, user, upload_id, config)
            if duplicate:
                handler.close_connection = True
                return duplicate
            if key:
                initial = self.asset(conn, user, key, "manage", config)
                if initial["kind"] != kind:
                    raise WorkbenchError("替换原件需保持素材类型")
        original, preview = self.asset_paths(blob, name)
        committed = False
        try:
            with tempfile.TemporaryDirectory(dir=directory) as staging:
                raw = Path(staging) / ("upload." + ext)
                with raw.open("wb") as stream:
                    remaining = length
                    while remaining:
                        block = handler.rfile.read(min(remaining, 128 * 1024))
                        if not block:
                            raise WorkbenchError("文件上传中断")
                        stream.write(block)
                        remaining -= len(block)
                if kind == "image":
                    from PIL import Image, ImageOps
                    with Image.open(raw) as uploaded:
                        if (uploaded.format != ("PNG" if ext == "png" else "JPEG")
                                or uploaded.width * uploaded.height > 24_000_000):
                            raise WorkbenchError("图片格式或尺寸无效")
                        image = ImageOps.exif_transpose(uploaded).convert("RGB")
                        image.thumbnail((480, 480))
                        image.save(preview, "JPEG", quality=66)
                    raw.replace(original)
                else:
                    if not platforms.result_file(raw):
                        raise WorkbenchError("MP4 文件格式无效")
                    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                                    "-i", str(raw), "-map", "0:v:0", "-an", "-vf",
                                    "scale=min(480\\,iw):-2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                                    "-movflags", "+faststart", "-fs", str(MAX_UPLOAD), str(preview)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=45, check=True)
                    raw.replace(original)
                original.chmod(0o644)
                preview.chmod(0o644)
            with self.asset_lock, self.db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                duplicate = self.previous_upload(conn, user, upload_id, config)
                if duplicate:
                    return duplicate
                if key:
                    old = self.asset(conn, user, key, "manage", config)
                    conn.execute("UPDATE assets SET blob=?, name=? WHERE id=?", (blob, name, key))
                    conn.execute("DELETE FROM happywan_analysis WHERE asset=?", (key,))
                else:
                    key = uid()
                    old = None
                    conn.execute("""INSERT INTO assets
                                    (id, tenant, owner, name, kind, blob, visibility, basic, created, product_id)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                 (key, *self.principal(user), name, kind, blob, visibility, int(basic), time.time(),
                                  product))
                    if upload_id:
                        conn.execute("INSERT INTO asset_uploads VALUES (?, ?, ?, ?)",
                                     (*self.principal(user), upload_id, key))
                value = self.asset_view(self.asset(conn, user, key, "manage", config), user, config)
            committed = True
            if old:
                self.remove_blob(old)
            return value
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkbenchError("无法解析素材或生成预览，请检查文件格式和大小", 422) from exc
        finally:
            if not committed:
                original.unlink(missing_ok=True)
                preview.unlink(missing_ok=True)

    def asset_paths(self, blob, name):
        extension = name.rsplit(".", 1)[-1].lower()
        directory = self.root / "blobs"
        return directory / f"{blob}.{extension}", directory / f"{blob}.preview.{'mp4' if extension == 'mp4' else 'jpg'}"

    def remove_blob(self, row):
        for path in self.asset_paths(row["blob"], row["name"]):
            path.unlink(missing_ok=True)
        if row["kind"] == "video":
            self.poster_path(row["blob"]).unlink(missing_ok=True)

    def poster_path(self, blob):
        return self.root / "blobs" / f"{blob}.poster.jpg"

    @staticmethod
    def extract_poster(video, frame):
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                            "-i", str(video), "-vf", "thumbnail=12,scale=480:480:force_original_aspect_ratio=decrease",
                            "-frames:v", "1", "-q:v", "4", "-threads", "1", str(frame)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=12, check=True)
            if not frame.is_file():
                raise OSError("No video frame")
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkbenchError("视频封面暂不可用", 404) from exc

    def prepare_poster(self, user, key):
        config = self.config()
        with self.db() as conn:
            row = self.asset(conn, user, key, "view", config)
        if row["kind"] != "video":
            return
        target = self.poster_path(row["blob"])
        if target.is_file():
            return
        with self.thumbnail_lock:
            if target.is_file():
                return
            _, preview = self.asset_paths(row["blob"], row["name"])
            if not preview.is_file():
                raise WorkbenchError("视频封面暂不可用", 404)
            with tempfile.TemporaryDirectory(dir=target.parent) as folder:
                frame = Path(folder) / "frame.jpg"
                self.extract_poster(preview, frame)
                with self.asset_lock, self.db() as live:
                    latest = self.asset(live, user, key, "view", self.config())
                    if latest["blob"] != row["blob"]:
                        raise WorkbenchError("素材已更新，请刷新", 404)
                    frame.replace(target)

    def manage_asset(self, user, key, body, action):
        config = self.config()
        with self.asset_lock, self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.asset(conn, user, key, "manage", config)
            if action == "delete":
                conn.execute("DELETE FROM assets WHERE id=?", (key,))
                conn.execute("DELETE FROM happywan_analysis WHERE asset=?", (key,))
            elif action == "product":
                if "product_id" not in body:
                    raise WorkbenchError("请选择素材归属")
                conn.execute("UPDATE assets SET product_id=? WHERE id=?", (asset_product(body["product_id"]), key))
            else:
                visibility = body.get("visibility")
                if visibility not in VISIBILITY:
                    raise WorkbenchError("共享选项无效")
                conn.execute("UPDATE assets SET visibility=? WHERE id=?", (visibility, key))
        if action == "delete":
            self.remove_blob(row)
        return {"ok": True}

    def asset_media(self, user, key, action):
        config = self.config()
        with self.db() as conn:
            row = self.asset(conn, user, key, "view" if action in {"preview", "thumbnail"} else "original", config)
        original, preview = self.asset_paths(row["blob"], row["name"])
        if action == "thumbnail":
            path = self.poster_path(row["blob"]) if row["kind"] == "video" else preview
        else:
            path = preview if action == "preview" and not self.asset_view(row, user, config)["use"] else original
        mime = {".png": "image/png", ".mp4": "video/mp4"}.get(path.suffix, "image/jpeg")
        return path, mime, row["name"]

    def accounts(self, user, config):
        observed = self.platform_status.observations(config)
        accounts = {}
        for platform in platforms.CONTRACTS:
            key = "mock-" + platform
            accounts[key] = {"id": key, "binding": key, "platform": platform, "mode": "mock", "label": "模拟账号"}
        if user.get("team_live") and config.get("live") is True:
            for provider, homes in (("jimeng", platforms.PROFILE_HOMES), ("vidu", platforms.VIDU_PROFILE_HOMES)):
                for profile in homes:
                    key = f"real-{provider}-{profile}"
                    record = observed[f"{provider}-{profile}"]
                    grant = record["grant"]
                    accounts[key] = {"id": key, "binding": auth.digest(f"{key}:{grant}" if grant else key)[:32],
                                     "platform": provider, "mode": "live", "grant":grant, "authorization":record["state"],
                                     "profile": profile, "label": f"账号 {int(profile):02d}"}
            for slot in (record for record in observed.values() if record["platform"] == "libtv"):
                if not slot["configured"] or slot["state"] not in {"connected", "personal_connected", "team_required"}:
                    continue
                number = int(slot["id"].rsplit("-", 1)[-1])
                key = f"real-libtv-{number}"
                settings = config.get("libtv_cli", {}).get(str(number), {})
                personal_owner = None
                if user.get("private_libtv") and slot["state"] == "personal_connected" and not settings.get("team_id"):
                    principal = auth.digest(pack(self.principal(user)))
                    candidate = {"platform":"libtv", "transport":"cli", "profile":str(number), "personal_owner":principal}
                    if self.provider(candidate, "personal_access").get("state") == "personal_connected":
                        personal_owner = principal
                if slot["state"] == "personal_connected" and not personal_owner:
                    continue
                accounts[key] = {**settings, "id": key, "binding": auth.digest("cli:" + key)[:32],
                                 "platform": "libtv", "mode": "live", "transport":"cli", "profile":str(number),
                                 "label": slot["label"], "authorization": slot["state"], "personal_owner":personal_owner}
        for record in config.get("accounts", []) if user.get("verified") else ():
            if (not isinstance(record, dict) or record.get("tenant") != user["tenant"]
                    or user["subject"] not in record.get("owners", [])):
                continue
            platform, key, profile, binding = (record.get(name) for name in ("platform", "id", "profile", "binding"))
            if platform == "libtv":
                continue  # LibTV workbench accounts only use the team CLI slots.
            profiles = {"libtv": {"1", "2", "generation"}, "jimeng": platforms.PROFILE_HOMES,
                        "vidu": platforms.VIDU_PROFILE_HOMES}
            if (not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", key)
                    or key.startswith("mock-") or not isinstance(binding, str) or not platforms.valid_id(binding)
                    or platform not in profiles or profile not in profiles[platform]):
                continue
            status = observed[f"{platform}-{profile}"]
            grant = status["grant"]
            accounts[key] = {**record, "mode": "live", "grant":grant, "authorization":status["state"],
                             "binding":auth.digest(f"{binding}:{grant}")[:32] if grant else binding}
        return accounts

    def account(self, user, key, config, bound=None):
        account = self.accounts(user, config).get(key)
        if not account or (bound is not None and bound != account["binding"]):
            raise WorkbenchError("平台账号不可用或原授权已变更", 403)
        return account

    def account_status(self, user, key):
        config = self.config()
        account = self.account(user, key, config)
        if account["mode"] == "mock":
            return {"state": "mock", "detail": "受控模拟，不调用平台"}
        return self.provider(account, "status", refresh=True)

    def provider(self, account, action, *args, **kwargs):
        return platforms.call(self.root, self.pool, account, action, *args, **kwargs)

    def account_authorizations(self, platform, config):
        return [{field:row[field] for field in ("id", "label", "state")}
                for row in self.platform_status.observations(config).values()
                if row["platform"] == platform and row["configured"]]

    def authorize_account(self, user, key, action, body, config):
        entry = self.platform_status.entries(config).get(key)
        if not entry or entry[2] or entry[0] not in {"jimeng", "vidu"}:
            raise WorkbenchError("找不到该授权账号", 404)
        platform, profile, _, _ = entry
        account = {"platform":platform, "profile":profile, "renew":body.get("renew") is True}
        scope = user["context"]
        if action == "begin":
            flow = uid()
            account["token"] = body.get("token") if platform == "vidu" else None
        else:
            flow = check_id(body.get("flow"))
            with self.account_login_lock:
                match = self.account_logins.get(flow)
                if not match or match[:2] != (scope, key) or match[2] <= time.monotonic():
                    raise WorkbenchError("该授权流程已结束或不属于当前会话", 404)
        result = self.provider(account, "authorization_" + action, job=flow)
        if result.get("state") == "waiting" and action == "begin":
            with self.account_login_lock:
                now = time.monotonic()
                self.account_logins = {key:value for key, value in self.account_logins.items() if value[2] > now}
                self.account_logins[flow] = (scope, key, now + 650)
            return {**result, "flow":flow}
        if result.get("state") in {"connected", "already_connected"}:
            self.platform_status.refresh(key, config, force=True)
        return result

    def libtv_login(self, user, slot, config, renew=False):
        account = self.libtv_slot(user, slot, config)
        owner, key = user["context"], uid()
        principal = auth.digest(pack(self.principal(user)))
        pending = self.libtv_teams(user, slot, config)
        if pending.get("state") != "unconnected" and not renew:
            return pending

        def command(action):
            return self.provider({**account, "renew":renew}, action, job=key, owner=principal)

        def poll():
            result = command("login_state")
            if result.get("state") in {"connected", "personal_connected", "team_required", "verification_required", "wrong_team"}:
                self.platform_status.refresh(f"libtv-cli-{slot}", self.config(), force=True)
            return result

        def session_active():
            with self.db() as conn:
                return conn.execute("SELECT 1 FROM sessions WHERE token=? AND expires>?", (owner, time.time())).fetchone() is not None

        return {"window":self.libtv_browser.start(owner, key, lambda: command("login_begin"), poll,
                                                   lambda: command("login_cancel"), session_active)}

    def libtv_teams(self, user, slot, config, selected=None):
        account = self.libtv_slot(user, slot, config)
        owner = auth.digest(pack(self.principal(user)))
        result = self.provider(account, "login_teams" if selected is None else "login_bind", owner=owner, team=selected)
        if result.get("error") == "pending_owner":
            raise WorkbenchError("该次登录已保留，请由发起授权的工作区确认团队", 403)
        if result.get("error") in {"invalid_team", "invalid_account"}:
            raise WorkbenchError("团队选项已更新，请重新核对", 409)
        if not result.get("state"):
            raise WorkbenchError("暂时无法核对 LibTV 登录状态，请稍后重试", 502)
        if selected is not None:
            self.platform_status.refresh(f"libtv-cli-{slot}", config, force=True)
        return result

    @staticmethod
    def libtv_slot(user, slot, config):
        if not user.get("private_libtv") or config.get("live") is not True:
            raise WorkbenchError("请使用本人授权入口", 403)
        return {**config.get("libtv_cli", {}).get(slot, {}), "platform":"libtv", "transport":"cli", "profile":slot}

    def bootstrap(self, user, config):
        if user.get("team_live"):
            self.platform_status.refresh_libtv(config)
        accounts = self.accounts(user, config)
        reference = config.get("default_generation_asset")
        default_ref = None
        if platforms.valid_id(reference):
            with self.db() as conn:
                try:
                    candidate = self.asset(conn, user, reference, "use", config)
                except WorkbenchError:
                    pass
                else:
                    if candidate["kind"] == "image" and candidate["product_id"] == N1_PRODUCT:
                        default_ref = reference
        return {"name": user["name"], "projects": self.projects(user), "platforms": platforms.CONTRACTS,
                "max_duration_input":platforms.MAX_DURATION_INPUT,
                "collections":self.collections(user), "generation_defaults":self.generation_defaults(user, config, accounts),
                "ratios": platforms.RATIOS, "visibility": VISIBILITY, "manage": self.can_manage(user, config),
                "asset_products": ASSET_PRODUCTS, "default_asset_product": N1_PRODUCT,
                "default_generation_asset":default_ref, "default_generation_configured":platforms.valid_id(reference),
                "product_name": PRODUCT_NAME, "default_project_title": DEFAULT_PROJECT_TITLE,
                "live": config.get("live") is True and any(item["mode"] == "live" and self.selectable_account(item, config)
                                                           for item in accounts.values()),
                "text_live": self.text_allowed(user, config),
                "happywan_vision_live": self.text_allowed(user, config) and bool(os.getenv("VISION_API_KEY")),
                "context": user["context"], "selection": not user["verified"],
                "fixture": self.fixture(config) is not None,
                "accounts": [{key: item.get(key) for key in ("id", "label", "mode", "platform", "authorization")}
                             | {"personal":bool(item.get("personal_owner"))} for item in accounts.values()
                             if self.selectable_account(item, config)],
                "template": TEMPLATE_VERSION}

    def generation_defaults(self, user, config, accounts):
        with self.db() as conn:
            for row in conn.execute("""SELECT project, created, spec, items FROM jobs
                    WHERE tenant=? AND owner=? ORDER BY created DESC""", self.principal(user)):
                spec, items = json.loads(row["spec"]), json.loads(row["items"])
                if (spec.get("mode") != "live" or spec.get("personal") and not user.get("private_libtv")
                        or not any(item.get("remote") for item in items)):
                    continue
                platform = spec.get("platform")
                if platform not in platforms.CONTRACTS:
                    continue
                contract = platforms.CONTRACTS[platform]
                settings = {"platform":platform, "duration_mode":"auto", "schedule_mode":"normal"}
                for key, choices in (("model", contract["models"]), ("size", contract["sizes"]), ("ratio", platforms.RATIOS)):
                    if spec.get(key) in choices:
                        settings[key] = spec[key]
                if type(spec.get("count")) is int and 1 <= spec["count"] <= 3:
                    settings["count"] = spec["count"]
                if platform == "vidu" and settings.get("model") == "3.4" and spec.get("schedule_mode") == "nopeak":
                    settings["schedule_mode"] = "nopeak"
                current = accounts.get(spec.get("account"))
                listed = {entry["id"]:entry["state"] for summary in self.platform_status.snapshot(config)
                          for entry in summary["accounts"]}
                status_key = current["id"].removeprefix("real-") if current else ""
                if platform == "libtv" and status_key.startswith("libtv-"):
                    status_key = "libtv-cli-" + status_key.removeprefix("libtv-")
                if (current and current["mode"] == "live" and self.selectable_account(current, config) and current["platform"] == platform
                        and current["binding"] == spec.get("binding")
                        and bool(current.get("personal_owner")) == bool(spec.get("personal"))
                        and listed.get(status_key, current.get("authorization")) not in
                        {"unconnected", "expired", "disconnected", "team_required"}):
                    settings["account"] = current["id"]
                try:
                    refs = self.refs(conn, user, [ref["id"] for ref in spec.get("refs", [])], platform, config, settings.get("model"))
                except WorkbenchError:
                    pass
                else:
                    if [ref["blob"] for ref in refs] == [ref.get("blob") for ref in spec.get("refs", [])]:
                        settings["refs"] = [ref["id"] for ref in refs]
                draft = None
                if spec.get("input_mode") not in {"source", "batch"} and type(spec.get("revision")) is int:
                    saved = conn.execute("SELECT script FROM revisions WHERE project=? AND number=?",
                                         (row["project"], spec["revision"])).fetchone()
                    script = json.loads(saved["script"]) if saved else None
                    if isinstance(script, dict) and script.get("format") == happywan.FORMAT:
                        submitted = {shot["id"]:shot["prompt"] for shot in spec.get("shots", []) if shot.get("raw")}
                        if any(submitted.get(part["id"]) == part["text"] for part in self.render_happywan(row["project"], script)):
                            draft = {key:script["settings"].get(key) for key in ("ratio", "camera", "sound_mode")}
                return {"created":row["created"], "video":settings, "script":draft}
        return None

    @staticmethod
    def selectable_account(account, config):
        if account["mode"] == "mock":
            return config.get("test_simulation") is True
        if account["platform"] == "libtv":
            return account.get("authorization") == "personal_connected" and bool(account.get("personal_owner"))
        return account.get("authorization") == "connected"

    @staticmethod
    def fixture(config):
        path = config.get("mock_fixture")
        if not isinstance(path, str):
            return None
        file = Path(path)
        return file if file.is_absolute() and platforms.result_file(file) else None

    def refs(self, conn, user, ids, platform, config, model=None):
        contract = platforms.CONTRACTS[platform]
        limit = contract.get("model_ref_limits", {}).get(model, contract["limit"])
        if not isinstance(ids, list) or len(ids) > limit or any(not platforms.valid_id(key) for key in ids):
            raise WorkbenchError("参考素材超过平台支持范围")
        if len(ids) != len(set(ids)):
            raise WorkbenchError("参考素材重复")
        refs = []
        for key in ids:
            row = self.asset(conn, user, key, "use", config)
            if row["kind"] not in contract["refs"]:
                raise WorkbenchError("平台不支持该参考素材类型")
            refs.append({field: row[field] for field in ("id", "name", "kind", "blob")})
        return refs

    def studio_preview(self, user, key, body):
        spec = platforms.parameters("vidu", {**body, "model":vidu_studio.MODEL})
        config = self.config()
        with self.db() as conn:
            project = self.project(conn, user, key)
            if body.get("revision") != project["head"] or body.get("source_hash") != auth.digest(project["source"]):
                raise WorkbenchError("项目版本已更新，请刷新后重新预演", 409)
            refs = self.refs(conn, user, body.get("refs", []), "vidu", config, spec["model"])
            result = vidu_studio.job_draft(project, body, spec, refs)
        return {key: result[key] for key in ("job", "ready", "preview_hash")}

    def plan(self, user, body):
        config = self.config()
        collection = None
        draft = None
        if "production_project" in body:
            with self.db() as conn:
                draft = self.production_draft(conn, user, body["production_project"])
            if draft["revision"] != body.get("production_revision") or not draft["settings"]:
                raise WorkbenchError("制作清单未保存或已经变更，请重新打开项目核对", 409)
        elif "collection" in body:
            with self.db() as conn:
                collection = self.collection(conn, user, body["collection"])
            if body.get("collection_revision") != collection["revision"] or not collection["settings"]:
                raise WorkbenchError("集合或参数已变更，请重新打开并保存", 409)
        saved = draft or collection
        if saved:
            checked = [(index, entry) for index, entry in enumerate(saved["entries"], 1) if entry["checked"]]
            body = {"project":saved["id"], "revision":saved.get("head", 1), "input_mode":"batch", **saved["settings"],
                    "entries":[entry["text"] for _, entry in checked],
                    "entry_names":[entry["name"] or f"第 {index} 条" for index, entry in checked],
                    "entry_durations":[entry.get("duration_override") for _, entry in checked],
                    "transient":body.get("transient"), "mock_one_failure":body.get("mock_one_failure")}
        account = self.account(user, body.get("account"), config)
        if not self.selectable_account(account, config):
            raise WorkbenchError("请选择一个已授权且可制作的账号", 409)
        platform = account["platform"]
        studio = body.get("studio")
        original = body.get("input_mode") == "source"
        batch = body.get("input_mode") == "batch"
        spec = platforms.parameters(platform, body, draft_duration=batch or original and "duration_mode" in body)
        with self.db() as conn:
            project = self.project(conn, user, body.get("project"))
            if collection is None and conn.execute("SELECT 1 FROM production_collections WHERE project=?", (project["id"],)).fetchone():
                raise WorkbenchError("请先保存集合，再为勾选的文案核价", 409)
            if body.get("revision") != project["head"]:
                raise WorkbenchError("请先加载并保存最新脚本", 409)
            source_hash = auth.digest(project["source"])
            refs = self.refs(conn, user, body.get("refs", []), platform, config, spec["model"])
            if platform == "vidu" and spec["model"] == vidu_studio.MODEL and not refs:
                raise WorkbenchError("请为 Vidu Q4 作业绑定至少一张已入库图片", 409)
            if batch:
                if studio is not None:
                    raise WorkbenchError("批量文案不能同时使用 Vidu Studio 作业单", 422)
                shots = []
                rows = self.duration_rows(body, platform, spec)
                names = body.get("entry_names", [""] * len(rows))
                if not isinstance(names, list) or len(names) != len(rows):
                    raise WorkbenchError("文案文件名与条目不匹配", 422)
                for index, (row, name) in enumerate(zip(rows, names), 1):
                    text = row.pop("text")
                    if row["error"]:
                        raise WorkbenchError(f"文案 {index}：{row['error']}", 422)
                    name = clean(name, 160, "文案文件名", False)
                    shots.append({"id":auth.digest(f"{project['id']}:batch:{text}:{row['duration']}")[:32],
                                  "timing":f"文案 {index}" + (f" · {name}" if name else ""),
                                  "raw":True, "prompt":text, "visual":"", "dialogue":"",
                                  "duration":row["duration"], "duration_note":row["note"], "duration_basis":row["basis"]})
                if len({shot["id"] for shot in shots}) != len(shots):
                    raise WorkbenchError("批次中有相同文案和时长，请移除重复项。多份成片使用份数设置", 422)
                spec["input_mode"] = "batch"
            elif original:
                if studio is not None or body.get("source_hash") != source_hash:
                    raise WorkbenchError("原稿或制作方式已变更，请重新加载后确认", 409)
                text = project["source"]
                limit = vidu_studio.PROMPT_LIMIT if platform == "vidu" and spec["model"] == vidu_studio.MODEL else 10000
                if not text.strip():
                    raise WorkbenchError("请先在项目中保存原稿", 422)
                if len(text) > limit:
                    raise WorkbenchError(f"{platforms.CONTRACTS[platform]['label']} 所选模型的原稿上限为 {limit} 字符，当前为 {len(text)}。请调整原稿或更换支持该长度的模型", 422)
                shots = [{"id":auth.digest(f"{project['id']}:source:{source_hash}")[:32], "timing":"原稿全文",
                          "raw":True, "prompt":text, "visual":"", "dialogue":""}]
                spec["input_mode"] = "source"
                if "duration_mode" in body:
                    row = self.duration_rows({**body, "entries":[text]}, platform, spec)[0]
                    if row["error"]:
                        raise WorkbenchError(row["error"], 422)
                    spec["duration"] = row["duration"]
                    spec["duration_note"] = row["note"]
                    spec["duration_basis"] = row["basis"]
            elif studio is not None:
                if (platform != "vidu" or spec["model"] != vidu_studio.MODEL or not isinstance(studio, dict)
                        or studio.get("source_hash") != source_hash):
                    raise WorkbenchError("请重新核对 Vidu Q4 作业单和项目版本", 409)
                result = vidu_studio.job_draft(project, studio, spec, refs)
                if studio.get("preview_hash") != result["preview_hash"]:
                    raise WorkbenchError("作业单或绑定素材已更新，请重新离线预演", 409)
                shots = [result["shot"]]
            else:
                row = conn.execute("SELECT script FROM revisions WHERE project=? AND number=?",
                                   (project["id"], project["head"])).fetchone()
                script = json.loads(row["script"])
                choices = self.render_happywan(project["id"], script) if isinstance(script, dict) else script
                selected = body.get("shots")
                if (not isinstance(selected, list) or not selected or not all(platforms.valid_id(key) for key in selected)
                        or len(set(selected)) != len(selected) or set(selected) - {shot["id"] for shot in choices}):
                    raise WorkbenchError("请选择至少一个有效片段")
                shots = [shot for shot in choices if shot["id"] in selected]
            if not original and not batch and studio is None and isinstance(script, dict):
                uploads = {ref["id"]: ref["blob"] for ref in script["manifest"]}
                for part in shots:
                    required = [item["id"] for item in part["uploads"]]
                    if required and (required != [ref["id"] for ref in refs]
                                     or any(uploads[ref["id"]] != ref["blob"] for ref in refs)):
                        raise WorkbenchError("参考素材或顺序与原始提示词不一致，请从脚本区选用该段并核对素材", 409)
                    if spec["duration"] < part["seconds"]:
                        raise WorkbenchError("所选时长短于原始提示词时间轴，请提高时长或选择其他模型", 409)
                shots = [{"id": part["id"], "timing": f"第 {part['number']} 段 · {part['seconds']:g} 秒",
                          "raw": True, "prompt": part["text"], "visual": "", "dialogue": ""} for part in shots]
        if not batch and len(shots) * spec["count"] > 6:
            raise WorkbenchError("单次镜头生成最多提交 6 份，请减少镜头数或份数")
        if any(len(self.prompt(shot)) > 10000 for shot in shots):
            raise WorkbenchError("单镜头生成提示超长")
        mode = account["mode"]
        personal = bool(account.get("personal_owner"))
        if personal and not refs:
            raise WorkbenchError("当前 LibTV 模型需要至少一张有使用权限的参考图")
        quote, balance, quote_reason = None, None, "当前授权仅支持账号读取"
        if mode == "live":
            if config.get("live") is not True:
                raise WorkbenchError("真实生成尚未开启", 409)
            for shot in shots if batch else [None]:
                value = self.provider(account, "quote", {**spec, "duration":shot["duration"]} if shot else spec, refs)
                quote = platforms.quote_value(value.get("credits"))
                quote_reason = value.get("detail") or "平台未返回可核对的免费报价"
                if personal and value.get("state") != "personal_connected":
                    raise WorkbenchError("本人 LibTV 登录暂不可用，请刷新授权状态", 409)
                if spec["schedule_mode"] == "nopeak" and quote is not None and quote != 0:
                    quote, quote_reason = None, "普通闲时未返回零积分报价，请在官方页面核对额度档"
                if shot:
                    shot.update(unit_price=quote, quote_note=quote_reason if quote is None else "")
            if platform != "libtv":
                state = self.provider(account, "status")
                balance = platforms.quote_value(state.get("balance"))
                if state.get("state") != "connected":
                    raise WorkbenchError("该真实账号授权不可用，请刷新账号状态", 409)
        spec.update(project=project["id"], revision=project["head"], title=project["title"], shots=shots,
                    refs=refs, platform=platform, account=account["id"], account_label=account.get("label"),
                    binding=account["binding"], mode=mode, unit_price=quote, balance_at_quote=balance, source_hash=source_hash,
                    transport=account.get("transport"), personal=personal,
                    transient=mode == "mock" and body.get("transient") is True)
        if batch and mode == "mock":
            for shot in shots:
                shot.update(unit_price=0, quote_note="")
            spec["mock_one_failure"] = body.get("mock_one_failure") is True
        if batch:
            prices = [shot["unit_price"] for shot in shots]
            if any(price is None for price in prices):
                quote_reason = "批次中有文案未返回可核对的报价"
            spec["unit_price"] = None
            spec["total_price"] = None if None in prices else sum(prices) * spec["count"]
        if collection:
            spec["collection_revision"] = collection["revision"]
        if draft:
            spec["production_revision"] = draft["revision"]
        key = uid()
        with self.db() as conn:
            conn.execute("DELETE FROM plans WHERE expires<=?", (time.time(),))
            conn.execute("INSERT INTO plans VALUES (?, ?, ?, ?, ?)",
                         (key, *self.principal(user), pack(spec), time.time() + 600))
        quantity = len(shots) * spec["count"]
        price = self.plan_price(spec)
        unknown_charge = self.unknown_price(spec)
        enough = price is not None and (balance is None or balance >= price)
        return {"id": key, "spec": self.public_spec(spec), "quantity": quantity, "price": price, "balance": balance,
                "reason": quote_reason if price is None else "该账号可查询的积分余额不足" if not enough else None,
                "official_url": platforms.OFFICIAL_WEB.get(platform) if mode == "live" and price is None and not personal else None,
                "unknown_charge": unknown_charge,
                "can_submit": mode == "mock" or config.get("live") is True and (enough or unknown_charge)}

    @staticmethod
    def duration_rows(body, platform, spec):
        entries = body.get("entries")
        if not isinstance(entries, list) or not entries:
            raise WorkbenchError("请填写至少一条文案", 422)
        overrides = body.get("entry_durations", [None] * len(entries))
        if not isinstance(overrides, list) or len(overrides) != len(entries) or any(
                value is not None and not platforms.valid_duration_input(value) for value in overrides):
            raise WorkbenchError(f"单条时长须与文案一一对应，并填写 1–{platforms.MAX_DURATION_INPUT} 的整数秒", 422)
        contract = platforms.CONTRACTS[platform]
        supported = platforms.model_durations(contract, spec["model"])
        limit = vidu_studio.PROMPT_LIMIT if platform == "vidu" and spec["model"] == vidu_studio.MODEL else 10000
        rows = []
        for text, override in zip(entries, overrides):
            result = {"text":text, "error":"", "duration":None, "note":"", "basis":None}
            try:
                text = source_file.source_text(text)
                if not text.strip() or len(text) > limit:
                    raise WorkbenchError(f"请填写文案，{contract['label']} 所选模型最多 {limit} 字符（当前 {len(text)} 字符）", 422)
                estimate = durations.estimate(text)
                mode = body.get("duration_mode", "manual")
                edited = mode == "auto" and override is not None
                manual = override if edited else spec["duration"]
                applies_manual = edited or mode == "manual" or estimate["kind"] == "unknown"
                if applies_manual and manual not in supported:
                    label = "本条指定" if edited else "统一手动" if mode == "manual" else "统一兜底"
                    raise WorkbenchError(f"{label}的 {manual} 秒不受当前模型支持，支持 {platforms.duration_label(supported)}", 422)
                chosen = durations.choose(estimate, supported, manual, "manual" if edited else mode)
                observation = estimate["note"]
                if estimate["seconds"] is not None:
                    observation += f" {estimate['seconds']:g} 秒"
                basis = ("override" if edited else "manual" if mode == "manual" else
                         "fallback" if estimate["seconds"] is None else estimate["kind"])
                head = {"override":"本条指定", "manual":"手动设置", "fallback":"统一兜底"}.get(basis, "自动匹配")
                result.update(text=text, duration=chosen, note=f"{head} {chosen} 秒 · {observation}", basis=basis)
            except WorkbenchError as error:
                result["error"] = str(error)
            rows.append(result)
        return rows

    def preview_durations(self, user, body):
        with self.db() as conn:
            project = self.project(conn, user, body.get("project"))
        if body.get("input_mode") == "source":
            if not project["source"].strip():
                return []
            body = {**body, "entries":[project["source"]]}
        elif body.get("input_mode") == "batch" and body.get("entries") == []:
            return []
        platform = body.get("platform")
        if not isinstance(platform, str):
            raise WorkbenchError("请选择平台", 422)
        spec = platforms.parameters(platform, body, draft_duration=True)
        return [{key: value for key, value in row.items() if key != "text"}
                for row in self.duration_rows(body, platform, spec)]

    @staticmethod
    def plan_price(spec):
        if spec["mode"] == "mock":
            return 0
        if spec.get("input_mode") == "batch":
            return spec["total_price"]
        return None if spec["unit_price"] is None else spec["unit_price"] * len(spec["shots"]) * spec["count"]

    @staticmethod
    def unknown_price(spec):
        if not spec.get("personal") or spec["mode"] != "live":
            return False
        if spec.get("input_mode") == "batch":
            return all(shot["unit_price"] is None for shot in spec["shots"])
        return spec["unit_price"] is None

    @staticmethod
    def public_spec(spec):
        return {key: value for key, value in spec.items() if key not in {"binding", "refs"}} | {
            "refs": [{key: value for key, value in ref.items() if key != "blob"} for ref in spec["refs"]]
        }

    @staticmethod
    def prompt(shot):
        if shot.get("raw"):
            return shot["prompt"]
        return "\n".join((shot["prompt"], shot["visual"], shot["dialogue"]))

    def confirm(self, user, body):
        config = self.config()
        key = check_id(body.get("plan"))
        budget = platforms.quote_value(body.get("budget"))
        if body.get("confirm") is not True or budget is not None and budget > 1_000_000:
            raise WorkbenchError("请确认账号、范围、数量和积分预算")
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = conn.execute("SELECT * FROM plans WHERE id=? AND tenant=? AND owner=? AND expires>?",
                                (key, *self.principal(user), time.time())).fetchone()
            existing = conn.execute("SELECT * FROM jobs WHERE id=? AND tenant=? AND owner=?",
                                    (key, *self.principal(user))).fetchone()
            if existing:
                return self.job_view(self.job(conn, user, key))
            if not plan:
                raise WorkbenchError("确认单已过期或不存在，请重新报价", 404)
            spec = json.loads(plan["spec"])
            account = self.account(user, spec["account"], config, spec["binding"])
            if spec["mode"] != account["mode"] or not self.selectable_account(account, config):
                raise WorkbenchError("原确认单的账号或授权已变更，请重新核价", 409)
            personal = spec.get("personal") is True and bool(account.get("personal_owner"))
            batch = spec.get("input_mode") == "batch"
            unknown_charge = personal and self.unknown_price(spec) and body.get("unknown_charge") is True
            if not unknown_charge and budget is None:
                raise WorkbenchError("请核对积分预算或明确同意费用未知")
            project = self.project(conn, user, spec["project"])
            if "collection_revision" in spec and self.collection(conn, user, project["id"])["revision"] != spec["collection_revision"]:
                raise WorkbenchError("集合已变更，请重新核价", 409)
            if "production_revision" in spec and self.production_draft(conn, user, project["id"])["revision"] != spec["production_revision"]:
                raise WorkbenchError("制作清单已变更，请重新核价", 409)
            original = spec.get("input_mode") == "source"
            if not batch and ((not original and project["head"] != spec["revision"])
                              or spec.get("source_hash") != auth.digest(project["source"])):
                raise WorkbenchError("脚本版本已更改，请重新报价", 409)
            if spec["refs"] != self.refs(conn, user, [ref["id"] for ref in spec["refs"]], spec["platform"], config, spec["model"]):
                raise WorkbenchError("参考素材已变更，请重新报价", 409)
            price = self.plan_price(spec)
            balance = spec.get("balance_at_quote")
            if spec["mode"] == "live" and (config.get("live") is not True or account["mode"] != "live"
                    or not unknown_charge and (price is None or price > budget or balance is not None and price > balance)):
                raise WorkbenchError("当前未启用真实生成，或没有可核对且在预算内的平台报价", 409)
            fingerprint_data = {field: spec[field] for field in (
                "project", "revision", "shots", "refs", "platform", "binding", "mode",
                "model", "ratio", "size", "duration", "count", "transient")}
            if original:
                fingerprint_data["revision"] = spec["source_hash"]
                fingerprint_data["input_mode"] = "source"
            if spec.get("schedule_mode", "normal") != "normal":
                fingerprint_data["schedule_mode"] = spec["schedule_mode"]
            if personal:
                fingerprint_data["personal"] = True
            if batch:
                fingerprint_data = {"batch":sorted(self.manuscript_keys(spec))}
            fingerprint = auth.digest(pack(fingerprint_data))
            existing = conn.execute("SELECT * FROM jobs WHERE tenant=? AND owner=? AND fingerprint=?",
                                    (*self.principal(user), fingerprint)).fetchone()
            if existing:
                return self.job_view(existing)
            if batch or original:
                current_keys = self.manuscript_keys(spec)
                prior_jobs = conn.execute("SELECT spec FROM jobs WHERE tenant=? AND owner=? AND project=?",
                                          (*self.principal(user), project["id"]))
                for row in prior_jobs:
                    submitted = json.loads(row["spec"])
                    if submitted.get("input_mode") not in {"source", "batch"} or not (
                            batch or submitted["input_mode"] == "batch"):
                        continue
                    if current_keys.intersection(self.manuscript_keys(submitted)):
                        raise WorkbenchError("有文案已按相同设置建任务。请回查原任务，或移除已有文案后重新确认", 409)
            spec["budget"] = None if unknown_charge else budget
            spec["unknown_charge"] = unknown_charge
            real = spec["mode"] == "live"
            now = time.time()
            state = "confirmed" if real else "queued"
            items = [{"id": uid(), "shot": shot["id"], "sample": index + 1, "state": state, "message": "",
                      "remote": [], "started": now} for shot in spec["shots"] for index in range(spec["count"])]
            reserved = real and not batch
            if reserved and not self.worker_slots.acquire(blocking=False):
                raise WorkbenchError("制作通道正忙，请在本次报价有效期内重新确认", 429)
            try:
                conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (key, *self.principal(user), spec["project"], pack(spec), fingerprint, pack(items), now))
                row = conn.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
                conn.commit()
                if real and batch:
                    self.enqueue_batch(user, key, spec, account, items)
                elif reserved:
                    threading.Thread(target=self.run_confirmed, args=(user, key, spec, account, items),
                                     daemon=True, name="production-submit").start()
            except Exception:
                if reserved:
                    self.worker_slots.release()
                raise
        return self.job_view(row)

    @staticmethod
    def manuscript_keys(spec):
        shared = {key: spec.get(key) for key in ("project", "platform", "binding", "mode", "model", "ratio", "size", "count")}
        shared["refs"] = [[ref["id"], ref["blob"], ref["kind"]] for ref in spec["refs"]]
        return {auth.digest(pack({**shared, "duration":shot.get("duration", spec["duration"]), "prompt":shot["prompt"]}))
                for shot in spec["shots"]}

    def enqueue_batch(self, user, key, spec, account, items):
        with self.batch_queue_lock:
            if self.batch_dispatcher is None:
                self.batch_dispatcher = threading.Thread(target=self.dispatch_batches, daemon=True,
                                                          name="production-batch")
                self.batch_dispatcher.start()
            self.batch_pending.update(item["id"] for item in items)
            self.batch_queue.put((user, key, spec, account, items))

    def dispatch_batches(self):
        while True:
            user, key, spec, account, items = self.batch_queue.get()
            try:
                for item in items:
                    self.worker_slots.acquire()
                    try:
                        self.run_confirmed(user, key, spec, account, [item])
                    except (WorkbenchError, sqlite3.Error):
                        # A durable, unclaimed item can be retried after interruption.
                        pass
                    finally:
                        with self.batch_queue_lock:
                            self.batch_pending.discard(item["id"])
            finally:
                self.batch_queue.task_done()

    def run_confirmed(self, user, key, spec, account, confirmed):
        try:
            for approved in confirmed:
                with self.db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    items = json.loads(self.job(conn, user, key)["items"])
                    item = next(entry for entry in items if entry["id"] == approved["id"])
                    if item["state"] != "confirmed":
                        continue
                    item.update(state="submitting", started=time.time(), claim=uid())
                    conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
                self.run_item(user, key, spec, account, item, "submit")
        finally:
            self.worker_slots.release()

    def job(self, conn, user, key):
        row = conn.execute("""SELECT * FROM jobs WHERE id=? AND tenant=? AND owner=?
                           AND NOT EXISTS (SELECT 1 FROM project_trash WHERE project=jobs.project)""",
                           (check_id(key), *self.principal(user))).fetchone()
        if not row or json.loads(row["spec"]).get("personal") and not user.get("private_libtv"):
            raise WorkbenchError("找不到该任务", 404)
        return row

    def job_view(self, row):
        spec = json.loads(row["spec"])
        items = json.loads(row["items"])
        return {"id": row["id"], "spec": self.public_spec(spec), "created": row["created"],
            "items": [{key: value for key, value in item.items() if key not in {"remote", "claim"}} for item in items]}

    def retry_batch_item(self, user, key, item_id, body):
        attempt = body.get("attempt")
        if body.get("confirm") is not True or type(attempt) is not int or attempt < 0:
            raise WorkbenchError("请确认仅重试这一份成片及原费用条件", 422)
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.job(conn, user, key)
            spec, items = json.loads(row["spec"]), json.loads(row["items"])
            item = next((entry for entry in items if entry["id"] == item_id), None)
            if not item or spec.get("input_mode") != "batch":
                raise WorkbenchError("找不到可重试的批次成片", 404)
            current = item.get("attempt", 0)
            if attempt < current:
                return self.job_view(row)
            if attempt != current or not item.get("retry_safe") or item["state"] != "failed" or item["remote"]:
                raise WorkbenchError("本项未确认可以重试，请回查原任务，避免重复扣费", 409)
            real = spec["mode"] == "live"
            config = self.config()
            account = self.account(user, spec["account"], config, spec["binding"])
            if real and (config.get("live") is not True or spec["refs"] != self.refs(
                    conn, user, [ref["id"] for ref in spec["refs"]], spec["platform"], config, spec["model"])):
                raise WorkbenchError("素材或真实生成权限已变更", 409)
            item.update(state="confirmed" if real else "queued", retry_safe=False, attempt=current + 1,
                        message="已确认仅重试本项", started=time.time())
            conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
            updated = self.job_view(self.job(conn, user, key))
            conn.commit()
            if real:
                self.enqueue_batch(user, key, spec, account, [item])
            return updated

    def jobs(self, user, project):
        with self.db() as conn:
            self.project(conn, user, project)
            return [self.job_view(row) for row in conn.execute(
                "SELECT * FROM jobs WHERE project=? AND tenant=? AND owner=? ORDER BY created DESC LIMIT 40",
                (project, *self.principal(user))) if user.get("private_libtv") or not json.loads(row["spec"]).get("personal")]

    def advance(self, user, key):
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.job(conn, user, key)
            spec, items = json.loads(row["spec"]), json.loads(row["items"])
            config = self.config()
            if spec["mode"] == "mock":
                for index, item in enumerate(items):
                    state = item["state"]
                    if state == "queued" and index == 0 and spec.get("mock_one_failure") and not item.get("attempt"):
                        item.update(state="failed", retry_safe=True, message="模拟失败：未向平台提交")
                    elif state == "queued":
                        item.update(state="running", message="模拟平台已接单")
                    elif state == "running" and spec["transient"]:
                        item.update(state="query_error", message="模拟状态查询超时，刷新可续查原任务")
                    elif state in {"running", "query_error"}:
                        if self.fixture(config):
                            item.update(state="succeeded", message="模拟完成，使用站内测试视频")
                        else:
                            item.update(state="query_error", message="测试视频待管理员配置，可续查原任务")
                conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
            else:
                account = self.account(user, spec["account"], config, spec["binding"])
                now = time.time()
                with self.batch_queue_lock:
                    waiting = self.batch_pending.intersection(item["id"] for item in items)
                for item in items:
                    if item["state"] == "queued" or (item["state"] == "confirmed" and item["id"] not in waiting
                                                     and now - item["started"] > 480):
                        item.update(state="failed", retry_safe=spec.get("input_mode") == "batch",
                                    message="提交未开始，请核对原任务记录后决定后续操作")
                    if item["state"] in {"submitting", "checking"} and now - item.get("started", now) > 100:
                        item.update(state="query_error" if item["remote"] else "unknown",
                                    message="上次请求中断，原任务不会自动重提")
                        item.pop("claim", None)
                busy = any(item["state"] in {"submitting", "checking"} for item in items)
                candidates = [
                    item for item in items if item["state"] in {"running", "query_error", "unknown"}
                    and (item["remote"] or item["state"] == "unknown")]
                if candidates and not busy and self.worker_slots.acquire(blocking=False):
                    item = min(candidates, key=lambda candidate: candidate["started"])
                    claim = uid()
                    item.update(state="checking", started=now, claim=claim)
                    conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
                    conn.commit()
                    worker = threading.Thread(target=self.run_item, args=(user, key, spec, account, item, "poll"),
                                              daemon=True, name="production-platform")
                    worker.start()
                else:
                    conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
            return self.job_view(self.job(conn, user, key))

    def run_item(self, user, key, spec, account, item, action):
        result = {}
        try:
            self.execute_item(user, spec, account, item, action, result)
        except Exception:
            result = {"state": "unknown" if action == "submit" else "query_error",
                      "message": "上游响应未能确认。请续查原任务，避免重复扣费"}
        finally:
            try:
                with self.db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    items = json.loads(self.job(conn, user, key)["items"])
                    current = next(entry for entry in items if entry["id"] == item["id"])
                    if current.get("claim") == item.get("claim"):
                        current.update(result)
                        current.pop("claim", None)
                        conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
            finally:
                if action == "poll":
                    self.worker_slots.release()

    def execute_item(self, user, spec, account, item, action, result):
        config = self.config()
        self.account(user, account["id"], config, spec["binding"])
        payload = {**spec, "count": 1}
        if action == "submit":
            shot = next(shot for shot in spec["shots"] if shot["id"] == item["shot"])
            payload["prompt"] = self.prompt(shot)
            payload["duration"] = shot.get("duration", spec["duration"])
            unit_price = shot.get("unit_price", spec["unit_price"])
            payload["unit_price"] = unit_price
            retry_safe = spec.get("input_mode") == "batch"
            with self.asset_lock:
                try:
                    with self.db() as conn:
                        refs = self.refs(conn, user, [ref["id"] for ref in spec["refs"]], spec["platform"], config, spec["model"])
                except WorkbenchError:
                    result.update(state="failed", retry_safe=retry_safe, message="参考素材权限已变更，请重新选择")
                    return
                if spec["refs"] != refs or config.get("live") is not True:
                    result.update(state="failed", retry_safe=retry_safe, message="参考素材或真实生成开关已变更")
                    return
                quote = self.provider(account, "quote", payload, refs)
                current = platforms.quote_value(quote.get("credits"))
                if spec.get("personal"):
                    if quote.get("state") != "personal_connected" or not spec.get("unknown_charge"):
                        result.update(state="failed", retry_safe=retry_safe, message="个人授权失效或未确认未知费用")
                        return
                elif current is None or unit_price is None or current > unit_price:
                    result.update(state="failed", retry_safe=retry_safe, message="实时价格超出确认范围或无法核对")
                    return
                if spec["platform"] != "libtv":
                    state = self.provider(account, "status")
                    balance = platforms.quote_value(state.get("balance"))
                    if state.get("state") != "connected" or balance is not None and balance < current:
                        result.update(state="failed", retry_safe=retry_safe, message="账号授权失效或可查询积分不足")
                        return
                response = self.provider(account, action, payload, refs, job=item["id"])
        else:
            remote = item["remote"]
            if not remote and spec["platform"] != "libtv":
                recorded = self.provider(account, "recover", job=item["id"])
                remote = recorded.get("remote")
                if not remote:
                    result.update(state="unknown", message="未收到平台任务号，请按原确认单时间核对平台记录")
                    return
                result["remote"] = remote
            response = self.provider(account, action, remote=remote, job=item["id"])
        if response.get("remote"):
            result["remote"] = response["remote"]
        if action == "submit":
            if response.get("error") == "host_live_disabled":
                result.update(state="failed", message="宿主机未开启真实生成")
                return
            if spec.get("personal") and response.get("state") in {"running", "failed"}:
                result.update(state=response["state"], message=response.get("message", "已开始，可回查原任务"))
            else:
                result.update(state="running" if result.get("remote") else "unknown", message=
                              "已接单，可续查原任务" if result.get("remote") else "平台接单状态待核对，可尝试回查原任务")
        elif response.get("state") == "succeeded":
            if spec["platform"] == "libtv" and spec.get("transport") != "cli":
                platforms.fetch_libtv_media(response.get("media", ""), self.root / "results" / f"{item['id']}.mp4",
                                            account.get("media_domains", []))
            result.update(state="succeeded", message="平台成片已存入工作台")
        elif response.get("error"):
            result.update(state="query_error", message="平台回查失败，请刷新原任务")
        else:
            state = response.get("state", "query_error")
            if not item["remote"] and not result.get("remote") and state == "running":
                state = "unknown"
            result.update(state=state, message=response.get("message", "等待平台返回原任务结果"))

    def completed_job(self, conn, user, key, item_id):
        row = self.job(conn, user, key)
        item = next((item for item in json.loads(row["items"]) if item["id"] == item_id), None)
        if not item or item["state"] != "succeeded":
            raise WorkbenchError("成片尚不可用", 404)
        return row, item

    def subtitle_source(self, conn, job, item):
        spec = json.loads(job["spec"])
        shot = next((shot for shot in spec.get("shots", []) if shot["id"] == item["shot"]), None)
        revision = spec.get("revision")
        unavailable = {"reason":"没有可核对的提交脚本或逐句时码，可手动添加字幕。"}
        if not shot:
            return unavailable
        mode = spec.get("input_mode")
        prompt = self.prompt(shot)
        version = auth.digest(prompt)
        if mode == "source" and spec.get("source_hash") != version:
            return unavailable
        if mode not in {"source", "batch"} and shot.get("raw") and type(revision) is int:
            saved = conn.execute("SELECT script FROM revisions WHERE project=? AND number=?",
                                 (job["project"], revision)).fetchone()
            script = json.loads(saved["script"]) if saved else None
            if isinstance(script, dict) and script.get("format") == happywan.FORMAT:
                part = next((part for part in self.render_happywan(job["project"], script)
                             if part["id"] == shot["id"] and part["text"] == prompt), None)
                if part:
                    timeline = script["parts"][part["number"] - 1]["timeline"]
                    start = happywan.ticks(timeline[0]["start"])
                    cues = [{"start":(happywan.ticks(row["start"]) - start) * 100,
                             "end":(happywan.ticks(row["end"]) - start) * 100, "text":row["voice"]["text"],
                             "language":row["voice"]["language"], "timing":"script",
                             "speaker":"machine" if row["voice"]["kind"] == "device" else "person", "speaker_checked":False}
                            for row in timeline if row["voice"]]
                    if not cues:
                        return {"reason":"提交的脚本段没有发声台词，可手动添加字幕。"}
                    return {"revision":revision, "segment":part["number"], "cues":cues}
        cues = subtitles.from_manuscript(prompt)
        if cues:
            return {"revision":revision, "source_version":version[:10], "cues":cues,
                    "snapshot_kind": "manuscript" if mode in {"source", "batch"} else "prompt",
                    "entry":shot["timing"] if mode == "batch" else None}
        if mode in {"source", "batch"}:
            return {"reason":"本片使用确认时的原稿，但缺少可核对的逐句时码、语种或发声人，可手动添加字幕。"}
        return unavailable

    def job_subtitles(self, user, key, item_id, body=None):
        if body is not None:
            video, _, _ = self.job_media(user, key, item_id)
            cues = subtitles.validate(body.get("cues"), subtitles.media_duration(video))
            style = subtitles.style(body.get("style"))
        with self.db() as conn:
            if body is not None:
                conn.execute("BEGIN IMMEDIATE")
            job, item = self.completed_job(conn, user, key, item_id)
            row = conn.execute("SELECT revision, cues, style FROM job_subtitles WHERE job=? AND item=?",
                               (key, item_id)).fetchone()
            revision = row["revision"] if row else 0
            if body is None:
                return {"revision":revision, "cues":json.loads(row["cues"]) if row else [],
                        "style":subtitles.style(json.loads(row["style"]) if row["style"] else None) if row else None,
                        "source":self.subtitle_source(conn, job, item)}
            if type(body.get("revision")) is not int or body["revision"] != revision:
                raise WorkbenchError("字幕已在其他页面保存。请先导出当前修改，再关闭并重开成片核对新版本", 409)
            conn.execute("""INSERT INTO job_subtitles VALUES (?, ?, ?, ?, ?) ON CONFLICT(job, item)
                            DO UPDATE SET revision=excluded.revision, cues=excluded.cues, style=excluded.style""",
                         (key, item_id, revision + 1, pack(cues), pack(style)))
        output, _ = self.subtitle_output(user, key, item_id)
        return {"revision":revision + 1, "output":output}

    def subtitle_snapshot(self, user, key, item_id):
        media = self.job_media(user, key, item_id)
        with self.db() as conn:
            self.completed_job(conn, user, key, item_id)
            row = conn.execute("SELECT revision, cues, style FROM job_subtitles WHERE job=? AND item=?",
                               (key, item_id)).fetchone()
        cues = json.loads(row["cues"]) if row else []
        if not cues:
            return media, row["revision"] if row else 0, None, [], None
        style = subtitles.style(json.loads(row["style"]) if row["style"] else None)
        stat = media[0].stat()
        fingerprint = auth.digest(pack(["hard-subtitles-v4-balanced-layout", key, item_id, row["revision"], row["cues"], row["style"],
                                        str(media[0]), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]))
        return media, row["revision"], fingerprint, cues, style

    def subtitle_layout(self, user, key, item_id):
        media, revision, _, cues, style = self.subtitle_snapshot(user, key, item_id)
        return {"revision":revision, **(subtitles.media_layout(media[0], cues, style) if cues else {"cues":[], "ass":""})}

    def subtitle_output(self, user, key, item_id, retry=False):
        media, revision, fingerprint, cues, style = self.subtitle_snapshot(user, key, item_id)
        if not cues:
            return {"state":"original", "revision":revision}, media
        target = self.root / "results" / (fingerprint + ".subtitled.mp4")
        with self.subtitle_lock:
            if platforms.result_file(target):
                return {"state":"ready", "revision":revision}, (target, media[1], media[2])
            slot = (key, item_id)
            pending = self.subtitle_pending.get(slot)
            if pending and pending[0] == fingerprint and not (retry and pending[1]):
                error = pending[1]
                return {"state":"failed" if error else "processing", "revision":revision, "error":error}, None
            if self.subtitle_worker is None:
                self.subtitle_worker = threading.Thread(target=self.run_subtitle_queue, name="production-subtitles", daemon=True)
                self.subtitle_worker.start()
            self.subtitle_pending[slot] = (fingerprint, "")
            self.subtitle_queue.put((user, key, item_id, media[0], target, fingerprint, cues, style))
        return {"state":"processing", "revision":revision}, None

    def run_subtitle_queue(self):
        while True:
            user, key, item_id, source, target, fingerprint, cues, style = self.subtitle_queue.get()
            slot = (key, item_id)
            error = ""
            try:
                if self.subtitle_snapshot(user, key, item_id)[2] != fingerprint:
                    continue
                with tempfile.TemporaryDirectory(dir=target.parent, prefix="subtitle-") as folder:
                    result = subtitles.burn_video(source, Path(folder), cues, style)
                    if not platforms.result_file(result):
                        raise WorkbenchError("压制没有生成可用的 MP4，请重试。", 422)
                    if self.subtitle_snapshot(user, key, item_id)[2] == fingerprint:
                        result.replace(target)
            except WorkbenchError as exc:
                error = str(exc)
            except (OSError, sqlite3.Error, ValueError, KeyError):
                error = "字幕压制失败，请重试。"
            finally:
                with self.subtitle_lock:
                    if self.subtitle_pending.get(slot, (None, ""))[0] == fingerprint:
                        if error:
                            self.subtitle_pending[slot] = (fingerprint, error)
                        else:
                            self.subtitle_pending.pop(slot, None)
                self.subtitle_queue.task_done()

    def job_output_media(self, user, key, item_id, revision=None):
        status, media = self.subtitle_output(user, key, item_id)
        if revision is not None and revision != str(status["revision"]):
            raise WorkbenchError("字幕版本已更新，请刷新成片后再试", 409)
        if status["state"] == "failed":
            raise WorkbenchError(status["error"], 422)
        if not media:
            raise WorkbenchError("正在压制字幕，请等完成后再下载", 409)
        return media

    def job_media(self, user, key, item_id):
        with self.db() as conn:
            row, _ = self.completed_job(conn, user, key, item_id)
            spec = json.loads(row["spec"])
        if spec["mode"] == "mock":
            path = self.fixture(self.config())
        elif spec["platform"] == "libtv" and spec.get("transport") != "cli":
            path = self.root / "results" / f"{item_id}.mp4"
        else:
            path = self.root.parent / platforms.SOCKET_FILE.parent / "workbench-results" / item_id / "result.mp4"
        if not path or not platforms.result_file(path):
            raise WorkbenchError("成片文件暂不可用", 404)
        return path, "video/mp4", ("模拟片段" if spec["mode"] == "mock" else f"{PRODUCT_NAME}片段") + "-" + item_id[:8] + ".mp4"

    def job_poster(self, user, key, item_id):
        video, _, _ = self.job_media(user, key, item_id)
        stat = video.stat()
        digest = auth.digest(f"{video}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}")
        target = self.root / "results" / f"{digest}.poster.jpg"
        if not target.is_file():
            with self.thumbnail_lock:
                if not target.is_file():
                    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
                        frame = Path(folder) / "frame.jpg"
                        self.extract_poster(video, frame)
                        self.job_media(user, key, item_id)
                        frame.replace(target)
        return target, "image/jpeg", "成片封面.jpg"


def respond(handler, status, payload=None, *, location=None, cookies=(), html=False):
    body = (payload.encode() if html else pack(payload).encode()) if payload is not None else b""
    handler.send_response(status)
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if location:
        handler.send_header("Location", location)
    for value in cookies:
        handler.send_header("Set-Cookie", value)
    if payload is not None:
        handler.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def request_length(handler):
    try:
        return int(handler.headers.get("Content-Length", "0"))
    except ValueError as exc:
        raise WorkbenchError("请求长度无效") from exc


def request_json(handler, length, limit=384 * 1024):
    if length > limit:
        raise WorkbenchError(f"本次请求超过 {limit // 1024} KB，请缩减总文本体积后再试，未截断文案", 413)
    if length < 1 or handler.headers.get_content_type() != "application/json":
        raise WorkbenchError("请求格式无效", 415)
    value = json.loads(handler.rfile.read(length))
    if not isinstance(value, dict):
        raise WorkbenchError("请求必须是 JSON 对象")
    return value


def handle(handler, parsed, workbench, serve_file, render, directory):
    if parsed.path == PAGE and handler.command in {"GET", "HEAD"}:
        respond(handler, 200, render(), html=True)
        return True
    if not parsed.path.startswith(API + "/"):
        return False
    method = handler.command
    path = parsed.path[len(API):]
    try:
        config = workbench.config()
        oauth = auth.oauth_settings(config.get("oauth"))
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12)
        params = {key: values[0] for key, values in query.items()}
        lan = os.getenv("WEB_PORT") == "4003" and auth.is_lan(handler)
        if method == "GET" and path == "/auth":
            respond(handler, 200, {"oauth": bool(oauth), "selection": lan})
            return True
        if lan and method == "GET" and path == "/directory":
            respond(handler, 200, [{key: entry[key] for key in ("id", "name", "avatarUrl")}
                                   for entry in directory(refresh=True)])
            return True
        if lan and method == "POST" and path == "/select":
            auth.ensure_origin(handler, oauth, lan=True)
            body = request_json(handler, request_length(handler))
            selected = next((entry for entry in directory(refresh=False) if entry["id"] == body.get("id")), None)
            if not selected:
                raise WorkbenchError("该人员不在当前飞书目录中", 404)
            auth.clear_session(workbench.db, handler)
            token = auth.issue_session(workbench.db, oauth["tenant"] if oauth else "feishu-lan",
                                       selected["subject"], selected["name"], verified=False)
            respond(handler, 200, {"ok": True}, cookies=(auth.lan_cookie(token, 8 * 3600),
                                                        auth.cookie(SESSION, "", 0)))
            return True
        if method == "GET" and path == "/oauth/start":
            destination, state = auth.oauth_start(workbench.db, oauth)
            respond(handler, 303, location=destination, cookies=(state,))
            return True
        if method == "GET" and path == "/oauth/callback":
            token = auth.oauth_finish(workbench.db, handler, oauth, query)
            auth.clear_session(workbench.db, handler)
            respond(handler, 303, location=PAGE, cookies=(token, auth.cookie(STATE, "", 0, API + "/oauth/callback"),
                                                         auth.lan_cookie("", 0)))
            return True
        user = auth.authenticate(workbench.db, handler)
        user["team_live"] = lan
        user["private_libtv"] = user["verified"] or (lan and _operator(handler))
        if (window := re.fullmatch(r"/libtv-window/([a-f0-9]{32})/(.+)", path)):
            if not lan or not _operator(handler):
                raise WorkbenchError("独立登录窗口仅经授权 SSH 转发可用", 403)
            browser = workbench.libtv_browser
            scope = user["context"]
            key, resource = window[1], window[2]
            origin = handler.headers.get("Origin")
            if method == "POST" or handler.headers.get("Upgrade", "").lower() == "websocket":
                if origin != libtv_browser.ORIGIN:
                    raise WorkbenchError("登录窗口来源无效", 403)
            if method == "GET" and resource == "status":
                respond(handler, 200, {"state":browser.status(scope, key)})
                return True
            record = browser.authorized(scope, key)
            if not record:
                raise WorkbenchError("该登录窗口已结束或不属于当前会话", 404)
            if method == "POST" and resource == "cancel":
                browser.cancel(scope, key)
                respond(handler, 200, {"ok":True})
                return True
            if method == "GET" and resource == "view":
                respond(handler, 200, libtv_browser.viewer(record), html=True)
                return True
            if method != "GET":
                raise WorkbenchError("无法打开登录窗口", 405)
            return observation_proxy.forward(handler, libtv_browser.VIEW_PORT, resource, parsed.query,
                                             active=lambda: browser.authorized(scope, key) is not None)
        if method == "POST":
            auth.ensure_origin(handler, config.get("oauth"), lan=not user["verified"])
            if not user["verified"] and handler.headers.get("X-Workbench-Context") != user["context"]:
                raise WorkbenchError("工作区已切换，请重新载入页面", 409)
        asset = re.fullmatch(r"/assets/([a-f0-9]{32})(?:/(thumbnail|preview|original|download|replace|visibility|product|delete))?", path)
        project = re.fullmatch(r"/projects/([a-f0-9]{32})(?:/(save|rewrite|restore|jobs|assets|source|source-preview|source-apply|happywan|happywan-edit|happywan-failures|vidu-studio|edit|delete|production|original))?", path)
        collection = re.fullmatch(r"/collections/([a-f0-9]{32})", path)
        job = re.fullmatch(r"/jobs/([a-f0-9]{32})(?:/(advance|media|thumbnail|subtitles|subtitle-output|subtitle-layout|retry)(?:/([a-f0-9]{32}))?)?", path)
        observation = re.fullmatch(r"/platform-status/((?:libtv-cli|jimeng|vidu)-[0-9]+)/refresh", path)
        if method in {"GET", "HEAD"}:
            if asset and asset[2] in {"thumbnail", "preview", "original", "download"}:
                if asset[2] == "thumbnail":
                    workbench.prepare_poster(user, asset[1])
                with workbench.asset_lock:
                    file, mime, name = workbench.asset_media(user, asset[1], asset[2])
                    serve_file(handler, file, mime, name, file.stat().st_size, download=asset[2] == "download",
                               cache_control="private, no-store")
                return True
            if job and job[3] and job[2] in {"media", "thumbnail"}:
                if job[2] == "thumbnail":
                    file, mime, name = workbench.job_poster(user, job[1], job[3])
                elif params.get("download") == "1" or "subtitled" in params:
                    file, mime, name = workbench.job_output_media(user, job[1], job[3], params.get("subtitled"))
                else:
                    file, mime, name = workbench.job_media(user, job[1], job[3])
                serve_file(handler, file, mime, name, file.stat().st_size,
                           download=job[2] == "media" and params.get("download") == "1",
                           cache_control="private, no-store")
                return True
            if method == "HEAD":
                raise WorkbenchError("找不到该内容", 404)
            if path == "/bootstrap":
                result = workbench.bootstrap(user, config)
            elif path == "/projects":
                if "deleted" in params:
                    raise WorkbenchError("找不到该内容", 404)
                result = workbench.projects(user)
            elif collection:
                with workbench.db() as conn:
                    result = workbench.collection(conn, user, collection[1])
            elif path == "/originals":
                result = workbench.originals(user)
            elif project and project[2] == "original":
                result = workbench.original(user, project[1])
            elif project and project[2] == "production":
                with workbench.db() as conn:
                    result = workbench.production_draft(conn, user, project[1])
            elif path == "/platform-status":
                if lan:
                    workbench.platform_status.refresh_libtv(config)
                result = workbench.platform_status.snapshot(config)
            elif (directory := re.fullmatch(r"/account-authorization/(libtv|jimeng|vidu)", path)):
                result = ({"slots":workbench.account_authorizations(directory[1], config)}
                          if lan and _operator(handler) else
                          {"secure_entry":libtv_browser.ORIGIN + PAGE + "#" + directory[1] + "-accounts"})
            elif path == "/assets":
                result = workbench.assets(user)
            elif asset and asset[2] is None:
                with workbench.db() as conn:
                    result = workbench.asset_view(workbench.asset(conn, user, asset[1], "view", config), user, config)
            elif project and project[2] == "jobs":
                result = workbench.jobs(user, project[1])
            elif project and project[2] == "happywan-failures":
                result = workbench.happywan_failures(user, project[1])
            elif project and project[2] is None:
                result = workbench.project_details(user, project[1])
            elif job and job[2] == "subtitles" and job[3]:
                result = workbench.job_subtitles(user, job[1], job[3])
            elif job and job[2] == "subtitle-output" and job[3]:
                result, _ = workbench.subtitle_output(user, job[1], job[3])
            elif job and job[2] == "subtitle-layout" and job[3]:
                result = workbench.subtitle_layout(user, job[1], job[3])
            elif job and job[2] is None:
                with workbench.db() as conn:
                    result = workbench.job_view(workbench.job(conn, user, job[1]))
            else:
                raise WorkbenchError("找不到该内容", 404)
        elif method == "POST":
            length = request_length(handler)
            if path == "/source-file":
                if handler.headers.get_content_type() != "application/octet-stream":
                    raise WorkbenchError("原稿上传类型无效", 415)
                if not 1 <= length <= source_file.MAX_FILE:
                    raise WorkbenchError("原稿文件不能为空，单个文件最大 8 MB", 413)
                if not workbench.source_import_slots.acquire(blocking=False):
                    raise WorkbenchError("正在读取其他原稿文件，请稍后重试", 429)
                try:
                    result = source_file.parse_upload(params.get("name"), handler.rfile.read(length))
                finally:
                    workbench.source_import_slots.release()
            elif path == "/assets" or asset and asset[2] == "replace":
                if handler.headers.get_content_type() != "application/octet-stream":
                    raise WorkbenchError("上传类型无效", 415)
                result = workbench.upload(user, handler, params, length, asset[1] if asset else None)
            else:
                extended = path in {"/plans", "/duration-preview", "/collections"} or project and project[2] == "production"
                limit = 8 * 1024 * 1024 if extended else 384 * 1024
                body = request_json(handler, length, limit)
                if path == "/logout":
                    auth.clear_session(workbench.db, handler)
                    respond(handler, 200, {"ok": True}, cookies=(auth.cookie(SESSION, "", 0), auth.lan_cookie("", 0)))
                    return True
                if path == "/projects":
                    result = workbench.create(user, body)
                elif path == "/collections":
                    result = workbench.save_collection(user, body)
                elif project and project[2] == "production":
                    result = workbench.save_production(user, project[1], body)
                elif (authorization := re.fullmatch(r"/account-authorization/((?:jimeng|vidu)-[0-9]+)/(begin|status|cancel)", path)):
                    if not lan or not _operator(handler) or handler.headers.get("Origin") != libtv_browser.ORIGIN:
                        raise WorkbenchError("请通过本人 SSH 安全入口授权", 403)
                    result = workbench.authorize_account(user, authorization[1], authorization[2], body, config)
                elif (route := re.fullmatch(r"/libtv-production/([123])/(authorize|bind-team)", path)):
                    if not lan:
                        raise WorkbenchError("请从开发版内网工作台进入", 403)
                    if route[2] == "bind-team":
                        if not _operator(handler):
                            raise WorkbenchError("团队绑定仅能从安全入口完成", 403)
                        result = workbench.libtv_teams(user, route[1], config, check_id(body.get("team")))
                    elif _operator(handler):
                        result = workbench.libtv_login(user, route[1], config, body.get("renew") is True)
                    else:
                        result = {"secure_entry":libtv_browser.ORIGIN + PAGE + "#libtv-accounts",
                                  "detail":"首次本人登录请从自己电脑的已授权 SSH 转发入口打开隔离浏览器。请在 LibTV 官网填写手机号或团队邮箱。另一台电脑需要在那台电脑建立转发，团队使用平时仍在当前内网入口。"}
                elif project and project[2] in {"save", "rewrite", "restore"}:
                    result = workbench.revise(user, project[1], body, project[2])
                elif project and project[2] in {"edit", "delete"}:
                    result = workbench.manage_project(user, project[1], project[2], body)
                elif project and project[2] in {"source", "source-preview", "source-apply"}:
                    result = workbench.source(user, project[1], body, project[2])
                elif project and project[2] == "happywan":
                    result = workbench.draft_happywan(user, project[1], body)
                elif project and project[2] == "happywan-edit":
                    result = workbench.edit_happywan(user, project[1], body)
                elif project and project[2] == "vidu-studio":
                    result = workbench.studio_preview(user, project[1], body)
                elif project and project[2] == "assets":
                    result = workbench.project_asset(user, project[1], body)
                elif asset and asset[2] in {"visibility", "product", "delete"}:
                    result = workbench.manage_asset(user, asset[1], body, asset[2])
                elif path == "/account-status":
                    result = workbench.account_status(user, body.get("account"))
                elif (refresh := re.fullmatch(r"/platform-status/(libtv|jimeng|vidu)/refresh-all", path)):
                    for slot in workbench.account_authorizations(refresh[1], config):
                        workbench.platform_status.refresh(slot["id"], config)
                    result = workbench.platform_status.snapshot(config)
                elif observation:
                    result = workbench.platform_status.refresh(observation[1], config)
                elif path == "/plans":
                    result = workbench.plan(user, body)
                elif path == "/duration-preview":
                    result = workbench.preview_durations(user, body)
                elif path == "/jobs":
                    result = workbench.confirm(user, body)
                elif job and job[2] == "subtitles" and job[3]:
                    result = workbench.job_subtitles(user, job[1], job[3], body)
                elif job and job[2] == "subtitle-output" and job[3]:
                    if body.get("retry") is not True:
                        raise WorkbenchError("请明确重试字幕压制", 422)
                    result, _ = workbench.subtitle_output(user, job[1], job[3], retry=True)
                elif job and job[2] == "advance" and not job[3]:
                    result = workbench.advance(user, job[1])
                elif job and job[2] == "retry" and job[3]:
                    result = workbench.retry_batch_item(user, job[1], job[3], body)
                else:
                    raise WorkbenchError("找不到该内容", 404)
        else:
            raise WorkbenchError("请求方法无效", 405)
        respond(handler, 200, result)
    except WorkbenchError as exc:
        payload = {"error":str(exc)}
        if isinstance(exc, happywan.DraftError):
            payload["happywan_review"] = exc.review
        respond(handler, exc.status, payload)
    except platforms.PlatformError as exc:
        respond(handler, 400, {"error": str(exc)})
    except (FileNotFoundError, IsADirectoryError):
        respond(handler, 404, {"error": "文件暂不可用"})
    except (ValueError, TypeError, KeyError, AttributeError):
        respond(handler, 400, {"error": "请求内容无效"})
    return True
