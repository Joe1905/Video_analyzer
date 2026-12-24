"""NeuroBuddie N1 projects, revisions, shared assets and budgeted platform jobs."""

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs

from production_auth import API, PAGE, SESSION, STATE, WorkbenchError
import production_auth as auth
import production_platforms as platforms
from production_account_status import PlatformStatus


TEMPLATE_VERSION = "N1-v1.0-20261224"
SOURCE_FILE = Path(__file__).parent / "production_n1.md"
RULES = (
    "固定产品 NeuroBuddie N1。美国取餐柜台，面向美国西语用户，9:16，约 25–30 秒。",
    "只演示已验证的英西双向翻译。初次通过 App 配对、配置联网 Wi-Fi。",
    "双人主镜头保留两句人声、两次 N1 实机播报及实际等待。字幕按实录核对。",
    "机身与灯态对照实机。片尾使用已核实商品页。删去离线、免手机、零延迟和未核实宣传。",
)
FIELDS = ("timing", "visual", "dialogue", "prompt")
DEFAULT_SHOTS = [
    ("0–3 秒", "美国餐厅取餐柜台。收据、两个取餐窗口和顾客的视线。",
     "字幕：¿Dónde recojo mi pedido?", "9:16 手持实拍，特写取餐收据和两个窗口，切到顾客的视线。"),
    ("3–6 秒", "顾客把拍前已配对并联网的 NeuroBuddie N1 放在收据旁。给实机近景。",
     "字幕：Tras configurarlo en la app, traduce con Wi-Fi e internet.",
     "近景跟拍手把 N1 放在柜台上。按真实参考保持机身、Logo、按键、灯态。"),
    ("6–20 秒", "同一个双人镜头录完两次提问与回答及设备播报，保留现场等待。",
     "顾客：¿En qué ventanilla recojo mi pedido?\nN1：英语播报，留实录\n店员：At window two, please.\nN1：西语播报，留实录",
     "固定双人中景，保留柜台环境声以及实际播报间隔。字幕按现场回放校对。"),
    ("20–25 秒", "顾客走向二号窗口取餐，镜头切回 N1 实机。片尾挂已核实商品页。",
     "字幕：Conoce NeuroBuddie N1", "跟拍取餐与自然反应，收尾拍真实 N1 和片尾文字。"),
]
VISIBILITY = {"private": "仅自己可见", "preview": "可查阅共享", "shared": "完全共享"}
N1_PRODUCT = "neurobuddie-n1"
ASSET_PRODUCTS = {N1_PRODUCT: "NeuroBuddie N1"}
ASSET_TYPES = {"jpg": "image", "jpeg": "image", "png": "image", "mp4": "video"}
MAX_UPLOAD = 50 * 1024 * 1024
TABLES = """
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, tenant TEXT, subject TEXT, name TEXT, expires REAL,
                                    verified INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS oauth_states(token TEXT PRIMARY KEY, verifier TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, title TEXT, brief TEXT,
                                    source TEXT, head INTEGER, updated REAL);
CREATE INDEX IF NOT EXISTS project_owner ON projects(tenant, owner, updated);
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
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, project TEXT, spec TEXT,
                                fingerprint TEXT, items TEXT, created REAL);
CREATE UNIQUE INDEX IF NOT EXISTS job_dedup ON jobs(tenant, owner, fingerprint);
CREATE INDEX IF NOT EXISTS job_project ON jobs(tenant, owner, project, created);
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
        self.worker_slots = threading.BoundedSemaphore(2)
        self.initialized = False
        self.platform_status = PlatformStatus(self.root, self.db, pool)

    @contextmanager
    def db(self):
        with self.initialize_lock:
            if not self.initialized:
                self.root.mkdir(mode=0o755, parents=True, exist_ok=True)
                (self.root / "blobs").mkdir(mode=0o755, exist_ok=True)
                (self.root / "results").mkdir(mode=0o700, exist_ok=True)
                with sqlite3.connect(self.root / "workbench.sqlite") as init:
                    init.execute("PRAGMA journal_mode=WAL")
                    init.executescript(TABLES)
                    if "verified" not in {row[1] for row in init.execute("PRAGMA table_info(sessions)")}:
                        init.execute("ALTER TABLE sessions ADD COLUMN verified INTEGER DEFAULT 0")
                    init.execute("BEGIN IMMEDIATE")
                    if "product_id" not in {row[1] for row in init.execute("PRAGMA table_info(assets)")}:
                        init.execute("ALTER TABLE assets ADD COLUMN product_id TEXT")
                        init.execute("UPDATE assets SET product_id=? WHERE basic=1", (N1_PRODUCT,))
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

    def project(self, conn, user, key):
        row = conn.execute("SELECT * FROM projects WHERE id=? AND tenant=? AND owner=?",
                           (check_id(key), *self.principal(user))).fetchone()
        if not row:
            raise WorkbenchError("找不到该项目", 404)
        return row

    def projects(self, user):
        with self.db() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT id, title, head, updated FROM projects WHERE tenant=? AND owner=? ORDER BY updated DESC",
                self.principal(user))]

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
        for version in versions:
            version["shots"] = json.loads(version.pop("script"))
            version.pop("project")
        return {"id": key, "title": project["title"], "brief": project["brief"], "source": project["source"],
                "head": project["head"], "versions": versions, "rules": RULES, "assets": refs}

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
        title = clean(body.get("title"), 100, "项目名称")
        brief = clean(body.get("brief", ""), 2000, "简述", False)
        source = clean(body.get("source", ""), 16000, "原稿", False)
        source = source or SOURCE_FILE.read_text(encoding="utf-8")
        shots = [{"id": uid(), **dict(zip(FIELDS, shot))} for shot in DEFAULT_SHOTS]
        if brief:
            shots[0]["prompt"] += "\n重制简述：" + brief
        key = uid()
        with self.db() as conn:
            conn.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                         (key, *self.principal(user), title, brief, source, time.time()))
            conn.execute("INSERT INTO revisions VALUES (?, 1, ?, ?, ?)",
                         (key, pack(shots), "由 N1 模板建立草稿", time.time()))
        return self.project_details(user, key)

    def revise(self, user, key, body, action):
        with self.db() as conn:
            project = self.project(conn, user, key)
            if type(body.get("base")) is not int or body["base"] != project["head"]:
                raise WorkbenchError("项目已有新版本，请先重新加载", 409)
            old = conn.execute("SELECT script FROM revisions WHERE project=? AND number=?",
                               (key, project["head"])).fetchone()
            shots = json.loads(old["script"])
            if action == "restore":
                if type(body.get("number")) is not int:
                    raise WorkbenchError("版本编号无效")
                selected = conn.execute("SELECT * FROM revisions WHERE project=? AND number=?",
                                        (key, body.get("number"))).fetchone()
                if not selected:
                    raise WorkbenchError("找不到该版本", 404)
                shots = json.loads(selected["script"])
                reason = f"恢复版本 {selected['number']}"
            elif action == "save":
                shots = script_value(body.get("shots"))
                reason = "手动编辑"
            else:
                note = clean(body.get("instruction"), 2000, "重制要求")
                target = next((shot for shot in shots if shot["id"] == body.get("shot")), None)
                if target is None:
                    raise WorkbenchError("找不到该镜头", 404)
                shots[shots.index(target)] = self.rewrite(project, shots, target, note, verified=user["verified"])
                reason = "重制镜头：" + note
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            live = self.project(conn, user, key)
            if live["head"] != body["base"]:
                raise WorkbenchError("项目已有新版本，请先重新加载", 409)
            number = live["head"] + 1
            conn.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?)", (key, number, pack(shots), reason, time.time()))
            conn.execute("UPDATE projects SET head=?, updated=? WHERE id=?", (number, time.time(), key))
        return self.project_details(user, key)

    def rewrite(self, project, shots, target, note, *, verified):
        config = self.config()
        if config.get("text_live") is not True or not verified:
            return {**target, "prompt": clean(target["prompt"] + "\n重制要求：" + note, 3000, "提示词")}
        api_key = os.getenv("DEEPSEEK_API_KEY")
        if not api_key:
            raise WorkbenchError("文本服务尚未配置", 503)
        from deepseek_postprocess import call_deepseek, extract_content, parse_json_content

        prompt = pack({"instruction": "只重写指定镜头，返回 timing、visual、dialogue、prompt 四个字符串字段。",
                       "rules": RULES, "source": project["source"], "brief": project["brief"], "shots": shots,
                       "target": target, "revision_request": note})
        try:
            result = call_deepseek(api_key=api_key, prompt=prompt, api_url=os.getenv("DEEPSEEK_API_URL") or
                                   "https://api.deepseek.com/v1", model=os.getenv("DEEPSEEK_MODEL") or
                                   "deepseek-v4-flash", max_tokens=1600, reasoning_effort="disabled")
            candidate = parse_json_content(extract_content(result))
            return script_value([{**candidate, "id": target["id"]}])[0]
        except Exception as exc:
            raise WorkbenchError("文本重制失败。可重试当前镜头或手动编辑", 502) from exc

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
            return [self.asset_view(row, user, config) for row in conn.execute(
                """SELECT * FROM assets WHERE tenant=? AND (owner=? OR visibility IN ('preview','shared'))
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
            raise WorkbenchError("仅素材管理员可以标记 N1 基础素材", 403)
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
            try:
                with tempfile.TemporaryDirectory(dir=target.parent) as folder:
                    frame = Path(folder) / "frame.jpg"
                    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                                    "-i", str(preview), "-vf", "thumbnail=12,scale=480:480:force_original_aspect_ratio=decrease",
                                    "-frames:v", "1", "-q:v", "4", "-threads", "1", str(frame)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=12, check=True)
                    with self.asset_lock, self.db() as live:
                        latest = self.asset(live, user, key, "view", self.config())
                        if latest["blob"] != row["blob"]:
                            raise WorkbenchError("素材已更新，请刷新", 404)
                        frame.replace(target)
            except (OSError, subprocess.SubprocessError) as exc:
                raise WorkbenchError("视频封面暂不可用", 404) from exc

    def manage_asset(self, user, key, body, action):
        config = self.config()
        with self.asset_lock, self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.asset(conn, user, key, "manage", config)
            if action == "delete":
                conn.execute("DELETE FROM assets WHERE id=?", (key,))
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
        accounts = {}
        for platform in platforms.CONTRACTS:
            key = "mock-" + platform
            accounts[key] = {"id": key, "binding": key, "platform": platform, "mode": "mock", "label": "模拟账号"}
        if not user.get("verified"):
            return accounts
        for record in config.get("accounts", []):
            if (not isinstance(record, dict) or record.get("tenant") != user["tenant"]
                    or user["subject"] not in record.get("owners", [])):
                continue
            platform, key, profile, binding = (record.get(name) for name in ("platform", "id", "profile", "binding"))
            profiles = {"libtv": {"1", "2", "generation"}, "jimeng": platforms.PROFILE_HOMES,
                        "vidu": platforms.VIDU_PROFILE_HOMES}
            if (not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", key)
                    or key.startswith("mock-") or not isinstance(binding, str) or not platforms.valid_id(binding)
                    or platform not in profiles or profile not in profiles[platform]):
                continue
            accounts[key] = {**record, "mode": "live"}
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
        return platforms.call(self.root, self.pool, account, "status", refresh=True)

    def bootstrap(self, user, config):
        accounts = self.accounts(user, config)
        return {"name": user["name"], "projects": self.projects(user), "platforms": platforms.CONTRACTS,
                "ratios": platforms.RATIOS, "visibility": VISIBILITY, "manage": self.can_manage(user, config),
                "asset_products": ASSET_PRODUCTS, "default_asset_product": N1_PRODUCT,
                "live": bool(user["verified"]) and config.get("live") is True,
                "text_live": bool(user["verified"]) and config.get("text_live") is True,
                "context": user["context"], "selection": not user["verified"],
                "fixture": self.fixture(config) is not None,
                "accounts": [{key: item.get(key) for key in ("id", "label", "mode", "platform")}
                             for item in accounts.values()],
                "template": TEMPLATE_VERSION}

    @staticmethod
    def fixture(config):
        path = config.get("mock_fixture")
        if not isinstance(path, str):
            return None
        file = Path(path)
        return file if file.is_absolute() and platforms.result_file(file) else None

    def refs(self, conn, user, ids, platform, config):
        contract = platforms.CONTRACTS[platform]
        if not isinstance(ids, list) or len(ids) > contract["limit"] or any(not platforms.valid_id(key) for key in ids):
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

    def plan(self, user, body):
        config = self.config()
        account = self.account(user, body.get("account"), config)
        platform = account["platform"]
        spec = platforms.parameters(platform, body)
        with self.db() as conn:
            project = self.project(conn, user, body.get("project"))
            if body.get("revision") != project["head"]:
                raise WorkbenchError("请先加载并保存最新脚本", 409)
            row = conn.execute("SELECT script FROM revisions WHERE project=? AND number=?",
                               (project["id"], project["head"])).fetchone()
            shots = json.loads(row["script"])
            selected = body.get("shots")
            if (not isinstance(selected, list) or not selected or not all(platforms.valid_id(key) for key in selected)
                    or len(set(selected)) != len(selected) or set(selected) - {shot["id"] for shot in shots}):
                raise WorkbenchError("请选择至少一个有效镜头")
            shots = [shot for shot in shots if shot["id"] in selected]
            refs = self.refs(conn, user, body.get("refs", []), platform, config)
        if len(shots) * spec["count"] > 6:
            raise WorkbenchError("每次最多提交 6 个独立片段")
        if any(len(self.prompt(shot)) > 10000 for shot in shots):
            raise WorkbenchError("单镜头生成提示超长")
        mode = account["mode"]
        quote = None
        if mode == "live" and not (platform == "libtv" and account["profile"] != "generation"):
            value = platforms.call(self.root, self.pool, account, "quote", spec, refs)
            quote = platforms.quote_value(value.get("credits"))
        spec.update(project=project["id"], revision=project["head"], title=project["title"], shots=shots,
                    refs=refs, platform=platform, account=account["id"], account_label=account.get("label"),
                    binding=account["binding"], mode=mode, unit_price=quote,
                    transient=mode == "mock" and body.get("transient") is True)
        key = uid()
        with self.db() as conn:
            conn.execute("DELETE FROM plans WHERE expires<=?", (time.time(),))
            conn.execute("INSERT INTO plans VALUES (?, ?, ?, ?, ?)",
                         (key, *self.principal(user), pack(spec), time.time() + 600))
        return {"id": key, "spec": self.public_spec(spec), "quantity": len(shots) * spec["count"],
                "price": 0 if mode == "mock" else None if quote is None else quote * len(shots) * spec["count"],
                "can_submit": mode == "mock" or config.get("live") is True and quote is not None}

    @staticmethod
    def public_spec(spec):
        return {key: value for key, value in spec.items() if key not in {"binding", "refs"}} | {
            "refs": [{key: value for key, value in ref.items() if key != "blob"} for ref in spec["refs"]]
        }

    @staticmethod
    def prompt(shot):
        return "\n".join((shot["prompt"], shot["visual"], shot["dialogue"]))

    def confirm(self, user, body):
        config = self.config()
        key = check_id(body.get("plan"))
        budget = platforms.quote_value(body.get("budget"))
        if budget is None or body.get("confirm") is not True or budget > 1_000_000:
            raise WorkbenchError("请确认账号、范围、数量和积分预算")
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = conn.execute("SELECT * FROM plans WHERE id=? AND tenant=? AND owner=? AND expires>?",
                                (key, *self.principal(user), time.time())).fetchone()
            existing = conn.execute("SELECT * FROM jobs WHERE id=? AND tenant=? AND owner=?",
                                    (key, *self.principal(user))).fetchone()
            if existing:
                return self.job_view(existing)
            if not plan:
                raise WorkbenchError("确认单已过期或不存在，请重新报价", 404)
            spec = json.loads(plan["spec"])
            account = self.account(user, spec["account"], config, spec["binding"])
            project = self.project(conn, user, spec["project"])
            if project["head"] != spec["revision"]:
                raise WorkbenchError("脚本版本已更改，请重新报价", 409)
            if spec["refs"] != self.refs(conn, user, [ref["id"] for ref in spec["refs"]], spec["platform"], config):
                raise WorkbenchError("参考素材已变更，请重新报价", 409)
            quantity = len(spec["shots"]) * spec["count"]
            if spec["mode"] == "live" and (config.get("live") is not True or account["mode"] != "live"
                    or spec["unit_price"] is None or spec["unit_price"] * quantity > budget):
                raise WorkbenchError("当前未启用真实生成，或没有可核对且在预算内的平台报价", 409)
            fingerprint = auth.digest(pack({field: spec[field] for field in (
                "project", "revision", "shots", "refs", "platform", "binding", "mode",
                "model", "ratio", "size", "duration", "count", "transient")}))
            existing = conn.execute("SELECT * FROM jobs WHERE tenant=? AND owner=? AND fingerprint=?",
                                    (*self.principal(user), fingerprint)).fetchone()
            if existing:
                return self.job_view(existing)
            spec["budget"] = budget
            items = [{"id": uid(), "shot": shot["id"], "sample": index + 1, "state": "queued", "message": "",
                      "remote": []} for shot in spec["shots"] for index in range(spec["count"])]
            conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (key, *self.principal(user), spec["project"], pack(spec), fingerprint, pack(items), time.time()))
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
        if spec["mode"] == "live":
            self.advance(user, key)
        return self.job_view(row)

    def job(self, conn, user, key):
        row = conn.execute("SELECT * FROM jobs WHERE id=? AND tenant=? AND owner=?",
                           (check_id(key), *self.principal(user))).fetchone()
        if not row:
            raise WorkbenchError("找不到该任务", 404)
        return row

    def job_view(self, row):
        spec = json.loads(row["spec"])
        items = json.loads(row["items"])
        return {"id": row["id"], "spec": self.public_spec(spec), "created": row["created"],
                "items": [{key: value for key, value in item.items() if key not in {"remote", "claim"}} for item in items]}

    def jobs(self, user, project):
        with self.db() as conn:
            self.project(conn, user, project)
            return [self.job_view(row) for row in conn.execute(
                "SELECT * FROM jobs WHERE project=? AND tenant=? AND owner=? ORDER BY created DESC LIMIT 40",
                (project, *self.principal(user)))]

    def advance(self, user, key):
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.job(conn, user, key)
            spec, items = json.loads(row["spec"]), json.loads(row["items"])
            config = self.config()
            if spec["mode"] == "mock":
                for item in items:
                    state = item["state"]
                    if state == "queued":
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
                for item in items:
                    if item["state"] in {"submitting", "checking"} and now - item.get("started", now) > 100:
                        item.update(state="query_error" if item["remote"] else "unknown",
                                    message="上次请求中断，原任务不会自动重提")
                        item.pop("claim", None)
                if any(item["state"] in {"submitting", "checking"} for item in items):
                    return self.job_view(row)
                candidates = [item for item in items if item["state"] == "queued"] or [
                    item for item in items if item["state"] in {"running", "query_error", "unknown"}
                    and (item["remote"] or spec["platform"] == "libtv")]
                if candidates and self.worker_slots.acquire(blocking=False):
                    item = candidates[0]
                    action = "submit" if item["state"] == "queued" else "poll"
                    claim = uid()
                    item.update(state="submitting" if action == "submit" else "checking", started=now, claim=claim)
                    conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), key))
                    conn.commit()
                    worker = threading.Thread(target=self.run_item, args=(user, key, spec, account, item, action),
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
                self.worker_slots.release()

    def execute_item(self, user, spec, account, item, action, result):
        config = self.config()
        self.account(user, account["id"], config, spec["binding"])
        payload = {**spec, "count": 1}
        if action == "submit":
            shot = next(shot for shot in spec["shots"] if shot["id"] == item["shot"])
            payload["prompt"] = self.prompt(shot)
            with self.asset_lock:
                try:
                    with self.db() as conn:
                        refs = self.refs(conn, user, [ref["id"] for ref in spec["refs"]], spec["platform"], config)
                except WorkbenchError:
                    result.update(state="failed", message="参考素材权限已变更，请重新选择")
                    return
                if spec["refs"] != refs or config.get("live") is not True:
                    result.update(state="failed", message="参考素材或真实生成开关已变更")
                    return
                quote = platforms.call(self.root, self.pool, account, "quote", payload, refs)
                current = platforms.quote_value(quote.get("credits"))
                if current is None or current > spec["unit_price"]:
                    result.update(state="failed", message="实时价格超出确认范围或无法核对")
                    return
                response = platforms.call(self.root, self.pool, account, action, payload, refs, job=item["id"])
        else:
            response = platforms.call(self.root, self.pool, account, action, remote=item["remote"], job=item["id"])
        if response.get("remote"):
            result["remote"] = response["remote"]
        if action == "submit":
            if response.get("error") == "host_live_disabled":
                result.update(state="failed", message="宿主机未开启真实生成")
                return
            result.update(state="running" if result.get("remote") else "unknown", message=
                          "已接单，可续查原任务" if result.get("remote") else "提交状态未知，保留原任务编号供核对")
        elif response.get("state") == "succeeded":
            if spec["platform"] == "libtv":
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

    def job_media(self, user, key, item_id):
        with self.db() as conn:
            row = self.job(conn, user, key)
            spec = json.loads(row["spec"])
            item = next((item for item in json.loads(row["items"]) if item["id"] == item_id), None)
        if not item or item["state"] != "succeeded":
            raise WorkbenchError("成片尚不可用", 404)
        if spec["mode"] == "mock":
            path = self.fixture(self.config())
        elif spec["platform"] == "libtv":
            path = self.root / "results" / f"{item_id}.mp4"
        else:
            path = self.root.parent / platforms.SOCKET_FILE.parent / "workbench-results" / item_id / "result.mp4"
        if not path or not platforms.result_file(path):
            raise WorkbenchError("成片文件暂不可用", 404)
        return path, "video/mp4", ("模拟片段" if spec["mode"] == "mock" else "N1片段") + "-" + item_id[:8] + ".mp4"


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


def request_json(handler, length):
    if not 1 <= length <= 384 * 1024 or handler.headers.get_content_type() != "application/json":
        raise WorkbenchError("请求内容过大或格式无效", 415)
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
        if method == "POST":
            auth.ensure_origin(handler, config.get("oauth"), lan=not user["verified"])
            if not user["verified"] and handler.headers.get("X-Workbench-Context") != user["context"]:
                raise WorkbenchError("工作区已切换，请重新载入页面", 409)
        asset = re.fullmatch(r"/assets/([a-f0-9]{32})(?:/(thumbnail|preview|original|download|replace|visibility|product|delete))?", path)
        project = re.fullmatch(r"/projects/([a-f0-9]{32})(?:/(save|rewrite|restore|jobs|assets))?", path)
        job = re.fullmatch(r"/jobs/([a-f0-9]{32})(?:/(advance|media/([a-f0-9]{32})))?", path)
        observation = re.fullmatch(r"/platform-status/([a-z]+-[0-9]+)/refresh", path)
        if method in {"GET", "HEAD"}:
            if asset and asset[2] in {"thumbnail", "preview", "original", "download"}:
                if asset[2] == "thumbnail":
                    workbench.prepare_poster(user, asset[1])
                with workbench.asset_lock:
                    file, mime, name = workbench.asset_media(user, asset[1], asset[2])
                    serve_file(handler, file, mime, name, file.stat().st_size, download=asset[2] == "download",
                               cache_control="private, no-store")
                return True
            if job and job[3]:
                file, mime, name = workbench.job_media(user, job[1], job[3])
                serve_file(handler, file, mime, name, file.stat().st_size, download=params.get("download") == "1",
                           cache_control="private, no-store")
                return True
            if method == "HEAD":
                raise WorkbenchError("找不到该内容", 404)
            if path == "/bootstrap":
                result = workbench.bootstrap(user, config)
            elif path == "/platform-status":
                result = workbench.platform_status.snapshot(config)
            elif path == "/assets":
                result = workbench.assets(user)
            elif asset and asset[2] is None:
                with workbench.db() as conn:
                    result = workbench.asset_view(workbench.asset(conn, user, asset[1], "view", config), user, config)
            elif project and project[2] == "jobs":
                result = workbench.jobs(user, project[1])
            elif project and project[2] is None:
                result = workbench.project_details(user, project[1])
            elif job and job[2] is None:
                with workbench.db() as conn:
                    result = workbench.job_view(workbench.job(conn, user, job[1]))
            else:
                raise WorkbenchError("找不到该内容", 404)
        elif method == "POST":
            length = request_length(handler)
            if path == "/assets" or asset and asset[2] == "replace":
                if handler.headers.get_content_type() != "application/octet-stream":
                    raise WorkbenchError("上传类型无效", 415)
                result = workbench.upload(user, handler, params, length, asset[1] if asset else None)
            else:
                body = request_json(handler, length)
                if path == "/logout":
                    auth.clear_session(workbench.db, handler)
                    respond(handler, 200, {"ok": True}, cookies=(auth.cookie(SESSION, "", 0), auth.lan_cookie("", 0)))
                    return True
                if path == "/projects":
                    result = workbench.create(user, body)
                elif project and project[2] in {"save", "rewrite", "restore"}:
                    result = workbench.revise(user, project[1], body, project[2])
                elif project and project[2] == "assets":
                    result = workbench.project_asset(user, project[1], body)
                elif asset and asset[2] in {"visibility", "product", "delete"}:
                    result = workbench.manage_asset(user, asset[1], body, asset[2])
                elif path == "/account-status":
                    result = workbench.account_status(user, body.get("account"))
                elif observation:
                    result = workbench.platform_status.refresh(observation[1], config)
                elif path == "/plans":
                    result = workbench.plan(user, body)
                elif path == "/jobs":
                    result = workbench.confirm(user, body)
                elif job and job[2] == "advance":
                    result = workbench.advance(user, job[1])
                else:
                    raise WorkbenchError("找不到该内容", 404)
        else:
            raise WorkbenchError("请求方法无效", 405)
        respond(handler, 200, result)
    except WorkbenchError as exc:
        respond(handler, exc.status, {"error": str(exc)})
    except platforms.PlatformError as exc:
        respond(handler, 400, {"error": str(exc)})
    except (FileNotFoundError, IsADirectoryError):
        respond(handler, 404, {"error": "文件暂不可用"})
    except (ValueError, TypeError, KeyError, AttributeError):
        respond(handler, 400, {"error": "请求内容无效"})
    return True
