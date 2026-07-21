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
from urllib.parse import parse_qs, urlparse
from datetime import datetime

import requests

try:
    from PIL import Image
    HAS_PIL = True
except Exception:
    HAS_PIL = False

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
    "model": "gpt-image-2-ssvip",
    "output_dir": "",
    "theme": "system",
}

SIZES = [
    ("1024x576", "1K 16:9"),
    ("576x1024", "1K 9:16"),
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


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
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
    name = "img_%s_%04d.%s" % (ts, int(time.time() * 1000) % 10000, ext)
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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_history_created ON history_records(created_at DESC)")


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


def create_history_record(mode, params, outputs, refs, mask, elapsed, usage, api_url):
    successful = [item for item in outputs if item.get("path")]
    if not successful:
        return None
    record_id = uuid.uuid4().hex
    created_at = datetime.now().astimezone().isoformat(timespec="seconds")
    host = urlparse(api_url or "").netloc
    with history_db() as conn:
        conn.execute(
            """
            INSERT INTO history_records
            (id, created_at, mode, prompt, model, size, params_json, outputs_json,
             refs_json, mask_json, elapsed, usage_json, api_host)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            "api_host": None, "legacy": True,
        }
    with history_db() as conn:
        row = conn.execute("SELECT * FROM history_records WHERE id=?", (record_id,)).fetchone()
    return history_row_to_detail(row) if row else None


def list_history(page=1, limit=24):
    with history_db() as conn:
        rows = conn.execute(
            "SELECT id, created_at, mode, prompt, model, size, outputs_json "
            "FROM history_records ORDER BY created_at DESC"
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
        })
    for item in legacy_history_items():
        summaries.append({
            "id": item["id"], "created_at": item["created_at"], "mode": "unknown",
            "prompt": "", "model": "", "size": "",
            "thumbnail": "/api/history/legacy/" + item["id"],
            "output_count": 1, "legacy": True,
        })
    summaries.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    total = len(summaries)
    start = (page - 1) * limit
    records = summaries[start:start + limit]
    return {"ok": True, "records": records, "page": page, "limit": limit, "total": total}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "shengtu-tool/2.0"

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
        elif path == "/api/history":
            query = parse_qs(parsed.query)
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
                limit = max(1, min(60, int(query.get("limit", ["24"])[0])))
            except ValueError:
                page, limit = 1, 24
            self._send_json(list_history(page, limit))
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
        elif path == "/api/generate":
            self._handle_generate(payload)
        elif path == "/api/pick-folder":
            self._handle_pick_folder()
        else:
            self.send_error(404)

    def _handle_config(self, payload):
        cfg = load_config()
        for k in DEFAULT_CONFIG:
            if k in payload and payload[k] is not None:
                cfg[k] = payload[k]
        save_config(cfg)
        self._send_json({"ok": True, "config": cfg})

    def _handle_models(self):
        cfg = load_config()
        if not cfg.get("api_key"):
            self._send_json({"ok": False, "error": "未配置 API Key"}, 400)
            return
        url = models_url_from(cfg["api_url"])
        headers = {"Authorization": "Bearer " + cfg["api_key"]}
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
            self._send_json({"ok": False, "error": "picker timeout"})
        else:
            self._send_json(result)

    def _handle_generate(self, payload):
        cfg = load_config()
        if not cfg.get("api_key"):
            self._send_json({"ok": False, "error": "未配置 API Key（点右上角齿轮设置）"}, 400)
            return
        mode = payload.get("mode", "generations")
        params = payload.get("params", {}) or {}
        images = payload.get("images", []) or []
        mask = payload.get("mask")

        body_params = {}
        body_params["model"] = params.get("model") or cfg.get("model") or "gpt-image-2-ssvip"
        if params.get("prompt") is not None:
            body_params["prompt"] = params["prompt"]
        if params.get("n"):
            body_params["n"] = int(params["n"])
        if params.get("size"):
            body_params["size"] = params["size"]
        of = params.get("output_format")
        if of:
            body_params["output_format"] = of
            if of in ("jpeg", "webp") and params.get("output_compression") is not None:
                body_params["output_compression"] = int(params["output_compression"])
        if params.get("quality"):
            body_params["quality"] = params["quality"]
        if params.get("moderation"):
            body_params["moderation"] = params["moderation"]

        headers = {"Authorization": "Bearer " + cfg["api_key"]}
        out_dir = cfg.get("output_dir") or HISTORY_DIR_DEFAULT
        history_ref_bytes = []
        history_mask_bytes = None

        t0 = time.time()
        try:
            if mode == "edits":
                url = edits_url_from(cfg["api_url"])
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
                resp = requests.post(url, headers=headers, data=body_params, files=files, timeout=REQUEST_TIMEOUT)
            else:
                url = cfg["api_url"]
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
            data = resp.json()
        except Exception:
            self._send_json({"ok": False, "error": "返回非 JSON", "body": resp.text[:1000], "elapsed": elapsed}, 502)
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
            elapsed, data.get("usage"), cfg.get("api_url")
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
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            d = filedialog.askdirectory(title="选择历史保存文件夹")
            root.destroy()
            result.update(ok=True, path=d)
        except Exception as e:
            result.update(ok=False, error=str(e))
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
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        run_picker_on_main()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
