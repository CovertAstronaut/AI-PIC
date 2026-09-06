#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生图工具 - 本地服务"""
import http.server
import socketserver
import json
import os
import sys
import base64
import time
import threading
import webbrowser
import socket
import queue
import hashlib
import io
import mimetypes
import shutil
import sqlite3
import uuid
import ctypes
import subprocess
import tempfile
from ctypes import wintypes
from collections import defaultdict
from urllib.parse import parse_qs, urlparse
from datetime import datetime, timedelta

import requests

try:
    from PIL import Image
    HAS_PIL = True
except Exception:
    HAS_PIL = False

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))


def resource_path(name):
    base = getattr(sys, "_MEIPASS", APP_DIR)
    return os.path.join(base, name)


CONFIG_PATH = os.path.join(APP_DIR, "config.json")
HISTORY_DIR_DEFAULT = os.path.join(APP_DIR, "history")
HISTORY_DATA_DIR = os.path.join(APP_DIR, "history_data")
HISTORY_ASSET_DIR = os.path.join(HISTORY_DATA_DIR, "assets")
HISTORY_THUMB_DIR = os.path.join(HISTORY_DATA_DIR, "thumbs")
HISTORY_DB_PATH = os.path.join(HISTORY_DATA_DIR, "history.sqlite3")

DEFAULT_CONFIG = {
    "api_url": "https://www.dmxapi.cn/v1/images/generations",
    "api_key": "",
    "edits_api_url": "",
    "edits_api_key": "",
    "model": "",
    "api_profiles": [],
    "generations_profile": 0,
    "edits_profile": 0,
    "output_dir": "",
    "theme": "system",
    "current_project_id": "uncategorized",
    "storage_warning_enabled": False,
    "storage_warning_bytes": 10737418240,
}

SIZES = [
    ("1280x720", "1K 16:9"),
    ("720x1280", "1K 9:16"),
    ("1024x1024", "1K 1:1"),
    ("1024x768", "1K 4:3"),
    ("768x1024", "1K 3:4"),
    ("2048x1152", "2K 16:9"),
    ("1152x2048", "2K 9:16"),
    ("2048x2048", "2K 1:1"),
    ("2048x1536", "2K 4:3"),
    ("1536x2048", "2K 3:4"),
    ("3840x2160", "4K 16:9"),
    ("2160x3840", "4K 9:16"),
    ("2880x2880", "4K 1:1"),
    ("3264x2448", "4K 4:3"),
    ("2448x3264", "4K 3:4"),
]

REQUEST_TIMEOUT = 310
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
DEFAULT_PROJECT_ID = "uncategorized"
MAX_ACTIVE_TASKS = 3
TASKS = {}
TASKS_LOCK = threading.RLock()
_last_heartbeat = None
HEARTBEAT_TIMEOUT = 30


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    if not cfg.get("api_profiles") and cfg.get("api_url"):
        generation_profile = {
            "name": "默认",
            "url": cfg.get("api_url", ""),
            "key": cfg.get("api_key", ""),
            "model": cfg.get("model", ""),
            "extra_params": {},
        }
        cfg["api_profiles"] = [generation_profile]
        edits_url = cfg.get("edits_api_url", "") or ""
        edits_key = cfg.get("edits_api_key", "") or ""
        if (edits_url and edits_url != generation_profile["url"]) or edits_key:
            cfg["api_profiles"].append({
                "name": "图生图",
                "url": edits_url or generation_profile["url"],
                "key": edits_key or generation_profile["key"],
                "model": generation_profile["model"],
                "extra_params": {},
            })
            cfg["edits_profile"] = 1
        else:
            cfg["edits_profile"] = 0
        cfg["generations_profile"] = 0
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def edits_url_from(generations_url):
    if "/generations" in generations_url:
        return generations_url.replace("/generations", "/edits", 1)
    return generations_url

def models_url_from(generations_url):
    idx = generations_url.find("/v1")
    if idx >= 0:
        return generations_url[:idx] + "/v1/models"
    if "/images/generations" in generations_url:
        return generations_url.replace("/images/generations", "/models", 1)
    return generations_url.rstrip("/") + "/models"


def normalize_api_url(value, label="API 地址", required=True):
    value = str(value or "").strip()
    if not value:
        if required:
            raise ValueError(label + "不能为空")
        return ""
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        value = parts[1].strip()
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(label + "必须是包含 http:// 或 https:// 及域名的完整 URL，不能填写 POST /v1/... 这样的请求行")
    return value


def resolve_endpoint(cfg, mode):
    """返回指定模式使用的 (url, key)；从 api_profiles 中按 mode 选择对应的 profile。"""
    profiles = cfg.get("api_profiles") or []
    if not profiles:
        if mode == "edits":
            url = cfg.get("edits_api_url") or cfg.get("api_url", "")
            key = cfg.get("edits_api_key") or cfg.get("api_key", "")
        else:
            url = cfg.get("api_url", "")
            key = cfg.get("api_key", "")
        return url, key
    idx_key = "edits_profile" if mode == "edits" else "generations_profile"
    idx = int(cfg.get(idx_key, 0))
    if idx >= len(profiles) or idx < 0:
        idx = 0
    profile = profiles[idx]
    url = profile.get("url", "")
    key = profile.get("key", "")
    if mode == "edits":
        url = edits_url_from(url)
    return url, key


def resolve_profile(cfg, mode):
    """返回指定模式的 profile dict；无 profiles 时返回 None。"""
    profiles = cfg.get("api_profiles") or []
    if not profiles:
        return None
    idx_key = "edits_profile" if mode == "edits" else "generations_profile"
    idx = int(cfg.get(idx_key, 0))
    if idx >= len(profiles) or idx < 0:
        idx = 0
    return profiles[idx]


def profile_extra_params(cfg, mode):
    profile = resolve_profile(cfg, mode)
    extras = profile.get("extra_params") if profile else None
    return dict(extras) if isinstance(extras, dict) else {}


def build_body_params(cfg, mode, params):
    body_params = profile_extra_params(cfg, mode)
    body_params["model"] = str(params.get("model") or "").strip()
    if params.get("prompt") is not None:
        body_params["prompt"] = params["prompt"]
    if params.get("n"):
        body_params["n"] = int(params["n"])
    if params.get("size"):
        body_params["size"] = params["size"]
    output_format = params.get("output_format")
    if output_format:
        body_params["output_format"] = output_format
        if output_format in ("jpeg", "webp") and params.get("output_compression") is not None:
            body_params["output_compression"] = int(params["output_compression"])
    if params.get("quality"):
        body_params["quality"] = params["quality"]
    if params.get("moderation"):
        body_params["moderation"] = params["moderation"]
    return body_params


def multipart_fields(values):
    fields = {}
    for key, value in values.items():
        if isinstance(value, bool):
            fields[key] = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            fields[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            fields[key] = str(value)
    return fields


def parse_generation_response(response):
    try:
        return response.json()
    except Exception:
        events = []
        for frame in response.text.replace("\r\n", "\n").split("\n\n"):
            payload = "\n".join(line[5:].strip() for line in frame.splitlines() if line.startswith("data:"))
            if not payload or payload == "[DONE]":
                continue
            try:
                events.append(json.loads(payload))
            except Exception:
                continue
        images = []
        seen = set()
        usage = None
        for event in events:
            if not isinstance(event, dict):
                continue
            usage = event.get("usage") or usage
            candidates = [event.get("b64_json"), (event.get("data") or [{}])[0].get("b64_json") if isinstance(event.get("data"), list) else None, (event.get("item") or {}).get("result") if isinstance(event.get("item"), dict) else None]
            for value in candidates:
                if value and value not in seen:
                    seen.add(value)
                    images.append({"b64_json": value})
        if images:
            return {"data": images, "usage": usage}
        raise ValueError("返回内容不是 JSON 或可识别的 SSE")


def heartbeat_watchdog(server):
    """Shut down the server if the browser has disconnected (no heartbeat)."""
    global _last_heartbeat
    import time as _time
    _last_heartbeat = _time.monotonic()
    while True:
        _time.sleep(3)
        if _last_heartbeat is not None:
            if _time.monotonic() - _last_heartbeat > HEARTBEAT_TIMEOUT and _active_task_count() == 0:
                server.shutdown()
                picker_queue.put(None)
                return


def find_edge_executable():
    candidates = [
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def centered_window_geometry():
    """Return a centered window geometry within the primary monitor work area."""
    rect = wintypes.RECT()
    try:
        ok = ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0)
    except Exception:
        ok = False
    if ok:
        left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
    else:
        left, top = 0, 0
        right = ctypes.windll.user32.GetSystemMetrics(0)
        bottom = ctypes.windll.user32.GetSystemMetrics(1)
    work_width = max(640, right - left)
    work_height = max(480, bottom - top)
    width = min(1440, max(640, int(work_width * 0.90)))
    height = min(900, max(480, int(work_height * 0.88)))
    width = min(width, work_width)
    height = min(height, work_height)
    x = left + max(0, (work_width - width) // 2)
    y = top + max(0, (work_height - height) // 2)
    return width, height, x, y


def launch_app_window(url):
    edge = find_edge_executable()
    if edge:
        profile_dir = tempfile.mkdtemp(prefix="shengtu_edge_")
        try:
            width, height, x, y = centered_window_geometry()
            process = subprocess.Popen(
                [edge, "--user-data-dir=" + profile_dir, "--app=" + url, "--inprivate",
                 "--window-size=%d,%d" % (width, height),
                 "--window-position=%d,%d" % (x, y),
                 "--disable-extensions", "--no-first-run", "--disk-cache-size=1"],
                close_fds=True,
            )
            def cleanup_profile():
                try:
                    process.wait()
                finally:
                    for _ in range(60):
                        shutil.rmtree(profile_dir, ignore_errors=True)
                        if not os.path.exists(profile_dir):
                            break
                        time.sleep(0.5)
            threading.Thread(target=cleanup_profile, daemon=True).start()
            return True
        except Exception:
            shutil.rmtree(profile_dir, ignore_errors=True)
    return webbrowser.open(url)


def guess_mime(name):
    n = (name or "").lower()
    if n.endswith(".jpg") or n.endswith(".jpeg"):
        return "image/jpeg"
    if n.endswith(".webp"):
        return "image/webp"
    return "image/png"


def data_url_to_bytes(data_url):
    if not data_url or not data_url.startswith("data:"):
        return None, None
    header, b64 = data_url.split(",", 1)
    mime = header.split(":")[1].split(";")[0]
    return base64.b64decode(b64), mime


def fetch_url_to_bytes(url):
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return r.content


def image_bytes_from(obj):
    if not obj:
        return None, None
    name = obj.get("name") or ""
    if obj.get("dataUrl"):
        data, mime = data_url_to_bytes(obj["dataUrl"])
        return data, (mime or guess_mime(name))
    if obj.get("url"):
        try:
            return fetch_url_to_bytes(obj["url"]), guess_mime(name or obj["url"])
        except Exception:
            return None, None
    return None, None


def save_image_bytes(data, ext, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = "img_%s_%s.%s" % (ts, uuid.uuid4().hex[:8], ext)
    path = os.path.join(out_dir, name)
    with open(path, "wb") as f:
        f.write(data)
    return name, path


def build_data_url(data, mime):
    b64 = base64.b64encode(data).decode("ascii")
    return "data:%s;base64,%s" % (mime, b64)


def init_history_db():
    os.makedirs(HISTORY_ASSET_DIR, exist_ok=True)
    os.makedirs(HISTORY_THUMB_DIR, exist_ok=True)
    with sqlite3.connect(HISTORY_DB_PATH, timeout=10) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS history_records (
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                mode TEXT NOT NULL,
                prompt TEXT NOT NULL,
                model TEXT NOT NULL,
                size TEXT NOT NULL,
                params_json TEXT NOT NULL,
                outputs_json TEXT NOT NULL,
                refs_json TEXT NOT NULL,
                mask_json TEXT,
                elapsed REAL,
                usage_json TEXT,
                api_host TEXT
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(history_records)")}
        migrations = {
            "project_id": "TEXT NOT NULL DEFAULT 'uncategorized'",
            "status": "TEXT NOT NULL DEFAULT 'success'",
            "error_json": "TEXT",
            "finished_at": "TEXT",
            "task_id": "TEXT",
        }
        for name, definition in migrations.items():
            if name not in columns:
                conn.execute("ALTER TABLE history_records ADD COLUMN %s %s" % (name, definition))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO projects (id, name, is_default, created_at) VALUES (?, ?, 1, ?)",
            (DEFAULT_PROJECT_ID, "未分类", datetime.now().astimezone().isoformat(timespec="seconds")),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS hidden_paths (
                path TEXT PRIMARY KEY,
                hidden_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_created ON history_records(created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_project ON history_records(project_id, created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_status ON history_records(status)")


def history_db():
    init_history_db()
    conn = sqlite3.connect(HISTORY_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def safe_image_ext(name, mime):
    by_mime = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
    if mime in by_mime:
        return by_mime[mime]
    ext = os.path.splitext(name or "")[1].lower()
    return ext if ext in IMAGE_EXTENSIONS else ".png"


def save_history_thumbnail(data, digest):
    if not HAS_PIL:
        return None
    os.makedirs(HISTORY_THUMB_DIR, exist_ok=True)
    name = digest + ".jpg"
    path = os.path.join(HISTORY_THUMB_DIR, name)
    if os.path.isfile(path):
        return name
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.thumbnail((420, 420))
            if image.mode not in ("RGB", "L"):
                background = Image.new("RGB", image.size, "white")
                if "A" in image.getbands():
                    background.paste(image, mask=image.getchannel("A"))
                else:
                    background.paste(image)
                image = background
            elif image.mode == "L":
                image = image.convert("RGB")
            image.save(path, "JPEG", quality=82, optimize=True)
        return name
    except Exception:
        return None


def save_history_asset(data, name, mime):
    os.makedirs(HISTORY_ASSET_DIR, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    asset_name = digest + safe_image_ext(name, mime)
    asset_path = os.path.join(HISTORY_ASSET_DIR, asset_name)
    if not os.path.isfile(asset_path):
        with open(asset_path, "wb") as f:
            f.write(data)
    thumb = save_history_thumbnail(data, digest)
    return {"name": name or asset_name, "asset": asset_name, "thumb": thumb, "mime": mime or guess_mime(name)}


def create_history_record(mode, params, outputs, refs, mask, elapsed, usage, api_url,
                          project_id=DEFAULT_PROJECT_ID, status="success", error=None,
                          task_id=None, created_at=None):
    successful = [item for item in outputs if item.get("path")]
    record_id = uuid.uuid4().hex
    created_at = created_at or datetime.now().astimezone().isoformat(timespec="seconds")
    finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
    host = urlparse(api_url or "").netloc
    project_id = project_id or DEFAULT_PROJECT_ID
    with history_db() as conn:
        exists = conn.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone()
    if not exists:
        project_id = DEFAULT_PROJECT_ID
    with history_db() as conn:
        conn.execute(
            """
            INSERT INTO history_records
            (id, created_at, mode, prompt, model, size, params_json, outputs_json,
             refs_json, mask_json, elapsed, usage_json, api_host, project_id,
             status, error_json, finished_at, task_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                created_at,
                mode,
                str(params.get("prompt") or ""),
                str(params.get("model") or ""),
                str(params.get("size") or ""),
                json.dumps(params, ensure_ascii=False),
                json.dumps(successful, ensure_ascii=False),
                json.dumps(refs, ensure_ascii=False),
                json.dumps(mask, ensure_ascii=False) if mask else None,
                elapsed,
                json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                host,
                project_id,
                status,
                json.dumps(error, ensure_ascii=False) if error is not None else None,
                finished_at,
                task_id,
            ),
        )
    return record_id


def _json_value(text, fallback):
    try:
        return json.loads(text) if text else fallback
    except Exception:
        return fallback


def _history_asset_url(kind, name):
    return "/api/history/%s/%s" % (kind, name) if name else None


def history_row_to_detail(row):
    outputs = _json_value(row["outputs_json"], [])
    refs = _json_value(row["refs_json"], [])
    mask = _json_value(row["mask_json"], None)
    for index, item in enumerate(outputs):
        item["url"] = "/api/history/image/%s/%d" % (row["id"], index)
        item["thumbnail"] = _history_asset_url("thumb", item.get("thumb")) or item["url"]
    for item in refs:
        item["url"] = _history_asset_url("asset", item.get("asset"))
        item["thumbnail"] = _history_asset_url("thumb", item.get("thumb")) or item["url"]
    if mask:
        mask["url"] = _history_asset_url("asset", mask.get("asset"))
        mask["thumbnail"] = _history_asset_url("thumb", mask.get("thumb")) or mask["url"]
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "mode": row["mode"],
        "prompt": row["prompt"],
        "model": row["model"],
        "size": row["size"],
        "params": _json_value(row["params_json"], {}),
        "outputs": outputs,
        "references": refs,
        "mask": mask,
        "elapsed": row["elapsed"],
        "usage": _json_value(row["usage_json"], None),
        "api_host": row["api_host"],
        "project_id": row["project_id"] or DEFAULT_PROJECT_ID,
        "status": row["status"] or "success",
        "error": _json_value(row["error_json"], None),
        "finished_at": row["finished_at"],
        "task_id": row["task_id"],
        "legacy": False,
    }


def recorded_output_paths():
    paths = set()
    with history_db() as conn:
        rows = conn.execute("SELECT outputs_json FROM history_records").fetchall()
    for row in rows:
        for item in _json_value(row["outputs_json"], []):
            if item.get("path"):
                paths.add(os.path.normcase(os.path.abspath(item["path"])))
    with history_db() as conn:
        hidden = conn.execute("SELECT path FROM hidden_paths").fetchall()
    for row in hidden:
        paths.add(os.path.normcase(os.path.abspath(row["path"])))
    return paths


def legacy_history_items():
    cfg = load_config()
    out_dir = cfg.get("output_dir") or HISTORY_DIR_DEFAULT
    if not os.path.isdir(out_dir):
        return []
    known = recorded_output_paths()
    items = []
    try:
        entries = list(os.scandir(out_dir))
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or os.path.splitext(entry.name)[1].lower() not in IMAGE_EXTENSIONS:
            continue
        full_path = os.path.abspath(entry.path)
        if os.path.normcase(full_path) in known:
            continue
        legacy_id = "legacy_" + hashlib.sha1(full_path.encode("utf-8")).hexdigest()
        modified = datetime.fromtimestamp(entry.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        items.append({"id": legacy_id, "path": full_path, "filename": entry.name, "created_at": modified})
    return items


def find_legacy_item(record_id):
    for item in legacy_history_items():
        if item["id"] == record_id:
            return item
    return None


def get_history_detail(record_id):
    if record_id.startswith("legacy_"):
        item = find_legacy_item(record_id)
        if not item:
            return None
        url = "/api/history/legacy/" + record_id
        return {
            "id": record_id, "created_at": item["created_at"], "mode": "unknown",
            "prompt": "", "model": "", "size": "", "params": {},
            "outputs": [{"filename": item["filename"], "path": item["path"], "url": url, "thumbnail": url}],
            "references": [], "mask": None, "elapsed": None, "usage": None,
            "api_host": None, "project_id": DEFAULT_PROJECT_ID, "status": "legacy",
            "error": None, "finished_at": item["created_at"], "task_id": None, "legacy": True,
        }
    with history_db() as conn:
        row = conn.execute("SELECT * FROM history_records WHERE id=?", (record_id,)).fetchone()
    return history_row_to_detail(row) if row else None


def list_history(page=1, limit=24, filters=None):
    filters = filters or {}
    clauses = []
    values = []
    for key, column in (("project_id", "project_id"), ("model", "model"), ("status", "status")):
        value = filters.get(key)
        if value:
            clauses.append(column + "=?")
            values.append(value)
    if filters.get("date_from"):
        clauses.append("created_at>=?")
        values.append(filters["date_from"] + "T00:00:00")
    if filters.get("date_to"):
        clauses.append("created_at<?")
        try:
            next_day = datetime.strptime(filters["date_to"], "%Y-%m-%d") + timedelta(days=1)
            values.append(next_day.strftime("%Y-%m-%d") + "T00:00:00")
        except ValueError:
            values.append(filters["date_to"] + "T23:59:59")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with history_db() as conn:
        rows = conn.execute(
            "SELECT id, created_at, mode, prompt, model, size, outputs_json, project_id, status, error_json "
            "FROM history_records" + where + " ORDER BY created_at DESC", values
        ).fetchall()
    summaries = []
    for row in rows:
        outputs = _json_value(row["outputs_json"], [])
        first = outputs[0] if outputs else {}
        summaries.append({
            "id": row["id"], "created_at": row["created_at"], "mode": row["mode"],
            "prompt": row["prompt"], "model": row["model"], "size": row["size"],
            "thumbnail": _history_asset_url("thumb", first.get("thumb")) or (
                "/api/history/image/%s/0" % row["id"] if outputs else None
            ),
            "output_count": len(outputs), "legacy": False,
            "project_id": row["project_id"] or DEFAULT_PROJECT_ID,
            "status": row["status"] or "success",
            "error": _json_value(row["error_json"], None),
        })
    include_legacy = (not filters.get("project_id") or filters.get("project_id") == DEFAULT_PROJECT_ID)
    include_legacy = include_legacy and (not filters.get("status") or filters.get("status") == "legacy")
    include_legacy = include_legacy and not filters.get("model")
    if include_legacy:
        for item in legacy_history_items():
            day = item["created_at"][:10]
            if filters.get("date_from") and day < filters["date_from"]:
                continue
            if filters.get("date_to") and day > filters["date_to"]:
                continue
            summaries.append({
                "id": item["id"], "created_at": item["created_at"], "mode": "unknown",
                "prompt": "", "model": "", "size": "",
                "thumbnail": "/api/history/legacy/" + item["id"],
                "output_count": 1, "legacy": True, "project_id": DEFAULT_PROJECT_ID,
                "status": "legacy", "error": None,
            })
    summaries.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    total = len(summaries)
    start = (page - 1) * limit
    records = summaries[start:start + limit]
    with history_db() as conn:
        models = [row[0] for row in conn.execute("SELECT DISTINCT model FROM history_records WHERE model<>'' ORDER BY model")]
    return {"ok": True, "records": records, "page": page, "limit": limit, "total": total, "models": models}


def _file_size(path):
    try:
        return os.path.getsize(path) if path and os.path.isfile(path) else 0
    except OSError:
        return 0


def _chunks(items, size=500):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _paths_from_row(row):
    outputs = _json_value(row["outputs_json"], [])
    refs = _json_value(row["refs_json"], [])
    mask = _json_value(row["mask_json"], None)
    output_paths = [item.get("path") for item in outputs if item.get("path")]
    asset_names = [item.get("asset") for item in refs if item.get("asset")]
    if mask and mask.get("asset"):
        asset_names.append(mask["asset"])
    thumb_names = [item.get("thumb") for item in outputs + refs if item.get("thumb")]
    if mask and mask.get("thumb"):
        thumb_names.append(mask["thumb"])
    return output_paths, asset_names, thumb_names


def list_projects():
    with history_db() as conn:
        projects = [dict(row) for row in conn.execute("SELECT * FROM projects ORDER BY is_default DESC, name COLLATE NOCASE")]
        rows = conn.execute("SELECT project_id, created_at, outputs_json, refs_json, mask_json FROM history_records").fetchall()
    stats = defaultdict(lambda: {"record_count": 0, "latest_at": None, "bytes": 0})
    seen = defaultdict(set)
    for row in rows:
        project_id = row["project_id"] or DEFAULT_PROJECT_ID
        item = stats[project_id]
        item["record_count"] += 1
        if not item["latest_at"] or row["created_at"] > item["latest_at"]:
            item["latest_at"] = row["created_at"]
        output_paths, asset_names, thumb_names = _paths_from_row(row)
        paths = output_paths + [os.path.join(HISTORY_ASSET_DIR, name) for name in asset_names]
        paths += [os.path.join(HISTORY_THUMB_DIR, name) for name in thumb_names]
        for path in paths:
            normalized = os.path.normcase(os.path.abspath(path))
            if normalized not in seen[project_id]:
                seen[project_id].add(normalized)
                item["bytes"] += _file_size(path)
    legacy = legacy_history_items()
    stats[DEFAULT_PROJECT_ID]["record_count"] += len(legacy)
    for item in legacy:
        stats[DEFAULT_PROJECT_ID]["bytes"] += _file_size(item["path"])
        if not stats[DEFAULT_PROJECT_ID]["latest_at"] or item["created_at"] > stats[DEFAULT_PROJECT_ID]["latest_at"]:
            stats[DEFAULT_PROJECT_ID]["latest_at"] = item["created_at"]
    for project in projects:
        project.update(stats[project["id"]])
    return {"ok": True, "projects": projects}


def create_project(name):
    name = str(name or "").strip()
    if not name:
        raise ValueError("项目名称不能为空")
    if len(name) > 80:
        raise ValueError("项目名称不能超过 80 个字符")
    project_id = uuid.uuid4().hex
    try:
        with history_db() as conn:
            conn.execute("INSERT INTO projects (id, name, is_default, created_at) VALUES (?, ?, 0, ?)",
                         (project_id, name, datetime.now().astimezone().isoformat(timespec="seconds")))
    except sqlite3.IntegrityError:
        raise ValueError("已经存在同名项目")
    return project_id


def rename_project(project_id, name):
    if project_id == DEFAULT_PROJECT_ID:
        raise ValueError("“未分类”项目不能重命名")
    name = str(name or "").strip()
    if not name:
        raise ValueError("项目名称不能为空")
    if len(name) > 80:
        raise ValueError("项目名称不能超过 80 个字符")
    try:
        with history_db() as conn:
            changed = conn.execute("UPDATE projects SET name=? WHERE id=? AND is_default=0", (name, project_id)).rowcount
            if not changed:
                raise ValueError("项目不存在")
    except sqlite3.IntegrityError:
        raise ValueError("已经存在同名项目")


def delete_project(project_id):
    if project_id == DEFAULT_PROJECT_ID:
        raise ValueError("“未分类”项目不能删除")
    with history_db() as conn:
        exists = conn.execute("SELECT 1 FROM projects WHERE id=? AND is_default=0", (project_id,)).fetchone()
        if not exists:
            raise ValueError("项目不存在")
        conn.execute("UPDATE history_records SET project_id=? WHERE project_id=?", (DEFAULT_PROJECT_ID, project_id))
        conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
    cfg = load_config()
    if cfg.get("current_project_id") == project_id:
        cfg["current_project_id"] = DEFAULT_PROJECT_ID
        save_config(cfg)


def move_history_records(record_ids, project_id):
    with history_db() as conn:
        if not conn.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
            raise ValueError("目标项目不存在")
        regular = [item for item in record_ids if not str(item).startswith("legacy_")]
        for chunk in _chunks(regular):
            marks = ",".join("?" for _ in chunk)
            conn.execute("UPDATE history_records SET project_id=? WHERE id IN (" + marks + ")", [project_id] + chunk)
    for record_id in [item for item in record_ids if str(item).startswith("legacy_")]:
        item = find_legacy_item(record_id)
        if item:
            params = {"prompt": "", "model": "", "size": ""}
            create_history_record("unknown", params, [{"filename": item["filename"], "path": item["path"], "mime": guess_mime(item["filename"])}],
                                  [], None, None, None, "", project_id=project_id, status="legacy", created_at=item["created_at"])


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR)]


def move_files_to_recycle_bin(paths):
    existing = []
    for path in paths:
        if path and os.path.isfile(path):
            existing.append(os.path.abspath(path))
    if not existing:
        return []
    if os.name != "nt":
        raise RuntimeError("当前系统不支持回收站操作")
    source = "\0".join(existing) + "\0\0"
    operation = SHFILEOPSTRUCTW(None, 3, source, None, 0x0040 | 0x0010 | 0x0400, False, None, None)
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0 or operation.fAnyOperationsAborted:
        raise RuntimeError("移入回收站失败或操作被取消（错误 %s）" % result)
    return existing


def referenced_asset_names():
    assets, thumbs = set(), set()
    with history_db() as conn:
        rows = conn.execute("SELECT outputs_json, refs_json, mask_json FROM history_records").fetchall()
    for row in rows:
        _, asset_names, thumb_names = _paths_from_row(row)
        assets.update(asset_names)
        thumbs.update(thumb_names)
    return assets, thumbs


def cleanup_orphan_resources(use_recycle=True):
    assets, thumbs = referenced_asset_names()
    orphan_paths = []
    for root, referenced in ((HISTORY_ASSET_DIR, assets), (HISTORY_THUMB_DIR, thumbs)):
        if not os.path.isdir(root):
            continue
        for entry in os.scandir(root):
            if entry.is_file() and entry.name not in referenced:
                orphan_paths.append(entry.path)
    released = sum(_file_size(path) for path in orphan_paths)
    if orphan_paths:
        if use_recycle:
            move_files_to_recycle_bin(orphan_paths)
        else:
            for path in orphan_paths:
                os.remove(path)
    return {"file_count": len(orphan_paths), "bytes": released}


def delete_history_records(record_ids, delete_files=False):
    record_ids = [str(item) for item in record_ids]
    deleted, output_paths = 0, []
    regular = [item for item in record_ids if not item.startswith("legacy_")]
    legacy_ids = [item for item in record_ids if item.startswith("legacy_")]
    with history_db() as conn:
        for chunk in _chunks(regular):
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute("SELECT id, outputs_json FROM history_records WHERE id IN (" + marks + ")", chunk).fetchall()
            for row in rows:
                for item in _json_value(row["outputs_json"], []):
                    if item.get("path"):
                        output_paths.append(item["path"])
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            for path in [item.get("path") for row in rows for item in _json_value(row["outputs_json"], []) if item.get("path")]:
                conn.execute("INSERT OR REPLACE INTO hidden_paths(path, hidden_at) VALUES (?, ?)", (os.path.abspath(path), now))
            deleted += conn.execute("DELETE FROM history_records WHERE id IN (" + marks + ")", chunk).rowcount
        for record_id in legacy_ids:
            item = find_legacy_item(record_id)
            if item:
                output_paths.append(item["path"])
                conn.execute("INSERT OR REPLACE INTO hidden_paths(path, hidden_at) VALUES (?, ?)",
                             (os.path.abspath(item["path"]), datetime.now().astimezone().isoformat(timespec="seconds")))
                deleted += 1
    released = sum(_file_size(path) for path in output_paths) if delete_files else 0
    moved = move_files_to_recycle_bin(output_paths) if delete_files else []
    orphans = cleanup_orphan_resources(use_recycle=True) if delete_files else {"file_count": 0, "bytes": 0}
    return {"ok": True, "deleted": deleted, "files_moved": len(moved),
            "released_bytes": released + orphans["bytes"], "orphan_files": orphans["file_count"]}


def storage_stats():
    output_paths, asset_paths, thumb_paths = set(), set(), set()
    with history_db() as conn:
        rows = conn.execute("SELECT outputs_json, refs_json, mask_json FROM history_records").fetchall()
    for row in rows:
        outputs, assets, thumbs = _paths_from_row(row)
        output_paths.update(os.path.abspath(path) for path in outputs)
        asset_paths.update(os.path.join(HISTORY_ASSET_DIR, name) for name in assets)
        thumb_paths.update(os.path.join(HISTORY_THUMB_DIR, name) for name in thumbs)
    cfg = load_config()
    output_root = cfg.get("output_dir") or HISTORY_DIR_DEFAULT
    if os.path.isdir(output_root):
        try:
            for entry in os.scandir(output_root):
                if entry.is_file() and os.path.splitext(entry.name)[1].lower() in IMAGE_EXTENSIONS:
                    output_paths.add(os.path.abspath(entry.path))
        except OSError:
            pass
    if os.path.isdir(HISTORY_ASSET_DIR):
        asset_paths.update(entry.path for entry in os.scandir(HISTORY_ASSET_DIR) if entry.is_file())
    if os.path.isdir(HISTORY_THUMB_DIR):
        thumb_paths.update(entry.path for entry in os.scandir(HISTORY_THUMB_DIR) if entry.is_file())
    database_paths = [HISTORY_DB_PATH, HISTORY_DB_PATH + "-wal", HISTORY_DB_PATH + "-shm"]
    categories = {
        "outputs": sum(_file_size(path) for path in output_paths),
        "assets": sum(_file_size(path) for path in asset_paths),
        "thumbs": sum(_file_size(path) for path in thumb_paths),
        "database": sum(_file_size(path) for path in database_paths),
    }
    categories["total"] = sum(categories.values())
    try:
        disk = shutil.disk_usage(os.path.abspath(output_root))
        disk_free = disk.free
    except OSError:
        disk_free = None
    threshold = int(cfg.get("storage_warning_bytes") or 0)
    enabled = bool(cfg.get("storage_warning_enabled"))
    return {"ok": True, "categories": categories, "warning_enabled": enabled,
            "warning_bytes": threshold, "warning_triggered": enabled and threshold > 0 and categories["total"] >= threshold,
            "disk_free": disk_free}


def records_for_cleanup(project_id=None, before=None, status=None):
    filters = {"project_id": project_id, "status": status}
    listing = list_history(1, 1000000, filters)
    records = listing["records"]
    if before:
        records = [item for item in records if (item.get("created_at") or "")[:10] < before]
    return records


def cleanup_preview(project_id=None, before=None, status=None):
    records = records_for_cleanup(project_id, before, status)
    total_bytes = 0
    for item in records:
        detail = get_history_detail(item["id"])
        if detail:
            total_bytes += sum(_file_size(output.get("path")) for output in detail.get("outputs", []))
    return {"ok": True, "record_count": len(records), "output_count": sum(item.get("output_count", 0) for item in records),
            "releasable_bytes": total_bytes, "ids": [item["id"] for item in records]}


class GenerationFailure(Exception):
    def __init__(self, message, status="failed", http_status=None, detail=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.http_status = http_status
        self.detail = detail


def _estimated_total_seconds(model, size):
    with history_db() as conn:
        rows = conn.execute(
            "SELECT elapsed FROM history_records WHERE status='success' AND model=? AND size=? AND elapsed IS NOT NULL "
            "ORDER BY created_at DESC LIMIT 20", (model or "", size or "")
        ).fetchall()
    values = [float(row[0]) for row in rows if row[0] is not None and float(row[0]) > 0]
    return round(sum(values) / len(values), 1) if values else None


def _task_update(task_id, **changes):
    if not task_id:
        return
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        task.update(changes)
        task["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")


def _error_text(value):
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


def perform_generation(payload, task_id=None):
    cfg = load_config()
    mode = payload.get("mode", "generations")
    endpoint_url, endpoint_key = resolve_endpoint(cfg, mode)
    if not endpoint_key:
        raise GenerationFailure("未配置 API Key（点右上角齿轮设置）", http_status=400)
    try:
        endpoint_url = normalize_api_url(endpoint_url, "图生图 API 地址" if mode == "edits" else "文生图 API 地址")
    except ValueError as exc:
        raise GenerationFailure(str(exc), http_status=400) from exc
    params = payload.get("params", {}) or {}
    images = payload.get("images", []) or []
    mask = payload.get("mask")
    project_id = payload.get("project_id") or cfg.get("current_project_id") or DEFAULT_PROJECT_ID
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    model = str(params.get("model") or "").strip()
    if not model:
        raise GenerationFailure("未选择模型，请先刷新模型列表并选择模型", http_status=400)
    body_params = build_body_params(cfg, mode, params)
    _task_update(task_id, model=body_params.get("model"), size=body_params.get("size"),
                 estimated_total=_estimated_total_seconds(body_params.get("model"), body_params.get("size")))

    headers = {"Authorization": "Bearer " + endpoint_key}
    out_dir = cfg.get("output_dir") or HISTORY_DIR_DEFAULT
    history_ref_bytes = []
    history_mask_bytes = None
    files = []
    if mode == "edits":
        _task_update(task_id, status="uploading", phase="uploading")
        for image in images:
            data, mime = image_bytes_from(image)
            if data is None:
                continue
            name = image.get("name") or "image.png"
            if "." not in name:
                name += ".png"
            files.append(("image", (name, data, mime or "image/png")))
            history_ref_bytes.append({"data": data, "name": name, "mime": mime or "image/png"})
        if mask:
            mask_data, mask_mime = image_bytes_from(mask)
            if mask_data:
                mask_name = mask.get("name") or "mask.png"
                files.append(("mask", (mask_name, mask_data, mask_mime or "image/png")))
                history_mask_bytes = {"data": mask_data, "name": mask_name, "mime": mask_mime or "image/png"}
        if not files:
            raise GenerationFailure("图生图需要至少一张可读取的参考图", http_status=400)

    history_refs = [save_history_asset(item["data"], item["name"], item["mime"]) for item in history_ref_bytes]
    history_mask = None
    if history_mask_bytes:
        history_mask = save_history_asset(history_mask_bytes["data"], history_mask_bytes["name"], history_mask_bytes["mime"])

    t0 = time.time()

    def fail_and_record(message, status="failed", http_status=None, detail=None):
        elapsed = round(time.time() - t0, 2)
        error = {"message": message, "detail": detail, "http_status": http_status}
        history_id = create_history_record(
            mode, body_params, [], history_refs, history_mask, elapsed, None, endpoint_url,
            project_id=project_id, status=status, error=error, task_id=task_id, created_at=started_at,
        )
        raise GenerationFailure(message, status=status, http_status=http_status, detail={"history_id": history_id, "raw": detail})

    try:
        _task_update(task_id, status="generating", phase="generating")
        if mode == "edits":
            response = requests.post(endpoint_url, headers=headers, data=multipart_fields(body_params),
                                     files=files, timeout=REQUEST_TIMEOUT)
        else:
            request_headers = dict(headers)
            request_headers["Content-Type"] = "application/json"
            response = requests.post(endpoint_url, headers=request_headers, json=body_params, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.Timeout:
        fail_and_record("请求超时（超过 5 分钟）", status="timeout", http_status=504)
    except Exception as exc:
        fail_and_record("请求失败: " + str(exc), status="failed", http_status=502)

    elapsed = round(time.time() - t0, 2)
    if response.status_code != 200:
        try:
            response_error = response.json()
        except Exception:
            response_error = response.text[:1000]
        fail_and_record("API 返回错误（HTTP %s）" % response.status_code, "failed", response.status_code, response_error)
    try:
        data = parse_generation_response(response)
    except Exception:
        fail_and_record("API 返回内容不是 JSON 或可识别的 SSE", "failed", 502, response.text[:1000])

    _task_update(task_id, status="downloading", phase="downloading")
    results, history_outputs = [], []
    ext = body_params.get("output_format") or "png"
    if ext == "jpeg":
        ext = "jpg"
    mime_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
    for item in data.get("data", []):
        image_bytes = None
        if item.get("b64_json"):
            try:
                image_bytes = base64.b64decode(item["b64_json"])
            except Exception:
                image_bytes = None
        elif item.get("url"):
            try:
                image_bytes = fetch_url_to_bytes(item["url"])
            except Exception as exc:
                results.append({"error": "下载图片失败: " + str(exc)})
                continue
        if not image_bytes:
            results.append({"error": "无图片数据"})
            continue
        _task_update(task_id, status="saving", phase="saving")
        name, path = save_image_bytes(image_bytes, ext, out_dir)
        digest = hashlib.sha256(image_bytes).hexdigest()
        thumb = save_history_thumbnail(image_bytes, digest)
        results.append({"dataUrl": build_data_url(image_bytes, mime_map.get(ext, "image/png")),
                        "filename": name, "path": path})
        history_outputs.append({"filename": name, "path": path, "mime": mime_map.get(ext, "image/png"), "thumb": thumb})
    if not history_outputs:
        fail_and_record("API 未返回可保存的图片", "failed", 502, results)
    history_id = create_history_record(
        mode, body_params, history_outputs, history_refs, history_mask, elapsed, data.get("usage"), endpoint_url,
        project_id=project_id, status="success", task_id=task_id, created_at=started_at,
    )
    return {"ok": True, "images": results, "elapsed": elapsed, "usage": data.get("usage"), "history_id": history_id}


def _active_task_count():
    with TASKS_LOCK:
        return sum(1 for task in TASKS.values() if task.get("status") not in ("success", "failed", "timeout"))


def _task_snapshot(task, include_result=False):
    snapshot = {key: value for key, value in task.items() if key not in ("payload", "result")}
    started = task.get("started_monotonic") or time.monotonic()
    snapshot["elapsed"] = round(time.monotonic() - started, 1) if task.get("status") not in ("success", "failed", "timeout") else task.get("elapsed", 0)
    estimate = task.get("estimated_total")
    snapshot["estimated_remaining"] = max(0, round(estimate - snapshot["elapsed"], 1)) if estimate else None
    if include_result:
        snapshot["result"] = task.get("result")
    return snapshot


def _run_task(task_id):
    with TASKS_LOCK:
        payload = TASKS[task_id]["payload"]
    try:
        result = perform_generation(payload, task_id)
        _task_update(task_id, status="success", phase="success", result=result,
                     history_id=result.get("history_id"), elapsed=result.get("elapsed", 0), finished_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    except GenerationFailure as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"raw": exc.detail}
        _task_update(task_id, status=exc.status, phase=exc.status, error={"message": exc.message, "detail": detail},
                     history_id=detail.get("history_id"), elapsed=round(time.monotonic() - TASKS[task_id]["started_monotonic"], 1),
                     finished_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    except Exception as exc:
        _task_update(task_id, status="failed", phase="failed", error={"message": "本地任务失败: " + str(exc)},
                     elapsed=round(time.monotonic() - TASKS[task_id]["started_monotonic"], 1),
                     finished_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    finally:
        with TASKS_LOCK:
            TASKS.get(task_id, {}).pop("payload", None)


def create_generation_task(payload):
    if _active_task_count() >= MAX_ACTIVE_TASKS:
        raise ValueError("已有 %s 个任务正在处理，请等待其中一个完成" % MAX_ACTIVE_TASKS)
    task_id = uuid.uuid4().hex
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    task = {"id": task_id, "created_at": now, "updated_at": now, "status": "queued", "phase": "queued",
            "detached": False, "payload": payload, "result": None, "error": None, "history_id": None,
            "project_id": payload.get("project_id") or DEFAULT_PROJECT_ID, "prompt": str((payload.get("params") or {}).get("prompt") or "")[:200],
            "started_monotonic": time.monotonic(), "estimated_total": None}
    with TASKS_LOCK:
        TASKS[task_id] = task
        if len(TASKS) > 100:
            finished = [item for item in TASKS.values() if item.get("status") in ("success", "failed", "timeout")]
            for old in sorted(finished, key=lambda item: item.get("created_at", ""))[:-80]:
                TASKS.pop(old["id"], None)
    threading.Thread(target=_run_task, args=(task_id,), daemon=True).start()
    return _task_snapshot(task)


def list_tasks():
    with TASKS_LOCK:
        tasks = [_task_snapshot(task) for task in TASKS.values()]
    tasks.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return {"ok": True, "tasks": tasks[:50], "active": sum(item["status"] not in ("success", "failed", "timeout") for item in tasks),
            "max_active": MAX_ACTIVE_TASKS}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "shengtu-tool/2.2.0"

    def log_message(self, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length:
            return self.rfile.read(length)
        return b""

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_html()
        elif path == "/api/config":
            self._send_json(load_config())
        elif path == "/api/sizes":
            self._send_json({"sizes": SIZES})
        elif path == "/api/status":
            self._send_json({"ok": True, "pil": HAS_PIL})
        elif path == "/api/models":
            self._handle_models()
        elif path == "/api/projects":
            self._send_json(list_projects())
        elif path == "/api/storage":
            self._send_json(storage_stats())
        elif path == "/api/cleanup/preview":
            query = parse_qs(parsed.query)
            self._send_json(cleanup_preview(query.get("project_id", [None])[0], query.get("before", [None])[0], query.get("status", [None])[0]))
        elif path == "/api/tasks":
            self._send_json(list_tasks())
        elif path.startswith("/api/tasks/"):
            task_id = path.rsplit("/", 1)[-1]
            with TASKS_LOCK:
                task = TASKS.get(task_id)
                snapshot = _task_snapshot(task, include_result=True) if task else None
            if snapshot:
                self._send_json({"ok": True, "task": snapshot})
            else:
                self._send_json({"ok": False, "error": "任务不存在"}, 404)
        elif path == "/api/history":
            query = parse_qs(parsed.query)
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
                limit = max(1, min(60, int(query.get("limit", ["24"])[0])))
            except ValueError:
                page, limit = 1, 24
            filters = {key: query.get(key, [None])[0] for key in ("project_id", "date_from", "date_to", "model", "status")}
            self._send_json(list_history(page, limit, filters))
        elif path.startswith("/api/history/thumb/"):
            self._serve_history_asset(HISTORY_THUMB_DIR, path.rsplit("/", 1)[-1])
        elif path.startswith("/api/history/asset/"):
            self._serve_history_asset(HISTORY_ASSET_DIR, path.rsplit("/", 1)[-1])
        elif path.startswith("/api/history/image/"):
            self._serve_history_image(path)
        elif path.startswith("/api/history/legacy/"):
            record_id = path.rsplit("/", 1)[-1]
            item = find_legacy_item(record_id)
            if item:
                self._serve_file(item["path"])
            else:
                self.send_error(404)
        elif path.startswith("/api/history/"):
            detail = get_history_detail(path.rsplit("/", 1)[-1])
            if detail:
                self._send_json({"ok": True, "record": detail})
            else:
                self._send_json({"ok": False, "error": "历史记录不存在"}, 404)
        else:
            self.send_error(404)

    def _serve_html(self):
        try:
            with open(resource_path("index.html"), "r", encoding="utf-8") as f:
                html = f.read()
        except FileNotFoundError:
            self._send_json({"ok": False, "error": "index.html not found"}, 500)
            return
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, path):
        if not path or not os.path.isfile(path):
            self.send_error(404)
            return
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(os.path.getsize(path)))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        try:
            with open(path, "rb") as source:
                shutil.copyfileobj(source, self.wfile)
        except Exception:
            pass

    def _serve_history_asset(self, root, name):
        if not name or os.path.basename(name) != name:
            self.send_error(400)
            return
        self._serve_file(os.path.join(root, name))

    def _serve_history_image(self, path):
        parts = path.strip("/").split("/")
        if len(parts) != 5:
            self.send_error(404)
            return
        record_id = parts[3]
        try:
            index = int(parts[4])
        except ValueError:
            self.send_error(404)
            return
        detail = get_history_detail(record_id)
        outputs = detail.get("outputs", []) if detail else []
        if index < 0 or index >= len(outputs):
            self.send_error(404)
            return
        self._serve_file(outputs[index].get("path"))

    def do_POST(self):
        path = urlparse(self.path).path
        raw = self._read_body()
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            self._send_json({"ok": False, "error": "invalid JSON"}, 400)
            return
        if path == "/api/config":
            self._handle_config(payload)
        elif path == "/api/heartbeat":
            global _last_heartbeat
            _last_heartbeat = __import__("time").time()
            self._send_json({"ok": True})
        elif path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Timer(0.5, lambda: os._exit(0)).start()
        elif path == "/api/projects":
            try:
                project_id = create_project(payload.get("name"))
                self._send_json({"ok": True, "project_id": project_id})
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
        elif path == "/api/projects/rename":
            try:
                rename_project(payload.get("id"), payload.get("name"))
                self._send_json({"ok": True})
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
        elif path == "/api/projects/delete":
            try:
                delete_project(payload.get("id"))
                self._send_json({"ok": True})
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
        elif path == "/api/history/move":
            try:
                move_history_records(payload.get("ids") or [], payload.get("project_id") or DEFAULT_PROJECT_ID)
                self._send_json({"ok": True})
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
        elif path == "/api/history/delete":
            try:
                self._send_json(delete_history_records(payload.get("ids") or [], bool(payload.get("delete_files"))))
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)
        elif path == "/api/cleanup":
            preview = cleanup_preview(payload.get("project_id"), payload.get("before"), payload.get("status"))
            try:
                self._send_json(delete_history_records(preview["ids"], bool(payload.get("delete_files"))))
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)
        elif path == "/api/storage/orphans":
            try:
                result = cleanup_orphan_resources(use_recycle=True)
                result["ok"] = True
                self._send_json(result)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)
        elif path == "/api/tasks":
            try:
                self._send_json({"ok": True, "task": create_generation_task(payload)}, 202)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 429)
        elif path.startswith("/api/tasks/") and path.endswith("/detach"):
            task_id = path.split("/")[-2]
            with TASKS_LOCK:
                task = TASKS.get(task_id)
                if task:
                    task["detached"] = True
            if task:
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "任务不存在"}, 404)
        elif path == "/api/generate":
            self._handle_generate(payload)
        elif path == "/api/pick-folder":
            self._handle_pick_folder()
        else:
            self.send_error(404)

    def _handle_config(self, payload):
        cfg = load_config()
        try:
            for k in ("output_dir", "theme", "current_project_id", "storage_warning_enabled",
                       "storage_warning_bytes"):
                if k in payload and payload[k] is not None:
                    cfg[k] = payload[k]
            if "api_profiles" in payload:
                profiles = payload["api_profiles"]
                if isinstance(profiles, list):
                    cleaned = []
                    for p in profiles:
                        if not isinstance(p, dict):
                            continue
                        url = normalize_api_url(p.get("url", ""), "API 地址")
                        extra_params = p.get("extra_params") or {}
                        if isinstance(extra_params, str):
                            try:
                                extra_params = json.loads(extra_params)
                            except json.JSONDecodeError as exc:
                                raise ValueError("Profile 额外参数必须是合法 JSON") from exc
                        if not isinstance(extra_params, dict):
                            raise ValueError("Profile 额外参数必须是 JSON 对象")
                        cleaned.append({
                            "name": str(p.get("name", "")).strip() or "未命名",
                            "url": url,
                            "key": str(p.get("key", "")).strip(),
                            "model": str(p.get("model", "")).strip(),
                            "extra_params": extra_params,
                        })
                    cfg["api_profiles"] = cleaned
                    if cfg["generations_profile"] >= len(cleaned):
                        cfg["generations_profile"] = 0
                    if cfg["edits_profile"] >= len(cleaned):
                        cfg["edits_profile"] = 0
            for k in ("generations_profile", "edits_profile"):
                if k in payload and payload[k] is not None:
                    try:
                        cfg[k] = max(0, int(payload[k]))
                    except (ValueError, TypeError):
                        cfg[k] = 0
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        save_config(cfg)
        self._send_json({"ok": True, "config": cfg})

    def _handle_models(self):
        cfg = load_config()
        profile = resolve_profile(cfg, "generations")
        if profile:
            api_url = profile.get("url", "")
            api_key = profile.get("key", "")
        else:
            api_url = cfg.get("api_url", "")
            api_key = cfg.get("api_key", "")
        if not api_key:
            self._send_json({"ok": False, "error": "未配置 API Key"}, 400)
            return
        try:
            url = models_url_from(normalize_api_url(api_url, "API 地址"))
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        headers = {"Authorization": "Bearer " + api_key}
        try:
            resp = requests.get(url, headers=headers, timeout=30)
        except Exception as e:
            self._send_json({"ok": False, "error": "请求模型列表失败: " + str(e)}, 502)
            return
        if resp.status_code != 200:
            try:
                err = resp.json()
            except Exception:
                err = resp.text[:500]
            self._send_json({"ok": False, "status": resp.status_code, "error": err}, 502)
            return
        try:
            data = resp.json()
        except Exception:
            self._send_json({"ok": False, "error": "返回非 JSON"}, 502)
            return
        ids = []
        for m in data.get("data", []):
            mid = m.get("id") if isinstance(m, dict) else None
            if mid:
                ids.append(mid)
        self._send_json({"ok": True, "models": sorted(set(ids))})

    def _handle_pick_folder(self):
        item = (threading.Event(), {})
        picker_queue.put(item)
        event, result = item
        event.wait(120)
        if not event.is_set():
            self._send_json({"ok": False, "error": "文件夹选择窗口等待超时，请重试"}, 504)
        else:
            self._send_json(result)

    def _handle_generate(self, payload):
        cfg = load_config()
        mode = payload.get("mode", "generations")
        endpoint_url, endpoint_key = resolve_endpoint(cfg, mode)
        if not endpoint_key:
            self._send_json({"ok": False, "error": "未配置 API Key（点右上角齿轮设置）"}, 400)
            return
        try:
            endpoint_url = normalize_api_url(endpoint_url, "图生图 API 地址" if mode == "edits" else "文生图 API 地址")
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        params = payload.get("params", {}) or {}
        images = payload.get("images", []) or []
        mask = payload.get("mask")

        model = str(params.get("model") or "").strip()
        if not model:
            self._send_json({"ok": False, "error": "未选择模型，请先刷新模型列表并选择模型"}, 400)
            return
        body_params = build_body_params(cfg, mode, params)

        headers = {"Authorization": "Bearer " + endpoint_key}
        out_dir = cfg.get("output_dir") or HISTORY_DIR_DEFAULT
        history_ref_bytes = []
        history_mask_bytes = None

        t0 = time.time()
        try:
            if mode == "edits":
                url = endpoint_url
                files = []
                for img in images:
                    data, mime = image_bytes_from(img)
                    if data is None:
                        continue
                    name = img.get("name") or "image.png"
                    if "." not in name:
                        name += ".png"
                    files.append(("image", (name, data, mime or "image/png")))
                    history_ref_bytes.append({"data": data, "name": name, "mime": mime or "image/png"})
                if mask:
                    mdata, mmime = image_bytes_from(mask)
                    if mdata:
                        mname = mask.get("name") or "mask.png"
                        files.append(("mask", (mname, mdata, mmime or "image/png")))
                        history_mask_bytes = {"data": mdata, "name": mname, "mime": mmime or "image/png"}
                if not files:
                    self._send_json({"ok": False, "error": "图生图需要至少一张参考图"}, 400)
                    return
                resp = requests.post(url, headers=headers, data=multipart_fields(body_params), files=files, timeout=REQUEST_TIMEOUT)
            else:
                url = endpoint_url
                headers["Content-Type"] = "application/json"
                resp = requests.post(url, headers=headers, json=body_params, timeout=REQUEST_TIMEOUT)
        except requests.exceptions.Timeout:
            self._send_json({"ok": False, "error": "请求超时（超过 5 分钟）"}, 504)
            return
        except Exception as e:
            self._send_json({"ok": False, "error": "请求失败: " + str(e)}, 502)
            return

        elapsed = round(time.time() - t0, 2)

        if resp.status_code != 200:
            try:
                err = resp.json()
            except Exception:
                err = resp.text[:1000]
            self._send_json({"ok": False, "status": resp.status_code, "error": err, "elapsed": elapsed}, 502)
            return

        try:
            data = parse_generation_response(resp)
        except Exception:
            self._send_json({"ok": False, "error": "返回非 JSON 或不可识别的 SSE", "body": resp.text[:1000], "elapsed": elapsed}, 502)
            return

        results = []
        history_outputs = []
        ext = body_params.get("output_format") or "png"
        if ext == "jpeg":
            ext = "jpg"
        mime_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
        for item in data.get("data", []):
            img_bytes = None
            if item.get("b64_json"):
                try:
                    img_bytes = base64.b64decode(item["b64_json"])
                except Exception:
                    img_bytes = None
            elif item.get("url"):
                try:
                    img_bytes = fetch_url_to_bytes(item["url"])
                except Exception as e:
                    results.append({"error": "下载图片失败: " + str(e)})
                    continue
            if not img_bytes:
                results.append({"error": "无图片数据"})
                continue
            name, path = save_image_bytes(img_bytes, ext, out_dir)
            digest = hashlib.sha256(img_bytes).hexdigest()
            thumb = save_history_thumbnail(img_bytes, digest)
            results.append({
                "dataUrl": build_data_url(img_bytes, mime_map.get(ext, "image/png")),
                "filename": name,
                "path": path,
            })
            history_outputs.append({
                "filename": name,
                "path": path,
                "mime": mime_map.get(ext, "image/png"),
                "thumb": thumb,
            })
        history_refs = [
            save_history_asset(item["data"], item["name"], item["mime"])
            for item in history_ref_bytes
        ]
        history_mask = None
        if history_mask_bytes:
            history_mask = save_history_asset(
                history_mask_bytes["data"], history_mask_bytes["name"], history_mask_bytes["mime"]
            )
        history_id = create_history_record(
            mode, body_params, history_outputs, history_refs, history_mask,
            elapsed, data.get("usage"), endpoint_url
        )
        self._send_json({
            "ok": True,
            "images": results,
            "elapsed": elapsed,
            "usage": data.get("usage"),
            "history_id": history_id,
        })


picker_queue = queue.Queue()


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def find_free_port(start=7860, end=7890):
    for p in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return None


def run_picker_on_main():
    while True:
        item = picker_queue.get()
        if item is None:
            break
        event, result = item
        root = None
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            root.update()
            root.lift()
            root.focus_force()
            d = filedialog.askdirectory(title="选择历史保存文件夹", parent=root)
            result.update(ok=True, path=d)
        except Exception as e:
            result.update(ok=False, error=str(e))
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
            event.set()


def main():
    init_history_db()
    port = find_free_port()
    if not port:
        print("找不到可用端口 (7860-7890)")
        input("按回车退出...")
        return
    url = "http://127.0.0.1:%d/" % port
    cfg = load_config()
    print("=" * 48)
    print("生图工具 已启动")
    print("地址: " + url)
    print("配置: " + CONFIG_PATH)
    print("历史: " + str(cfg.get("output_dir")))
    print("按 Ctrl+C 退出")
    print("=" * 48)
    server = ThreadingServer(("127.0.0.1", port), Handler)
    st = threading.Thread(target=server.serve_forever, daemon=True)
    st.start()
    threading.Thread(target=heartbeat_watchdog, args=(server,), daemon=True).start()
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.8, lambda: launch_app_window(url + "?v=2.2.0")).start()
    try:
        run_picker_on_main()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
