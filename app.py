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
from urllib.parse import urlparse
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

DEFAULT_CONFIG = {
    "api_url": "https://www.dmxapi.cn/v1/images/generations",
    "api_key": "",
    "model": "gpt-image-2-ssvip",
    "output_dir": "",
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


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "gpt-image-tool/1.0"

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
        path = urlparse(self.path).path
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
                if mask:
                    mdata, mmime = image_bytes_from(mask)
                    if mdata:
                        mname = mask.get("name") or "mask.png"
                        files.append(("mask", (mname, mdata, mmime or "image/png")))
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
            results.append({
                "dataUrl": build_data_url(img_bytes, mime_map.get(ext, "image/png")),
                "filename": name,
                "path": path,
            })
        self._send_json({"ok": True, "images": results, "elapsed": elapsed, "usage": data.get("usage")})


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
