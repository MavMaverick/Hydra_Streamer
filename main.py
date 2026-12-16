#!/usr/bin/env python3
"""HydraStreamer - a locked-down, off-the-record viewer for https://www.hydrahd.app.

Uses Windows' built-in Microsoft Edge WebView2 runtime (via pythonnet/pywebview)
so H.264 / AAC / HEVC / MSE / HLS streams play natively inside the page with
hardware acceleration, without needing a custom Qt WebEngine build.

Install:
    pip install pywebview

Run:
    python main.py
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from ctypes import wintypes
import json
import math
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote_plus, urlparse
import urllib.request

try:
    import certifi  # noqa: E402
except Exception:
    certifi = None

# WebView2 / WinForms require an STA thread; initialize OLE before importing CLR.
ctypes.windll.ole32.OleInitialize(None)

import clr  # noqa: E402
import webview  # noqa: E402

_WV_LIB_DIR = os.path.join(os.path.dirname(webview.__file__), "lib")
_WV_NATIVE_DIR = os.path.join(
    _WV_LIB_DIR,
    "runtimes",
    "win-x64" if sys.maxsize > 2**32 else "win-x86",
    "native",
)
if os.path.isdir(_WV_NATIVE_DIR):
    os.add_dll_directory(_WV_NATIVE_DIR)
if _WV_LIB_DIR not in sys.path:
    sys.path.append(_WV_LIB_DIR)

clr.AddReference("System.Windows.Forms")
clr.AddReference("System.Drawing")
clr.AddReference("Microsoft.Web.WebView2.Core")
clr.AddReference("Microsoft.Web.WebView2.WinForms")

import System  # noqa: E402  # pyright: ignore[reportMissingImports]
from System.Drawing import Bitmap, Color, Font, FontStyle, Icon, Pen, Point, PointF, Rectangle, RectangleF, Size, SolidBrush, StringAlignment, StringFormat, StringFormatFlags  # noqa: E402  # pyright: ignore[reportMissingImports]
from System.Drawing.Drawing2D import ColorBlend, GraphicsPath, LinearGradientBrush, LineCap, LineJoin, SmoothingMode  # noqa: E402  # pyright: ignore[reportMissingImports]
from System.Windows.Forms import (  # noqa: E402  # pyright: ignore[reportMissingImports]
    Application,
    Clipboard,
    ContextMenuStrip,
    Control,
    ControlStyles,
    Cursors,
    DockStyle,
    Form,
    FormBorderStyle,
    FormWindowState,
    Keys,
    Label,
    Panel,
    Padding,
    ToolStripMenuItem,
    ToolStripSeparator,
    Timer as WinTimer,
    ToolTip,
    UnhandledExceptionMode,
)
from Microsoft.Web.WebView2.Core import (  # noqa: E402  # pyright: ignore[reportMissingImports]
    CoreWebView2Environment,
    CoreWebView2EnvironmentOptions,
    CoreWebView2WebResourceContext,
)
from Microsoft.Web.WebView2.WinForms import WebView2  # noqa: E402  # pyright: ignore[reportMissingImports]

APP_VERSION = "1.0.4"
DEFAULT_UPDATE_REPO = "MavMaverick/Hydra_Streamer"
UPDATE_REPO = DEFAULT_UPDATE_REPO
DEFAULT_HOME_URL = "https://www.hydrahd.app"
DEFAULT_ALLOWED_HOSTS = ("hydrahd.app",)
HOME_URL = DEFAULT_HOME_URL
ALLOWED_HOSTS: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS

LOCAL_SCHEMES = frozenset(
    {"about", "blob", "chrome-extension", "data", "devtools", "edge", "filesystem"}
)

BLOCKED_PATTERNS = (
    "doubleclick",
    "googlesyndication",
    "googleadservices",
    "google-analytics",
    "googletagmanager",
    "popads",
    "popcash",
    "popunder",
    "adsterra",
    "exoclick",
    "juicyads",
    "propellerads",
    "propeller-ads",
    "trafficjunky",
    "trafficstars",
    "mc.yandex",
    "an.yandex",
    "analytics",
    "adnxs",
    "adsafeprotected",
    "adcash",
    "admaven",
    "bidswitch",
    "bidvertiser",
    "casalemedia",
    "criteo",
    "doubleverify",
    "hilltopads",
    "media.net",
    "mgid",
    "moatads",
    "onesignal",
    "outbrain",
    "pubmatic",
    "quantserve",
    "revcontent",
    "rubiconproject",
    "scorecardresearch",
    "sharethrough",
    "smartadserver",
    "spotxchange",
    "springserve",
    "taboola",
    "teads",
    "tsyndicate",
    "zedo",
)
def _data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "HydraStreamer")


def _atomic_write_json(path: str, data: object) -> None:
    tmp_path = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def _config_path() -> str:
    return os.path.join(_data_dir(), "config.json")


def _blocklist_path() -> str:
    return os.path.join(_data_dir(), "blocklist.txt")


def _apply_config(cfg: dict) -> None:
    global HOME_URL, ALLOWED_HOSTS, UPDATE_REPO
    UPDATE_REPO = str(cfg.get("update_repo") or DEFAULT_UPDATE_REPO).strip().strip("/")
    url = str(cfg.get("home_url") or DEFAULT_HOME_URL).strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    HOME_URL = url
    hosts: list[str] = []
    parsed_host = (urlparse(url).hostname or "").lower().rstrip(".")
    if parsed_host:
        root = parsed_host[4:] if parsed_host.startswith("www.") else parsed_host
        hosts.append(root)
    for h in cfg.get("allowed_hosts") or DEFAULT_ALLOWED_HOSTS:
        hs = str(h).strip().lower().rstrip(".")
        if hs and hs not in hosts:
            hosts.append(hs)
    ALLOWED_HOSTS = tuple(hosts) or DEFAULT_ALLOWED_HOSTS


def load_config() -> dict:
    path = _config_path()
    default = {
        "version": 1,
        "home_url": DEFAULT_HOME_URL,
        "allowed_hosts": list(DEFAULT_ALLOWED_HOSTS),
        "update_repo": DEFAULT_UPDATE_REPO,
    }
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("home_url"):
            data.setdefault("update_repo", DEFAULT_UPDATE_REPO)
            _apply_config(data)
            return data
    except Exception:
        pass
    _atomic_write_json(path, default)
    _apply_config(default)
    return default


def save_config(home_url: str | None = None, update_repo: str | None = None) -> dict:
    cur = load_config()
    url = (home_url if home_url is not None else cur.get("home_url") or DEFAULT_HOME_URL).strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed_host = (urlparse(url).hostname or "").lower().rstrip(".")
    root = parsed_host[4:] if parsed_host.startswith("www.") else parsed_host
    hosts = [root] if root else list(DEFAULT_ALLOWED_HOSTS)
    repo = (update_repo if update_repo is not None else cur.get("update_repo") or DEFAULT_UPDATE_REPO).strip().strip("/")
    cfg = {"version": 1, "home_url": url, "allowed_hosts": hosts, "update_repo": repo}
    _atomic_write_json(_config_path(), cfg)
    _apply_config(cfg)
    return cfg


def _ssl_context() -> ssl.SSLContext:
    if certifi is not None:
        try:
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            pass
    return ssl.create_default_context()


_HTTP_SSL_CTX = _ssl_context()


def _log_error(msg: str) -> None:
    try:
        log_dir = _data_dir()
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "error.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) > 512 * 1024:
            os.replace(log_path, log_path + ".old")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {msg}\n")
    except Exception:
        pass


def _parse_version(tag: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(tag or ""))]
    return tuple(nums) if nums else (0,)


def _fetch_latest_github_release(repo: str) -> dict | None:
    clean = (repo or "").strip().strip("/")
    if "/" not in clean:
        return None
    api_url = f"https://api.github.com/repos/{clean}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "HydraStreamer-Updater"},
    )
    with urllib.request.urlopen(req, timeout=12, context=_HTTP_SSL_CTX) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tag = str(data.get("tag_name") or "").strip()
    exe_url = ""
    for asset in data.get("assets") or []:
        name = str(asset.get("name") or "").lower()
        if name.endswith(".exe"):
            exe_url = str(asset.get("browser_download_url") or "")
            break
    return {"tag": tag, "exe_url": exe_url, "html_url": str(data.get("html_url") or "")}


def _compile_blocklist() -> re.Pattern[str]:
    patterns = list(BLOCKED_PATTERNS)
    bpath = _blocklist_path()
    try:
        if not os.path.exists(bpath):
            os.makedirs(os.path.dirname(bpath), exist_ok=True)
            with open(bpath, "w", encoding="utf-8") as fh:
                fh.write("# Extra blocked URL/domain substrings (one per line, # for comments)\n")
        else:
            with open(bpath, "r", encoding="utf-8") as fh:
                for line in fh:
                    item = line.strip().lower()
                    if item and not item.startswith("#") and item not in patterns:
                        patterns.append(item)
    except Exception:
        pass
    return re.compile("|".join(re.escape(p) for p in patterns))


load_config()
_BLOCKED_RE = _compile_blocklist()

GUARD_JS = """
(function () {
    if (window.__hydraPopupGuard) { return; }
    window.__hydraPopupGuard = true;
    var report = function (what) {
        try {
            if (window.chrome && window.chrome.webview) {
                window.chrome.webview.postMessage("HYDRA_BLOCK_EVT:" + what);
            }
        } catch (e) {}
    };
    window.open = function (url) {
        report("popup:" + String(url || "about:blank"));
        return null;
    };
    var triggerPageNav = function (btn) {
        var dir = parseInt(btn.getAttribute("data-page-scroll"), 10) || 1;
        var inGrid = !!document.querySelector(".grid");
        if (!inGrid) {
            var secs = document.querySelectorAll(".section");
            var topOff = 128;
            if (dir > 0) {
                for (var i = 0; i < secs.length; i++) {
                    var r = secs[i].getBoundingClientRect();
                    if (r.top > topOff + 24) {
                        window.scrollBy({ top: r.top - topOff, behavior: "smooth" });
                        return;
                    }
                }
            } else {
                for (var j = secs.length - 1; j >= 0; j--) {
                    var r2 = secs[j].getBoundingClientRect();
                    if (r2.top < topOff - 24) {
                        window.scrollBy({ top: r2.top - topOff, behavior: "smooth" });
                        return;
                    }
                }
            }
        }
        window.scrollBy({ top: dir * 460, behavior: "smooth" });
    };

    document.addEventListener("click", function (ev) {
        var el = ev.target;
        while (el && el !== document) {
            if (el.tagName === "A" && el.target && el.target.toLowerCase() === "_blank") {
                ev.preventDefault();
                ev.stopPropagation();
                report("popup:" + (el.href || "about:blank"));
                return;
            }
            el = el.parentNode;
        }
    }, true);
    document.addEventListener("keydown", function (ev) {
        var cmd = null;
        if (ev.ctrlKey && ev.shiftKey && !ev.altKey && (ev.key === "X" || ev.key === "x")) {
            cmd = "sever";
        } else if (ev.altKey && !ev.ctrlKey && !ev.shiftKey && ev.key === "ArrowLeft") {
            cmd = "back";
        } else if (ev.altKey && !ev.ctrlKey && !ev.shiftKey && ev.key === "Home") {
            cmd = "home";
        } else if ((ev.ctrlKey && !ev.shiftKey && !ev.altKey && (ev.key === "r" || ev.key === "R")) || ev.key === "F5") {
            cmd = "reload";
        } else if (ev.key === "F11") {
            cmd = "fullscreen";
        } else if (ev.key === "Escape") {
            cmd = "escape";
        }
        if (cmd) {
            ev.preventDefault();
            ev.stopPropagation();
            try {
                if (window.chrome && window.chrome.webview) {
                    window.chrome.webview.postMessage("HYDRA_SHORTCUT:" + cmd);
                }
            } catch (e) {}
        }
    }, true);
    var isTransparentBg = function (bg) {
        if (!bg || bg === "transparent") { return true; }
        var m = bg.match(/rgba?\\(([^)]+)\\)/i);
        if (!m) { return false; }
        var parts = m[1].split(",");
        if (parts.length < 4) { return false; }
        return parseFloat(parts[3]) <= 0.05;
    };
    var PLAYER_UI_RE = /(jw-|vjs-|plyr|art-|dplayer|xgplayer|shaka|fluid_|video|player|control|seek|progress|volume|fullscreen)/i;
    var neutralizeIfAdOverlay = function (el) {
        if (!el || el.nodeType !== 1 || (el.dataset && el.dataset.hydraCleared)) { return false; }
        var tag = el.tagName;
        if (tag === "HTML" || tag === "BODY" || tag === "VIDEO" || tag === "CANVAS" ||
            tag === "BUTTON" || tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "SVG") {
            return false;
        }
        var cs = window.getComputedStyle(el);
        if (cs.pointerEvents === "none" || cs.display === "none") { return false; }
        if (cs.position !== "fixed" && cs.position !== "absolute") { return false; }
        if (el.offsetWidth < 100 || el.offsetHeight < 100) { return false; }
        if (tag === "IFRAME") {
            if (parseFloat(cs.opacity) <= 0.05 || cs.visibility === "hidden") {
                el.style.setProperty("pointer-events", "none", "important");
                if (el.dataset) { el.dataset.hydraCleared = "1"; }
                report("overlay:iframe");
                return true;
            }
            return false;
        }
        if (el.querySelector("video, button, input, select, textarea, svg, [role='button'], [role='slider']")) {
            return false;
        }
        var clsId = (typeof el.className === "string" ? el.className : "") + " " + (el.id || "");
        if (tag !== "A" && PLAYER_UI_RE.test(clsId)) { return false; }
        var isBlankLink = (tag === "A" && (el.target === "_blank" || !el.querySelector("img")));
        var isEmpty = (el.textContent || "").trim() === "";
        var isTransparent = parseFloat(cs.opacity) <= 0.05 || isTransparentBg(cs.backgroundColor);
        var z = parseInt(cs.zIndex, 10) || 0;
        if (isEmpty && isTransparent && (isBlankLink || z >= 1 || cs.position === "fixed")) {
            el.style.setProperty("pointer-events", "none", "important");
            if (el.dataset) { el.dataset.hydraCleared = "1"; }
            report("overlay:" + tag.toLowerCase());
            return true;
        }
        return false;
    };
    var clearAdOverlays = function () {
        try {
            if (!document.querySelector("video, iframe")) { return; }
            var nodes = document.querySelectorAll(
                "a[target='_blank'], ins, [style*='z-index'], [style*='position: fixed'], [style*='position:fixed'], [style*='position: absolute'], [style*='position:absolute'], [style*='opacity: 0'], [style*='opacity:0']"
            );
            for (var i = 0; i < nodes.length; i++) {
                neutralizeIfAdOverlay(nodes[i]);
            }
        } catch (e) {}
    };
    var lastPointCheck = 0;
    var clearOverlaysAtPoint = function (ev, force) {
        try {
            var now = Date.now();
            if (!force && now - lastPointCheck < 80) { return; }
            lastPointCheck = now;
            if (!document.querySelector("video, iframe")) { return; }
            var stack = document.elementsFromPoint(ev.clientX, ev.clientY);
            for (var i = 0; i < stack.length; i++) {
                var el = stack[i];
                if (el.tagName === "VIDEO" || el.tagName === "IFRAME" || el.tagName === "BODY") { break; }
                neutralizeIfAdOverlay(el);
            }
        } catch (e) {}
    };
    document.addEventListener("pointermove", function (ev) { clearOverlaysAtPoint(ev, false); }, true);
    document.addEventListener("pointerdown", function (ev) { clearOverlaysAtPoint(ev, true); }, true);
    document.addEventListener("DOMContentLoaded", clearAdOverlays, true);
    window.addEventListener("load", clearAdOverlays, true);
    document.addEventListener("play", clearAdOverlays, true);
    document.addEventListener("playing", clearAdOverlays, true);
    try {
        var mutTimer = null;
        var mo = new MutationObserver(function () {
            if (mutTimer) { return; }
            mutTimer = setTimeout(function () {
                mutTimer = null;
                clearAdOverlays();
            }, 150);
        });
        var startMo = function () {
            if (document.body) { mo.observe(document.body, { childList: true, subtree: true }); }
        };
        if (document.body) { startMo(); }
        else { document.addEventListener("DOMContentLoaded", startMo, { once: true }); }
    } catch (e) {}
    try {
        var lastProgKey = "";
        var emitProgressHint = function () {
            try {
                var u = String(location.href || "");
                var t = String(document.title || "");
                var m = (u + " " + t).match(/(?:season[\\s/_-]*(\\d+)[\\s/_-]*(?:episode|ep)[\\s/_-]*(\\d+)|\\bs(\\d{1,2})[\\s._-]*e(\\d{1,3})\\b)/i);
                var s = 0, e = 0, kind = "Movie";
                if (m) {
                    s = parseInt(m[1] || m[3], 10);
                    e = parseInt(m[2] || m[4], 10);
                    if (!s || !e || s > 99 || e > 999) { return; }
                    kind = "Show";
                } else {
                    if (!t || /^(?:hydrahd|watch\\s+movies|search|discover|connection severed)/i.test(t.trim())) { return; }
                    if (!/\\/(?:movie|watch|film)\\b/i.test(u) && !document.querySelector("video, iframe")) { return; }
                }
                var key = u + "|" + t + "|" + s + "|" + e;
                if (key === lastProgKey) { return; }
                lastProgKey = key;
                if (window.chrome && window.chrome.webview) {
                    window.chrome.webview.postMessage("HYDRA_PROGRESS_HINT:" + JSON.stringify({ title: t, season: s, episode: e, url: u, type: kind }));
                }
            } catch (err) {}
        };
        window.addEventListener("load", emitProgressHint, true);
        window.addEventListener("hashchange", emitProgressHint, true);
        window.addEventListener("popstate", emitProgressHint, true);
        document.addEventListener("play", emitProgressHint, true);
    } catch (e) {}
})();
"""

OFFLINE_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Connection Severed</title>
<style>
    html, body { margin: 0; height: 100%; background: #000; color: #e8e8ee;
        font-family: "Segoe UI", system-ui, sans-serif; overflow: hidden; }
    .sever-bg { position: fixed; inset: 0;
        background: radial-gradient(circle at 50% 42%, rgba(179, 38, 30, 0.14) 0%, #08090b 58%); }
    .sever-bg.hidden { display: none; }
    .wrap { height: 100%; display: flex; flex-direction: column; align-items: center;
        justify-content: center; gap: 18px; text-align: center; padding: 24px; box-sizing: border-box; }
    .badge { font-size: 11px; font-weight: 600; letter-spacing: .22em; text-transform: uppercase;
        color: #ff6b6b; border: 1px solid rgba(255, 92, 92, 0.35); background: rgba(179, 38, 30, 0.14);
        padding: 6px 14px; border-radius: 999px; }
    h1 { margin: 0; font-size: 44px; font-weight: 700; letter-spacing: -.025em; }
    p { margin: 0; color: #9aa0ab; font-size: 15px; line-height: 1.65; max-width: 540px; }
    .reason { color: #d8dbe2; font-family: Consolas, monospace; font-size: 13px;
        background: #101319; border: 1px solid #222732; border-radius: 10px;
        padding: 9px 16px; }
    .btn { margin-top: 6px; background: #b3261e; color: #fff; border: 1px solid #ff6b6b;
        border-radius: 8px; padding: 10px 22px; font-size: 14px; font-weight: 600;
        cursor: pointer; }
    .btn:hover { background: #cf3128; }
    .btn:active { background: #961e18; }
    .hint { font-size: 13px; color: #6e7582; }
    kbd { background: #141820; border: 1px solid #282e3a; border-radius: 4px;
        padding: 2px 6px; font-family: Consolas, monospace; font-size: 12px; color: #cfd2da; }

    /* Netflix-style idle showcase */
    #showcase { position: fixed; inset: 0; z-index: 30; background: #000; display: none; }
    #showcase.active { display: block; pointer-events: auto; cursor: none; }
    #blackCurtain { position: fixed; inset: 0; z-index: 35; background: #000; opacity: 0;
        pointer-events: none; transition: opacity .55s ease; display: none; }
    #showcase.active ~ #blackCurtain, #blackCurtain.fading { display: block; }
    #blackCurtain.on { opacity: 1; }
    .sc-img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover;
        filter: brightness(0.76) contrast(1.06); }
    .sc-shadow { position: absolute; inset: 0;
        background: linear-gradient(to top, rgba(4, 5, 8, 0.98) 0%, rgba(4, 5, 8, 0.82) 34%, rgba(4, 5, 8, 0.28) 64%, rgba(4, 5, 8, 0.45) 100%); }
    .sc-top { position: absolute; top: 24px; left: 32px; display: flex; align-items: center; gap: 10px;
        font-size: 11.5px; letter-spacing: .16em; text-transform: uppercase; color: rgba(255,255,255,0.72);
        background: rgba(10, 12, 16, 0.65); border: 1px solid rgba(255,255,255,0.12);
        padding: 6px 12px; border-radius: 999px; }
    .sc-dot { width: 7px; height: 7px; border-radius: 50%; background: #ff5c5c; }
    .sc-info { position: absolute; left: 48px; right: 48px; bottom: 44px; max-width: 780px; }
    .sc-title { margin: 0 0 10px; font-size: 40px; font-weight: 800; letter-spacing: -.025em;
        line-height: 1.1; color: #fff; text-shadow: 0 4px 22px rgba(0,0,0,0.85); }
    .sc-meta { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; font-size: 13px; }
    .sc-pill { background: rgba(20, 24, 34, 0.85); border: 1px solid rgba(255,255,255,0.14);
        border-radius: 6px; padding: 3px 9px; font-weight: 600; color: #d8dee9; }
    .sc-desc { margin: 0; font-size: 15px; line-height: 1.58; color: #cfd6e4; max-width: 680px;
        display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
    .sc-wake { margin-top: 14px; font-size: 12px; color: rgba(255,255,255,0.45); letter-spacing: .04em; }
</style></head>
<body>
<div class="sever-bg" id="severScreen">
    <div class="wrap">
        <div class="badge">off the record</div>
        <h1>Connection Severed</h1>
        <div class="reason">__REASON__ &middot; __STAMP__</div>
        <p>All outbound traffic is blocked at the request interceptor, the media
           pipeline has been stopped, and this session runs InPrivate with a temporary profile.</p>
        <button class="btn" onclick="window.chrome && window.chrome.webview && window.chrome.webview.postMessage('HYDRA_SHORTCUT:restore')">Restore Connection</button>
        <div class="hint">or press <kbd>Ctrl+Shift+X</kbd></div>
    </div>
</div>
<div id="showcase">
    <img class="sc-img" id="scImg" alt="">
    <div class="sc-shadow"></div>
    <div class="sc-top"><span class="sc-dot"></span><span>Severed &middot; Idle Showcase</span></div>
    <div class="sc-info">
        <h2 class="sc-title" id="scTitle"></h2>
        <div class="sc-meta" id="scMeta"></div>
        <p class="sc-desc" id="scDesc"></p>
        <div class="sc-wake">Move mouse or press any key to wake &amp; reconnect</div>
    </div>
</div>
<div id="blackCurtain"></div>
<script>
(function () {
    var SLIDES = __SLIDES__;
    var sc = document.getElementById("showcase");
    var curtain = document.getElementById("blackCurtain");
    var severScreen = document.getElementById("severScreen");
    if (!SLIDES || !SLIDES.length) { return; }
    curtain.classList.add("fading", "on");
    severScreen.classList.add("hidden");

    var idx = 0;
    var awake = false;
    var slideTimer = null;
    var fadeTimer = null;
    var lastX = null, lastY = null;

    var esc = function (s) {
        return String(s || "").replace(/[&<>"']/g, function (c) {
            return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];
        });
    };

    var IMDB_SVG = '<svg width="24" height="12" viewBox="0 0 28 14" style="vertical-align:-1.5px;flex-shrink:0"><rect width="28" height="14" rx="2.5" fill="#f5c518"/><text x="14" y="10.2" text-anchor="middle" font-family="Arial,sans-serif" font-weight="900" font-size="8.5" fill="#000">IMDb</text></svg>';

    // 16x24 edge-energy + upper-half bias focal finder (picks A -> B story pan)
    var probeCanvas = document.createElement("canvas");
    probeCanvas.width = 16;
    probeCanvas.height = 24;
    var probeCtx = probeCanvas.getContext("2d", { willReadFrequently: true });
    var activeAnim = null;

    var pickSmartFocals = function (img) {
        var W = 16, H = 24;
        try {
            probeCtx.drawImage(img, 0, 0, W, H);
            var d = probeCtx.getImageData(0, 0, W, H).data;
            var lum = new Float32Array(W * H);
            for (var i = 0; i < W * H; i++) {
                var o = i * 4;
                lum[i] = 0.299 * d[o] + 0.587 * d[o + 1] + 0.114 * d[o + 2];
            }
            var cells = [];
            for (var y = 1; y < H - 1; y++) {
                var bias = y < 14 ? 1.35 : (y > 19 ? 0.45 : 0.95);
                for (var x = 1; x < W - 1; x++) {
                    var idx = y * W + x;
                    var gx = Math.abs(lum[idx + 1] - lum[idx - 1]);
                    var gy = Math.abs(lum[idx + W] - lum[idx - W]);
                    cells.push({ x: x, y: y, score: (gx + gy) * bias });
                }
            }
            cells.sort(function (a, b) { return b.score - a.score; });
            var ptA = cells[0];
            var ptB = cells[Math.min(cells.length - 1, 8)];
            for (var k = 1; k < cells.length; k++) {
                var dx = cells[k].x - ptA.x;
                var dy = cells[k].y - ptA.y;
                if (dx * dx + dy * dy >= 25) { ptB = cells[k]; break; }
            }
            return {
                a: Math.round((ptA.x / (W - 1)) * 100) + "% " + Math.round((ptA.y / (H - 1)) * 100) + "%",
                b: Math.round((ptB.x / (W - 1)) * 100) + "% " + Math.round((ptB.y / (H - 1)) * 100) + "%"
            };
        } catch (e) {
            return { a: "50% 28%", b: "50% 62%" };
        }
    };

    var showSlide = function () {
        if (awake) { return; }
        var item = SLIDES[idx % SLIDES.length];
        idx += 1;
        var img = document.getElementById("scImg");
        if (activeAnim) { activeAnim.cancel(); activeAnim = null; }
        img.onload = function () {
            if (awake) { return; }
            var foc = pickSmartFocals(img);
            var zoomIn = Math.random() < 0.5;
            var s0 = zoomIn ? "scale(1.09)" : "scale(1.20)";
            var s1 = zoomIn ? "scale(1.20)" : "scale(1.09)";
            activeAnim = img.animate(
                [
                    { objectPosition: foc.a, transform: s0 },
                    { objectPosition: foc.b, transform: s1 }
                ],
                { duration: 9400, easing: "linear", fill: "forwards" }
            );
        };
        img.src = item.dataUri;

        document.getElementById("scTitle").textContent = item.title;
        var scoreHtml = item.score ? '<span class="sc-pill" style="display:inline-flex;align-items:center;gap:5px">' + IMDB_SVG + '<span>' + item.score + '</span></span>' : '';
        var yearHtml = item.year ? '<span class="sc-pill">' + esc(item.year) + '</span>' : '';
        document.getElementById("scMeta").innerHTML =
            '<span class="sc-pill" style="color:' + esc(item.accent) + '">#' + item.rank + ' ' + esc(item.platform) + '</span>' +
            '<span class="sc-pill">' + esc(item.type) + '</span>' + yearHtml + scoreHtml;
        document.getElementById("scDesc").textContent = item.desc || "";

        sc.classList.add("active");
        requestAnimationFrame(function () {
            requestAnimationFrame(function () {
                if (!awake) { curtain.classList.remove("on"); }
            });
        });

        slideTimer = setTimeout(function () {
            if (awake) { return; }
            curtain.classList.add("fading", "on");
            fadeTimer = setTimeout(showSlide, 600);
        }, 8200);
    };

    var wakeUp = function () {
        if (awake) { return; }
        awake = true;
        if (slideTimer) { clearTimeout(slideTimer); }
        if (fadeTimer) { clearTimeout(fadeTimer); }
        curtain.classList.add("fading", "on");
        setTimeout(function () {
            if (activeAnim) { activeAnim.cancel(); activeAnim = null; }
            sc.classList.remove("active");
            severScreen.classList.remove("hidden");
            if (window.chrome && window.chrome.webview) {
                window.chrome.webview.postMessage("HYDRA_SHOWCASE_WAKE");
            }
            requestAnimationFrame(function () {
                requestAnimationFrame(function () {
                    curtain.classList.remove("on");
                    setTimeout(function () { curtain.classList.remove("fading"); }, 600);
                });
            });
        }, 560);
    };

    // Delay armed listeners slightly so the click that triggered Sever doesn't immediately wake it.
    setTimeout(function () {
        window.addEventListener("mousedown", wakeUp, true);
        window.addEventListener("keydown", wakeUp, true);
        window.addEventListener("touchstart", wakeUp, true);
        window.addEventListener("mousemove", function (ev) {
            if (lastX === null) { lastX = ev.clientX; lastY = ev.clientY; return; }
            if (Math.abs(ev.clientX - lastX) + Math.abs(ev.clientY - lastY) > 14) {
                wakeUp();
            }
        }, true);
    }, 650);

    window.__pushIdleSlides = function (more) {
        if (!more || !more.length) { return; }
        for (var i = 0; i < more.length; i++) { SLIDES.push(more[i]); }
    };

    showSlide();
})();
</script></body></html>
"""

_STREAMING_PACKAGES = ["nfx", "amp", "hlu", "mxx", "dnp", "atp"]

DISCOVER_PLATFORMS = (
    ("all", "JustWatch Popular", "#fbc500"),
    ("nfx", "Netflix", "#e50914"),
    ("amp", "Prime Video", "#00a8e1"),
    ("hlu", "Hulu", "#1ce783"),
    ("mxx", "Max", "#3b82f6"),
    ("dnp", "Disney+", "#38bdf8"),
    ("atp", "Apple TV+", "#e5e7eb"),
    ("kdrama", "Top IMDb K-Drama", "#f472b6"),
    ("animation", "Streaming Animation", "#a855f7"),
)

_DISCOVER_CHART_QUERIES = {
    "all": ({}, "POPULAR"),
    "kdrama": ({"genres": ["drm"], "productionCountries": ["KR"], "packages": _STREAMING_PACKAGES}, "IMDB_SCORE"),
    "animation": ({"genres": ["ani"], "packages": _STREAMING_PACKAGES}, "POPULAR"),
}

_JUSTWATCH_QUERY = """query GetPopularTitles($country: Country!, $language: Language!, $first: Int!, $after: String, $popularTitlesFilter: TitleFilter, $popularTitlesSortBy: PopularTitlesSorting!) {
  popularTitles(country: $country, filter: $popularTitlesFilter, first: $first, after: $after, sortBy: $popularTitlesSortBy) {
    pageInfo {
      endCursor
      hasNextPage
    }
    edges {
      node {
        objectType
        content(country: $country, language: $language) {
          title
          originalReleaseYear
          posterUrl
          shortDescription
          scoring { imdbScore }
        }
      }
    }
  }
}"""


def _fetch_platform_chart(
    pkg: str, name: str, accent: str, after: str | None = None, start_rank: int = 1, count: int = 16
) -> dict:
    chart_filter, sort_by = _DISCOVER_CHART_QUERIES.get(pkg, ({"packages": [pkg]}, "POPULAR"))
    variables: dict = {
        "country": "US",
        "language": "en",
        "first": count,
        "popularTitlesSortBy": sort_by,
        "popularTitlesFilter": chart_filter,
    }
    if after:
        variables["after"] = after
    payload = {
        "operationName": "GetPopularTitles",
        "variables": variables,
        "query": _JUSTWATCH_QUERY,
    }
    req = urllib.request.Request(
        "https://apis.justwatch.com/graphql",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://www.justwatch.com",
            "Referer": "https://www.justwatch.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
    )
    items = []
    end_cursor = None
    has_next = False
    last_err = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15, context=_HTTP_SSL_CTX) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            conn = data.get("data", {}).get("popularTitles") or {}
            page_info = conn.get("pageInfo") or {}
            end_cursor = page_info.get("endCursor")
            has_next = bool(page_info.get("hasNextPage") and end_cursor)
            edges = conn.get("edges", [])
            for idx, edge in enumerate(edges, start=start_rank):
                node = edge.get("node") or {}
                content = node.get("content") or {}
                title = content.get("title") or ""
                if not title:
                    continue
                poster_raw = content.get("posterUrl") or ""
                poster = ""
                if poster_raw:
                    poster = "https://images.justwatch.com" + poster_raw.replace("{profile}", "s166").replace("{format}", "webp")
                score = (content.get("scoring") or {}).get("imdbScore")
                items.append({
                    "rank": idx,
                    "title": title,
                    "year": content.get("originalReleaseYear") or "",
                    "type": "Movie" if node.get("objectType") == "MOVIE" else "Show",
                    "score": round(float(score), 1) if score else None,
                    "poster": poster,
                    "desc": (content.get("shortDescription") or "").strip(),
                    "platform": name,
                    "pkg": pkg,
                    "accent": accent,
                })
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(0.4)
    if last_err is not None:
        _log_error(f"JustWatch fetch failed ({pkg}): {last_err}")
    return {
        "pkg": pkg,
        "name": name,
        "accent": accent,
        "items": items,
        "endCursor": end_cursor,
        "hasNext": has_next,
    }


_PROFILE_COLORS = ("#38bdf8", "#f43f5e", "#2ee58a", "#a855f7", "#fbc500", "#fb923c", "#22d3ee", "#f59e0b")
_PROFILE_AVATARS = ("cinema", "astro", "fox", "cat", "bot", "dragon", "ghost", "crown")


def _profiles_path() -> str:
    return os.path.join(_data_dir(), "profiles.json")


def load_profiles_data() -> dict:
    path = _profiles_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("profiles"), dict) and data["profiles"]:
            data.setdefault("version", 1)
            profs = data["profiles"]
            if "Default" in profs and "Guest" not in profs:
                profs["Guest"] = profs.pop("Default")
                if data.get("active") == "Default":
                    data["active"] = "Guest"
            if "Guest" not in profs:
                profs["Guest"] = {"color": "#64748b", "avatar": "guest", "favorites": []}
            profs["Guest"]["color"] = "#64748b"
            profs["Guest"]["avatar"] = "guest"
            for idx, (pname, p) in enumerate(profs.items()):
                raw_prog = p.get("progress")
                clean_prog: dict = {}
                if isinstance(raw_prog, dict):
                    for k, v in raw_prog.items():
                        if not isinstance(v, dict):
                            continue
                        nk = _norm_show_key(v.get("title") or k)
                        if not nk:
                            continue
                        prev_v = clean_prog.get(nk)
                        if not prev_v or (v.get("updatedAt") or 0) >= (prev_v.get("updatedAt") or 0):
                            merged = dict(v)
                            if prev_v and not merged.get("poster"):
                                merged["poster"] = prev_v.get("poster") or ""
                            if prev_v and not merged.get("url"):
                                merged["url"] = prev_v.get("url") or ""
                            clean_prog[nk] = merged
                p["progress"] = clean_prog
                if pname != "Guest" and not p.get("avatar"):
                    p["avatar"] = _PROFILE_AVATARS[idx % len(_PROFILE_AVATARS)]
            active = data.get("active")
            if active not in profs:
                active = "Guest"
            data["active"] = active
            return data
    except Exception:
        pass
    return {
        "version": 1,
        "active": "Guest",
        "profiles": {"Guest": {"color": "#64748b", "avatar": "guest", "favorites": [], "progress": {}}},
    }


_PROG_SE_RE = re.compile(
    r"(?:season[\s/_-]*(\d+)[\s/_-]*(?:episode|ep)[\s/_-]*(\d+)|\bs(\d{1,2})[\s._-]*e(\d{1,3})\b|[\?&](?:s|season)=(\d+)&(?:e|ep|episode)=(\d+))",
    re.IGNORECASE,
)


def _clean_show_title(raw: str) -> str:
    s = re.sub(r"^(?:watch|stream)\s+", "", (raw or "").strip(), flags=re.IGNORECASE)
    s = re.sub(r"\s*[-|•]\s*(?:hydrahd|watch\s+free|online\s+free|full\s+hd|hd).*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*(?:[-–|]\s*)?(?:season\s*\d+.*|s\d{1,2}\s*e\d{1,3}.*|episode\s*\d+.*)$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", s)
    return s.strip(" -–|:")


def _norm_show_key(raw: str) -> str:
    cleaned = _clean_show_title(raw).lower()
    return re.sub(r"[^a-z0-9]+", " ", cleaned).strip()


def _extract_progress_from_page(url_str: str, doc_title: str) -> tuple[str, int, int, str] | None:
    title = _clean_show_title(doc_title)
    if not title or title.lower().startswith(("hydrahd", "connection severed", "discover", "search", "watch movies")):
        return None
    m = _PROG_SE_RE.search(url_str or "") or _PROG_SE_RE.search(doc_title or "")
    if m:
        season = int(m.group(1) or m.group(3) or m.group(5) or 0)
        episode = int(m.group(2) or m.group(4) or m.group(6) or 0)
        if 0 < season <= 99 and 0 < episode <= 999:
            return title, season, episode, "Show"
    if re.search(r"/(?:movie|watch|film)\b", url_str or "", re.IGNORECASE):
        return title, 0, 0, "Movie"
    return None


def save_profiles_data(data: dict) -> None:
    data.setdefault("version", 1)
    _atomic_write_json(_profiles_path(), data)


DISCOVER_CACHE_TTL_SEC = 6 * 3600


def _discover_cache_path() -> str:
    return os.path.join(_data_dir(), "discover_cache.json")


def load_discover_cache(allow_stale: bool = False) -> list[dict] | None:
    try:
        with open(_discover_cache_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return None
        ts = float(raw.get("ts") or 0.0)
        sections = raw.get("sections")
        if not isinstance(sections, list) or not any(s.get("items") for s in sections):
            return None
        if not allow_stale and (time.time() - ts) > DISCOVER_CACHE_TTL_SEC:
            return None
        return sections
    except Exception:
        return None


def save_discover_cache(sections: list[dict]) -> None:
    if sections and any(s.get("items") for s in sections):
        _atomic_write_json(_discover_cache_path(), {"ts": time.time(), "sections": sections})


def fetch_discover_catalog(force_refresh: bool = False) -> list[dict]:
    """Fetch top charts across major streaming services in parallel, with 6h disk cache & fallback."""
    if not force_refresh:
        cached = load_discover_cache(allow_stale=False)
        if cached:
            return cached
    results_by_pkg: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            pool.submit(_fetch_platform_chart, pkg, name, accent): pkg
            for pkg, name, accent in DISCOVER_PLATFORMS
        }
        for fut in as_completed(futs):
            res = fut.result()
            results_by_pkg[res["pkg"]] = res
    sections = [results_by_pkg[pkg] for pkg, _, _ in DISCOVER_PLATFORMS if pkg in results_by_pkg]
    if any(s.get("items") for s in sections):
        save_discover_cache(sections)
        return sections
    return load_discover_cache(allow_stale=True) or sections


DISCOVER_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Discover - What to Watch</title>
<style>
    :root { --bg: #08090b; --panel: #11141c; --card: #141822; --border: #232936; --text: #eef1f7; --muted: #8b94a6; }
    * { box-sizing: border-box; }
    html, body { margin: 0; min-height: 100%; background: var(--bg); color: var(--text);
        font-family: "Segoe UI", system-ui, sans-serif; -webkit-font-smoothing: antialiased; }
    body { background: radial-gradient(ellipse at 50% 0%, rgba(46, 229, 138, 0.06) 0%, #08090b 50%); }
    .topbar { position: sticky; top: 0; z-index: 20;
        background: rgba(10, 12, 17, 0.96); border-bottom: 1px solid var(--border);
        padding: 12px 26px 10px; display: flex; flex-direction: column; gap: 10px; }
    .tb-top { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; }
    .brand { display: flex; align-items: center; gap: 14px; }
    .brand h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -.01em; }
    .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .pills { display: flex; flex-wrap: nowrap; gap: 6px; overflow-x: auto; scrollbar-width: none; padding-bottom: 1px; }
    .pills::-webkit-scrollbar { display: none; }
    .seg { display: inline-flex; background: #0d1017; border: 1px solid var(--border); border-radius: 999px; padding: 2px; gap: 2px; }
    .seg .pill { border: none; background: transparent; padding: 9px 16px; font-size: 13.5px; }
    .seg .pill.active { background: #212a3b; box-shadow: none; }
    .pill { background: #141822; color: #b5bdd0; border: 1px solid var(--border); border-radius: 999px;
        padding: 9px 15px; font-size: 13.5px; font-weight: 600; cursor: pointer; transition: all .14s ease;
        display: inline-flex; align-items: center; gap: 7px; white-space: nowrap; flex-shrink: 0; }
    .pill:hover { background: #1c2230; color: #fff; border-color: #364156; }
    .pill.active { background: #212a3b; color: #fff; border-color: #4a5a78; box-shadow: 0 0 0 1px rgba(255,255,255,0.06) inset; }
    .search { background: #0d1017; color: var(--text); border: 1px solid var(--border); border-radius: 999px;
        padding: 10px 16px; font-size: 14px; width: 230px; outline: none; transition: border-color .15s; }
    .search:focus { border-color: #4b5d7d; }
    .main { padding: 22px 28px 44px; max-width: 1600px; margin: 0 auto; }
    .section { margin-bottom: 26px; content-visibility: auto; contain-intrinsic-size: auto 370px;
        border-radius: 18px; padding: 18px 20px 14px;
        background: linear-gradient(135deg,
            color-mix(in srgb, var(--row-accent, #3b82f6) 11%, #0d1017) 0%,
            color-mix(in srgb, var(--row-accent, #3b82f6) 4%, #0a0c11) 55%,
            rgba(11, 14, 20, 0.94) 100%);
        border: 1px solid color-mix(in srgb, var(--row-accent, #3b82f6) 24%, #202634);
        border-left: 4px solid color-mix(in srgb, var(--row-accent, #3b82f6) 85%, #ffffff); }
    .sec-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
    .sec-title { display: flex; align-items: center; gap: 10px; font-size: 18px; font-weight: 700; }
    .sec-title svg { width: 24px; height: 24px; flex-shrink: 0; }
    .dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; }
    .see-all { background: #141822; border: 1px solid var(--border); color: #cfd5e2; font-size: 13.5px; font-weight: 600;
        cursor: pointer; padding: 8px 16px; border-radius: 999px; transition: all .14s; }
    .see-all:hover { color: #fff; background: #1d2434; border-color: var(--row-accent, #4b5d7d); }
    .row-wrap { position: relative; }
    .row { display: flex; gap: 14px; overflow-x: auto; padding: 10px 6px 16px;
        scrollbar-width: thin; scrollbar-color: color-mix(in srgb, var(--row-accent, #3b82f6) 45%, #2a3140) transparent; }
    .row::-webkit-scrollbar { height: 7px; }
    .row::-webkit-scrollbar-thumb { background: color-mix(in srgb, var(--row-accent, #3b82f6) 45%, #2a3140); border-radius: 999px; }
    .row-nav { position: absolute; top: 10px; bottom: 16px; z-index: 15; width: 48px; overflow: hidden; isolation: isolate;
        border-radius: 11px; border: 1px solid rgba(255,255,255,0.18); background: rgba(10, 12, 18, 0.86);
        color: #eef1f7; font-size: 26px; font-weight: 700; cursor: pointer; opacity: 0.72;
        transition: opacity .15s ease, border-color .15s ease; display: flex; align-items: center; justify-content: center; }
    .row-wrap:hover .row-nav { opacity: 1; }
    .row-nav:hover { border-color: rgba(148, 163, 184, 0.55); opacity: 1; }
    .row-nav.prev { left: 4px; }
    .row-nav.next { right: 4px; }
    .page-nav { position: fixed; left: 50%; transform: translateX(-50%); z-index: 35; overflow: hidden; isolation: isolate;
        width: 190px; height: 42px; border-radius: 999px;
        border: 1px solid #323c52; background: rgba(14, 18, 27, 0.90); color: #eef2fa; font-size: 18px; font-weight: 800;
        cursor: pointer; display: flex; align-items: center; justify-content: center; box-shadow: 0 8px 24px rgba(0,0,0,0.55);
        transition: border-color .14s, transform .12s, background .14s; }
    .page-nav.up { top: 118px; }
    .page-nav.down { bottom: 14px; }
    .page-nav:hover { background: #1d2537; border-color: #5b729c; color: #fff; }
    .page-nav:active { transform: translateX(-50%) scale(0.96); }
    .page-nav::before { content: ""; position: absolute; inset: 0; width: 0%;
        background: linear-gradient(90deg, rgba(59, 130, 246, 0.38) 0%, rgba(96, 165, 250, 0.58) 100%);
        z-index: -1; transition: width 0s; pointer-events: none; }
    .page-nav.filling::before { width: 100%; transition: width .65s linear; }
    .more-card { position: relative; overflow: hidden; isolation: isolate; flex: 0 0 132px; min-height: 243px;
        background: #10141d; border: 1px dashed #2e3748; border-radius: 12px; display: flex; flex-direction: column;
        align-items: center; justify-content: center; gap: 8px; color: #b5bdd0; font-size: 13px; font-weight: 600;
        cursor: pointer; transition: border-color .15s, background .15s, color .15s, transform .15s; }
    .more-card:hover { border-color: #5b6d8f; background: #161c28; color: #fff; transform: translateY(-4px); }
    .more-card.busy { opacity: 0.6; pointer-events: none; }
    .grid-more-wrap { text-align: center; margin-top: 22px; }
    .grid-more-wrap [data-more] { position: relative; overflow: hidden; isolation: isolate; }
    .row-nav::before, .more-card::before, .grid-more-wrap [data-more]::before { content: ""; position: absolute; inset: 0;
        width: 0%; background: linear-gradient(90deg, rgba(59, 130, 246, 0.35) 0%, rgba(96, 165, 250, 0.55) 100%);
        z-index: -1; transition: width 0s; }
    .row-nav.filling::before, .more-card.filling::before, .grid-more-wrap [data-more].filling::before {
        width: 100%; transition: width .85s linear; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 18px; padding: 6px 0; }
    .card { position: relative; flex: 0 0 162px; background: var(--card); border: 1px solid var(--border);
        border-radius: 12px; overflow: hidden; cursor: pointer; contain: layout style;
        transition: transform .14s cubic-bezier(.2,.8,.2,1); }
    .grid .card { flex: unset; }
    .card:hover { transform: translateY(-6px) scale(1.045); z-index: 10; border-color: var(--accent, #5b6d8f);
        box-shadow: 0 0 0 1px var(--accent, #5b6d8f),
                    0 0 22px color-mix(in srgb, var(--accent, #5b6d8f) 45%, transparent),
                    0 18px 36px rgba(0,0,0,0.68); }
    .poster-wrap { position: relative; width: 100%; aspect-ratio: 2 / 3; background: #0e1118; overflow: hidden; }
    .poster-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .poster-fallback { width: 100%; height: 100%; display: flex; align-items: center; justify-content: center; padding: 14px;
        text-align: center; font-size: 16px; font-weight: 800; color: #e2e8f0;
        background: linear-gradient(145deg, color-mix(in srgb, var(--accent, #38bdf8) 28%, #101521), #0b0e16); }
    .rank { position: absolute; top: 8px; left: 8px; background: rgba(8, 10, 14, 0.88);
        color: #fff; font-size: 11px; font-weight: 800; padding: 3px 7px; border-radius: 6px; border: 1px solid rgba(255,255,255,0.12); }
    .score { position: absolute; top: 8px; right: 8px; background: rgba(8, 10, 14, 0.88);
        color: #fbbf24; font-size: 11px; font-weight: 700; padding: 3px 7px; border-radius: 6px; border: 1px solid rgba(251,191,36,0.25); }
    .watch-ov { position: absolute; inset: 0; background: linear-gradient(to top, rgba(8,9,11,0.92) 0%, rgba(8,9,11,0.2) 55%, transparent 100%);
        opacity: 0; display: flex; align-items: flex-end; justify-content: center; padding: 11px; transition: opacity .15s ease; }
    .card:hover .watch-ov { opacity: 1; }
    .watch-btn { position: relative; overflow: hidden; isolation: isolate; background: #9f1239; color: #fff;
        font-size: 12px; font-weight: 700; padding: 7px 12px; border-radius: 8px; width: 100%;
        text-align: center; box-shadow: 0 4px 14px rgba(225, 29, 72, 0.45); }
    .watch-btn::before, .ds-watch::before { content: ""; position: absolute; inset: 0; width: 0%;
        background: linear-gradient(90deg, #e11d48 0%, #fb7185 100%); z-index: -1; transition: width 0s; }
    .watch-btn.filling::before, .ds-watch.filling::before { width: 100%; transition: width 3s linear; }
    .detail-sidebar { position: fixed; top: 82px; right: 22px; width: 330px; max-height: calc(100vh - 106px);
        z-index: 40; background: rgba(15, 19, 27, 0.96); border: 1px solid #2d3546; border-radius: 16px;
        box-shadow: 0 24px 56px rgba(0, 0, 0, 0.72); padding: 18px; display: flex; flex-direction: column; gap: 13px;
        opacity: 0; pointer-events: none; transform: translateY(8px) scale(0.98);
        transition: opacity .18s ease, transform .18s cubic-bezier(.2,.8,.2,1); overflow-y: auto; }
    .detail-sidebar.left { right: auto; left: 22px; }
    .detail-sidebar.open { opacity: 1; pointer-events: auto; transform: translateY(0) scale(1); }
    .ds-top { display: flex; gap: 14px; align-items: flex-start; }
    .ds-poster { width: 88px; aspect-ratio: 2 / 3; border-radius: 9px; object-fit: cover; background: #0b0e14;
        border: 1px solid #283040; flex-shrink: 0; }
    .ds-head { flex: 1; min-width: 0; }
    .ds-title { margin: 0 0 6px; font-size: 16px; font-weight: 700; line-height: 1.25; color: #f4f6fb; }
    .ds-badges { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 11.5px; color: #b5bdd0; }
    .ds-pill { background: #1a202c; border: 1px solid #2c3547; border-radius: 6px; padding: 2px 7px; font-weight: 600;
        display: inline-flex; align-items: center; gap: 4px; }
    .ds-desc { font-size: 13px; line-height: 1.55; color: #cfd5e2; margin: 0; }
    .pill, .see-all, .fav-btn, .ds-fav, .prof-btn, .po-btn, .po-av-opt { position: relative; overflow: hidden; isolation: isolate; }
    .pill::before, .see-all::before, .fav-btn::before, .ds-fav::before, .prof-btn::before,
    .po-btn::before, .po-card::before, .po-av-opt::before, .po-del::before {
        content: ""; position: absolute; inset: 0; width: 0%;
        background: linear-gradient(90deg, rgba(59, 130, 246, 0.35) 0%, rgba(96, 165, 250, 0.55) 100%);
        z-index: -1; transition: width 0s; pointer-events: none;
    }
    .po-card::before, .po-av-opt::before { z-index: 3; border-radius: 16px; }
    .fav-btn::before, .ds-fav::before, .po-del::before {
        background: linear-gradient(90deg, rgba(225, 29, 72, 0.42) 0%, rgba(251, 113, 133, 0.62) 100%);
    }
    .pill.filling::before, .see-all.filling::before, .fav-btn.filling::before, .ds-fav.filling::before,
    .prof-btn.filling::before, .po-btn.filling::before, .po-card.filling::before,
    .po-av-opt.filling::before, .po-del.filling::before { width: 100%; transition: width .8s linear; }
    .ds-watch { position: relative; overflow: hidden; isolation: isolate; background: #e11d48; color: #fff; border: none; border-radius: 10px;
        padding: 13px 16px; font-size: 14.5px; font-weight: 700; cursor: pointer; width: 100%; transition: background .14s; }
    .ds-watch:hover { background: #f43f5e; }
    .meta { padding: 10px 10px 11px; }
    .title { font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-bottom: 4px; }
    .sub { font-size: 11.5px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; }
    .sub-right { display: inline-flex; align-items: center; gap: 6px; }
    .type-ico { display: inline-flex; align-items: center; gap: 4px; opacity: 0.92; }
    .fav-btn { background: rgba(20, 24, 34, 0.88); border: 1px solid var(--border); width: 34px; height: 34px;
        padding: 0; margin: -4px 0; cursor: pointer; color: #94a3b8;
        display: inline-flex; align-items: center; justify-content: center; border-radius: 8px;
        opacity: 0; transition: opacity .12s, color .12s, transform .12s, border-color .12s; }
    .card:hover .fav-btn, .fav-btn.on { opacity: 1; }
    .fav-btn:hover { transform: scale(1.1); color: #fb7185; border-color: #f43f5e; }
    .fav-btn.on { color: #f43f5e; border-color: rgba(244, 63, 94, 0.55); }
    .ds-actions { display: flex; gap: 10px; align-items: stretch; }
    .ds-fav { background: #1a202c; border: 1px solid #2c3547; color: #cbd5e1; border-radius: 10px;
        min-width: 54px; padding: 0 18px;
        cursor: pointer; display: inline-flex; align-items: center; justify-content: center; transition: all .14s; }
    .ds-fav:hover { border-color: #f43f5e; color: #fb7185; }
    .ds-fav.on { background: rgba(244, 63, 94, 0.16); border-color: #f43f5e; color: #f43f5e; }
    .ep-badge { position: absolute; left: 8px; bottom: 8px; z-index: 4; background: rgba(14, 116, 144, 0.92);
        color: #e0f2fe; border: 1px solid rgba(56, 189, 248, 0.55); border-radius: 7px; padding: 3px 8px;
        font-size: 11px; font-weight: 800; letter-spacing: .02em; }
    .ds-prog { background: #0d111a; border: 1px solid #263044; border-radius: 11px; padding: 10px 12px;
        display: flex; flex-direction: column; gap: 8px; }
    .ds-prog-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .ds-prog-lbl { font-size: 12px; font-weight: 700; color: #94a3b8; }
    .ds-prog-ctrl { display: flex; align-items: center; gap: 6px; }
    .ds-prog-val { min-width: 44px; text-align: center; font-size: 13.5px; font-weight: 800; color: #e2e8f0; }
    .ds-step { position: relative; overflow: hidden; isolation: isolate; min-width: 36px; height: 34px; padding: 0 10px;
        background: #171e2d; color: #e2e8f0; border: 1px solid #2e3950; border-radius: 8px;
        font-size: 14px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; }
    .ds-step:hover { background: #212b40; border-color: #4f6387; color: #fff; }
    .ds-step::before { content: ""; position: absolute; inset: 0; width: 0%;
        background: linear-gradient(90deg, rgba(59, 130, 246, 0.35) 0%, rgba(96, 165, 250, 0.55) 100%);
        z-index: -1; transition: width 0s; pointer-events: none; }
    .ds-step.filling::before { width: 100%; transition: width .8s linear; }
    .prof-btn { background: #151a26; color: #eef1f7; border: 1px solid var(--border); border-radius: 14px;
        padding: 8px 16px 8px 8px; font-size: 15px; font-weight: 700; cursor: pointer;
        display: inline-flex; align-items: center; gap: 11px; transition: all .15s; }
    .prof-btn:hover { background: #1d2434; border-color: #4b5d7d; transform: translateY(-1px); }
    .prof-btn svg { width: 36px; height: 36px; border-radius: 9px; flex-shrink: 0; }
    .prof-cnt { font-size: 12.5px; color: var(--muted); background: #0d1017; padding: 3px 9px; border-radius: 999px; }

    /* Netflix / Disney+ style "Who's Watching?" profile modal */
    #profileOverlay { position: fixed; inset: 0; z-index: 55; background: rgba(7, 9, 13, 0.96);
        display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 28px;
        padding: 32px; opacity: 0; pointer-events: none; transition: opacity .18s ease; }
    #profileOverlay.open { opacity: 1; pointer-events: auto; }
    .po-heading { margin: 0; font-size: 34px; font-weight: 800; letter-spacing: -.02em; color: #f4f6fb; }
    .po-grid { display: flex; flex-wrap: wrap; gap: 26px; justify-content: center; max-width: 960px; }
    .po-card { position: relative; width: 148px; display: flex; flex-direction: column; align-items: center; gap: 10px;
        cursor: pointer; background: none; border: none; padding: 0; color: #b8c1d4; transition: transform .16s ease, color .16s; }
    .po-card:hover { transform: translateY(-6px) scale(1.04); color: #fff; }
    .po-avatar { width: 136px; height: 136px; border-radius: 18px; overflow: hidden; border: 3px solid transparent;
        background: #141923; box-shadow: 0 12px 30px rgba(0,0,0,0.5); transition: border-color .16s, box-shadow .16s; }
    .po-card:hover .po-avatar, .po-card.active .po-avatar { border-color: var(--pcol, #38bdf8);
        box-shadow: 0 0 24px color-mix(in srgb, var(--pcol, #38bdf8) 40%, transparent), 0 14px 32px rgba(0,0,0,0.6); }
    .po-avatar svg { width: 100%; height: 100%; display: block; }
    .po-name { font-size: 16px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 144px; }
    .po-sub { font-size: 12px; color: #7e889b; margin-top: -6px; }
    .po-card.guest .po-avatar { filter: grayscale(1) brightness(0.88); opacity: 0.85; border-color: #2f3646; }
    .po-card.guest:hover .po-avatar, .po-card.guest.active .po-avatar { opacity: 1; border-color: #64748b;
        box-shadow: 0 0 18px rgba(100, 116, 139, 0.35), 0 12px 28px rgba(0,0,0,0.55); }
    .po-card.guest .po-name { color: #8b94a6; }
    .po-sep { width: 1px; height: 136px; background: #2a3142; margin: 0 6px; align-self: flex-start; flex-shrink: 0; }
    .po-del { position: absolute; overflow: hidden; top: -10px; right: -4px; width: 42px; height: 42px; border-radius: 50%;
        background: #b91c1c; color: #fff; border: 2px solid #0b0e14; font-size: 20px; font-weight: 800;
        cursor: pointer; display: none; align-items: center; justify-content: center; z-index: 5; }
    #profileOverlay.managing .po-del { display: flex; }
    .po-add-box { width: 136px; height: 136px; border-radius: 18px; border: 2px dashed #333c4f; background: #10141e;
        display: flex; align-items: center; justify-content: center; font-size: 44px; color: #8b94a6;
        transition: border-color .16s, color .16s, background .16s; }
    .po-card:hover .po-add-box { border-color: #64748b; color: #fff; background: #171d2b; }
    .po-footer { display: flex; gap: 14px; align-items: center; margin-top: 6px; }
    .po-btn { background: #161b26; color: #d5dbe8; border: 1px solid #2e374a; border-radius: 12px;
        padding: 14px 28px; font-size: 15.5px; font-weight: 700; cursor: pointer; transition: all .15s; }
    .po-btn:hover { background: #202838; color: #fff; border-color: #4f5f7f; }
    .po-btn.primary { background: #2563eb; border-color: #3b82f6; color: #fff; }
    .po-btn.primary:hover { background: #3b82f6; }
    .po-creator { display: none; flex-direction: column; align-items: center; gap: 16px; background: #11151f;
        border: 1px solid #283042; border-radius: 18px; padding: 24px 24px; width: 100%; }
    .po-creator.open { display: flex; }
    .po-create-stage { display: grid; grid-template-columns: 1fr minmax(350px, 430px) 1fr; gap: 20px;
        align-items: center; width: min(1440px, 96vw); }
    .kb-side { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px;
        background: #0d111a; border: 1px solid #232a3b; border-radius: 18px; padding: 14px; }
    .kb-key { position: relative; overflow: hidden; isolation: isolate; min-height: 58px;
        background: #171d2b; color: #eef2fa; border: 1px solid #2c3549; border-radius: 11px;
        font-size: 20px; font-weight: 700; cursor: pointer; display: flex; align-items: center; justify-content: center;
        user-select: none; transition: border-color .12s, background .12s; }
    .kb-key:hover { background: #1f2739; border-color: #4f6387; color: #fff; }
    .kb-key:active { transform: scale(0.96); }
    .kb-key::before { content: ""; position: absolute; inset: 0; width: 0%;
        background: linear-gradient(90deg, rgba(59, 130, 246, 0.38) 0%, rgba(96, 165, 250, 0.58) 100%);
        z-index: -1; transition: width 0s; pointer-events: none; }
    .kb-key.filling::before { width: 100%; transition: width .65s linear; }
    .kb-key.kb-span2 { grid-column: span 2; font-size: 16px; }
    .kb-key.kb-span3 { grid-column: span 3; font-size: 16px; }
    .kb-key.kb-act { background: #1b2334; color: #cbd5e1; }
    .kb-key.kb-act.on { background: #1e3a5f; border-color: #3b82f6; color: #fff; }
    .kb-key.kb-del { background: #2a151c; border-color: #5b2331; color: #fda4af; }
    .kb-key.kb-del::before { background: linear-gradient(90deg, rgba(225, 29, 72, 0.42) 0%, rgba(251, 113, 133, 0.62) 100%); }
    @media (max-width: 1100px) {
        .po-create-stage { grid-template-columns: 1fr 1fr; }
        .po-creator { grid-column: 1 / -1; order: -1; }
    }
    .po-av-pick { display: flex; flex-wrap: wrap; gap: 12px; justify-content: center; }
    .po-av-opt { width: 74px; height: 74px; border-radius: 14px; overflow: hidden; border: 3px solid transparent;
        cursor: pointer; padding: 0; background: #161b26; transition: transform .12s, border-color .12s; }
    .po-av-opt:hover { transform: scale(1.08); }
    .po-av-opt.sel { border-color: #38bdf8; transform: scale(1.08); }
    .po-av-opt svg { width: 100%; height: 100%; display: block; }
    .po-input { width: 100%; max-width: 320px; background: #0a0d13; color: #fff; border: 1px solid #2d3548;
        border-radius: 10px; padding: 12px 16px; font-size: 15px; outline: none; text-align: center; }
    .po-input:focus { border-color: #3b82f6; }
    .loading { text-align: center; padding: 90px 20px; color: var(--muted); font-size: 15px; }
    .spinner { width: 30px; height: 30px; border: 3px solid #222836; border-top-color: #2ee58a;
        border-radius: 50%; margin: 0 auto 14px; animation: spin .75s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
    .card.launching { transform: scale(0.95) !important; transition: transform .12s ease !important;
        border-color: #fff !important; box-shadow: 0 0 28px var(--accent, #e11d48) !important; }
    .ds-watch { position: relative; overflow: hidden; isolation: isolate; background: #9f1239; }
    .ds-watch.launching { transform: scale(0.97); background: #fb7185; }
    .ripple { position: absolute; border-radius: 50%; pointer-events: none; transform: translate(-50%, -50%) scale(0);
        background: radial-gradient(circle, rgba(255,255,255,0.55) 0%, rgba(255,255,255,0) 70%);
        width: 140px; height: 140px; animation: rippleOut .38s ease-out forwards; z-index: 25; }
    @keyframes rippleOut { to { transform: translate(-50%, -50%) scale(2.4); opacity: 0; } }
    #launchVeil { position: fixed; inset: 0; z-index: 60; background: rgba(8, 9, 11, 0.93);
        display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 14px;
        opacity: 0; pointer-events: none; transition: opacity .2s ease; }
    #launchVeil.on { opacity: 1; pointer-events: auto; }
    #launchTitle { font-size: 18px; font-weight: 700; color: #f4f6fb; letter-spacing: -.01em; }
</style></head>
<body>
<div class="topbar">
    <div class="tb-top">
        <div class="brand">
            <h1>Home Theatre Discover</h1>
            <button class="prof-btn" id="profBtn" title="Switch Profile"></button>
        </div>
        <div class="controls">
            <div class="seg" id="typePills">
                <button class="pill active" data-type="ALL">All</button>
                <button class="pill" data-type="Movie">Movies</button>
                <button class="pill" data-type="Show">TV Shows</button>
            </div>
            <input class="search" id="searchBox" type="search" placeholder="Filter titles...">
            <button class="pill" id="refreshBtn" title="Reload charts">↻ Refresh</button>
        </div>
    </div>
    <div class="pills" id="platPills"></div>
</div>
<div class="main" id="content">
    <div class="loading"><div class="spinner"></div>Loading top charts from Netflix, Prime Video, Hulu, Max, Disney+ &amp; Apple TV+…</div>
</div>
<aside class="detail-sidebar" id="detailSidebar"></aside>
<button type="button" class="page-nav up" data-page-scroll="-1" title="Scroll up">▲</button>
<button type="button" class="page-nav down" data-page-scroll="1" title="Scroll down">▼</button>
<div id="profileOverlay"></div>
<div id="launchVeil"><div class="spinner"></div><div id="launchTitle"></div></div>
<script>
(function () {
    var CATALOG = __INITIAL_DATA__;
    var PROFILES = __INITIAL_PROFILES__;
    var INIT_STATE = __INITIAL_STATE__;
    var PROMPT_SIGNIN = __PROMPT_SIGNIN__;
    var activePkg = (INIT_STATE && INIT_STATE.activePkg) || "ALL";
    var activeType = (INIT_STATE && INIT_STATE.activeType) || "ALL";
    var query = (INIT_STATE && INIT_STATE.query) || "";

    var collectState = function () {
        var rowScrolls = {};
        var rows = document.querySelectorAll(".row[data-row-pkg]");
        for (var i = 0; i < rows.length; i++) {
            rowScrolls[rows[i].getAttribute("data-row-pkg")] = rows[i].scrollLeft;
        }
        return {
            activePkg: activePkg,
            activeType: activeType,
            query: query,
            scrollY: window.scrollY || document.documentElement.scrollTop || 0,
            rowScrolls: rowScrolls
        };
    };

    var launching = false;
    var spawnRipple = function (el, ev) {
        if (!el || !ev) { return; }
        var rect = el.getBoundingClientRect();
        var r = document.createElement("span");
        r.className = "ripple";
        r.style.left = (ev.clientX - rect.left) + "px";
        r.style.top = (ev.clientY - rect.top) + "px";
        el.appendChild(r);
        setTimeout(function () { if (r.parentNode) { r.parentNode.removeChild(r); } }, 400);
    };

    var normTitle = function (s) {
        var t = String(s || "").replace(/^(?:watch|stream)\\s+/i, "")
            .replace(/\\s*[-|•]\\s*(?:hydrahd|watch\\s+free|online\\s+free|full\\s+hd|hd).*$/i, "")
            .replace(/\\s*(?:[-–|]\\s*)?(?:season\\s*\\d+.*|s\\d{1,2}\\s*e\\d{1,3}.*|episode\\s*\\d+.*)$/i, "")
            .replace(/\\s*\\((?:19|20)\\d{2}\\)\\s*$/, "");
        return t.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
    };
    var getProg = function (title) {
        var prog = getActiveProf().progress || {};
        var nk = normTitle(title);
        if (nk && prog[nk]) { return prog[nk]; }
        var keys = Object.keys(prog);
        for (var i = 0; i < keys.length; i++) {
            if (normTitle(prog[keys[i]].title || keys[i]) === nk) { return prog[keys[i]]; }
        }
        return null;
    };
    var findInCatalogByTitle = function (title) {
        var nk = normTitle(title);
        if (!nk) { return null; }
        for (var i = 0; i < CATALOG.length; i++) {
            var items = CATALOG[i].items || [];
            for (var j = 0; j < items.length; j++) {
                if (normTitle(items[j].title) === nk) { return items[j]; }
            }
        }
        return null;
    };
    var watchTitle = function (title, el, ev) {
        if (launching) { return; }
        launching = true;
        if (el) {
            el.classList.add("launching");
            spawnRipple(el, ev);
        }
        var veil = document.getElementById("launchVeil");
        var lt = document.getElementById("launchTitle");
        var pg = getProg(title);
        var pgLbl = (pg && pg.season > 0) ? (" S" + pg.season + " E" + pg.episode) : "";
        if (lt) { lt.textContent = (pg ? ("Resuming “" + title + "”" + pgLbl) : ("Opening “" + title + "”")) + " on HydraHD…"; }
        if (veil) { veil.classList.add("on"); }
        var state = collectState();
        var catIt = findInCatalogByTitle(title);
        setTimeout(function () {
            if (window.chrome && window.chrome.webview) {
                window.chrome.webview.postMessage("HYDRA_DISCOVER_WATCH:" + JSON.stringify({
                    title: title,
                    url: (pg && pg.url) ? pg.url : "",
                    type: (catIt && catIt.type) || (pg && pg.type) || "",
                    state: state
                }));
            }
        }, 210);
    };

    var esc = function (s) {
        return String(s || "").replace(/[&<>"']/g, function (c) {
            return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];
        });
    };

    var MOVIE_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 10l4.553-2.276A1 1 0 0 1 21 8.618v6.764a1 1 0 0 1-1.447.894L15 14v-4z"/><rect x="3" y="6" width="12" height="12" rx="2"/></svg>';
    var TV_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="13" rx="2"/><path d="M8 21h8"/><path d="M12 18v3"/></svg>';
    var IMDB_SVG = '<svg width="22" height="11" viewBox="0 0 28 14" style="flex-shrink:0"><rect width="28" height="14" rx="2.5" fill="#f5c518"/><text x="14" y="10.2" text-anchor="middle" font-family="Arial,sans-serif" font-weight="900" font-size="8.5" fill="#000">IMDb</text></svg>';
    var BRAND_SVG = {
        all: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#fbc500"/><path d="M4.5 3.5v9l3-1.8v-5.4l-3-1.8zm4 2.3v4.4l4-2.2-4-2.2z" fill="#0b0d12"/></svg>',
        nfx: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#18080a"/><path d="M4.5 12.5V3.5h2l3 5.8V3.5h2v9h-2l-3-5.8v5.8h-2z" fill="#e50914"/></svg>',
        amp: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#081a24"/><path d="M4 9.5c2.4 2 5.6 2 8 0" stroke="#00a8e1" stroke-width="1.7" fill="none" stroke-linecap="round"/><path d="M10.8 8.3l1.6 1-.5 1.8" stroke="#00a8e1" stroke-width="1.4" fill="none" stroke-linecap="round" stroke-linejoin="round"/><text x="8" y="7.5" text-anchor="middle" font-family="Arial,sans-serif" font-weight="800" font-size="5.5" fill="#eef6fb">prime</text></svg>',
        hlu: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#091f16"/><text x="8" y="10.6" text-anchor="middle" font-family="Arial,sans-serif" font-weight="900" font-size="6.4" fill="#1ce783">hulu</text></svg>',
        mxx: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#0b152c"/><text x="8" y="10.3" text-anchor="middle" font-family="Arial,sans-serif" font-weight="900" font-size="6" fill="#60a5fa">max</text></svg>',
        dnp: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#081829"/><path d="M3.2 8.2c2.2-3.4 7.4-3.4 9.6 0" stroke="#38bdf8" stroke-width="1.4" fill="none" stroke-linecap="round"/><text x="8" y="12.2" text-anchor="middle" font-family="Arial,sans-serif" font-weight="800" font-size="6.2" fill="#e0f2fe">D+</text></svg>',
        atp: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#1c1f26"/><text x="8" y="10.5" text-anchor="middle" font-family="Arial,sans-serif" font-weight="800" font-size="6.6" fill="#f3f4f6">tv+</text></svg>',
        kdrama: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#26101c"/><text x="8" y="10.5" text-anchor="middle" font-family="Arial,sans-serif" font-weight="900" font-size="6.4" fill="#f472b6">KR</text></svg>',
        animation: '<svg width="14" height="14" viewBox="0 0 16 16"><rect width="16" height="16" rx="3.5" fill="#1c102b"/><path d="M8 2.8l1.2 3.2 3.2 1.2-3.2 1.2L8 11.6 6.8 8.4 3.6 7.2 6.8 6z" fill="#c084fc"/></svg>'
    };
    var brandLogo = function (pkg) { return BRAND_SVG[pkg] || ""; };

    var HEART_SVG = '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/></svg>';
    var AVATAR_KEYS = ["cinema", "astro", "fox", "cat", "bot", "dragon", "ghost", "crown"];
    var AVATAR_SVGS = {
        cinema: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avC" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#e11d48"/><stop offset="100%" stop-color="#881337"/></linearGradient></defs><rect width="64" height="64" fill="url(#avC)"/><circle cx="32" cy="34" r="18" fill="#18181b" opacity=".28"/><rect x="15" y="24" width="34" height="24" rx="4" fill="#fff"/><path d="M15 24l6-9h7l-6 9zm13 0l6-9h7l-6 9zm13 0l6-9h4v9z" fill="#fbbf24"/><polygon points="28,31 28,43 40,37" fill="#e11d48"/></svg>',
        astro: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avA" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#0284c7"/><stop offset="100%" stop-color="#1e1b4b"/></linearGradient></defs><rect width="64" height="64" fill="url(#avA)"/><circle cx="14" cy="14" r="1.5" fill="#fff"/><circle cx="50" cy="18" r="1.8" fill="#fff"/><circle cx="48" cy="48" r="1.2" fill="#fff"/><circle cx="32" cy="33" r="18" fill="#e2e8f0"/><rect x="20" y="23" width="24" height="16" rx="8" fill="#0f172a"/><path d="M24 27c3-2 7-2 10 0" stroke="#38bdf8" stroke-width="2.5" stroke-linecap="round" fill="none"/><circle cx="27" cy="32" r="2.2" fill="#38bdf8"/><circle cx="37" cy="32" r="2.2" fill="#38bdf8"/></svg>',
        fox: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avF" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#ea580c"/><stop offset="100%" stop-color="#7c2d12"/></linearGradient></defs><rect width="64" height="64" fill="url(#avF)"/><polygon points="14,16 26,26 16,36" fill="#ffedd5"/><polygon points="50,16 38,26 48,36" fill="#ffedd5"/><ellipse cx="32" cy="36" rx="18" ry="15" fill="#fb923c"/><path d="M14 36c6 8 12 12 18 12s12-4 18-12c-5 2-11 2-18 0-7 2-13 2-18 0z" fill="#fff7ed"/><circle cx="25" cy="33" r="2.6" fill="#1c1917"/><circle cx="39" cy="33" r="2.6" fill="#1c1917"/><polygon points="29,40 35,40 32,44" fill="#1c1917"/></svg>',
        cat: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avK" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#7c3aed"/><stop offset="100%" stop-color="#312e81"/></linearGradient></defs><rect width="64" height="64" fill="url(#avK)"/><polygon points="16,14 27,24 16,32" fill="#f472b6"/><polygon points="48,14 37,24 48,32" fill="#f472b6"/><circle cx="32" cy="36" r="16" fill="#1e1b4b"/><rect x="18" y="29" width="12" height="8" rx="2.5" fill="#22d3ee"/><rect x="34" y="29" width="12" height="8" rx="2.5" fill="#22d3ee"/><line x1="30" y1="32" x2="34" y2="32" stroke="#e2e8f0" stroke-width="2"/><path d="M28 42q4 4 8 0" stroke="#f472b6" stroke-width="2.2" fill="none" stroke-linecap="round"/></svg>',
        bot: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avB" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#059669"/><stop offset="100%" stop-color="#064e3b"/></linearGradient></defs><rect width="64" height="64" fill="url(#avB)"/><line x1="32" y1="12" x2="32" y2="20" stroke="#a7f3d0" stroke-width="3" stroke-linecap="round"/><circle cx="32" cy="11" r="3.5" fill="#fbbf24"/><rect x="15" y="20" width="34" height="28" rx="7" fill="#e2e8f0"/><rect x="20" y="27" width="24" height="10" rx="4" fill="#0f172a"/><circle cx="26" cy="32" r="2.6" fill="#34d399"/><circle cx="38" cy="32" r="2.6" fill="#34d399"/><rect x="24" y="41" width="16" height="3" rx="1.5" fill="#64748b"/></svg>',
        dragon: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avD" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#16a34a"/><stop offset="100%" stop-color="#052e16"/></linearGradient></defs><rect width="64" height="64" fill="url(#avD)"/><polygon points="15,15 24,25 18,29" fill="#fde047"/><polygon points="49,15 40,25 46,29" fill="#fde047"/><ellipse cx="32" cy="36" rx="16" ry="15" fill="#4ade80"/><circle cx="25" cy="33" r="3" fill="#052e16"/><circle cx="39" cy="33" r="3" fill="#052e16"/><circle cx="26" cy="32" r="1" fill="#fff"/><circle cx="40" cy="32" r="1" fill="#fff"/><path d="M24 43q8 4 16 0" stroke="#052e16" stroke-width="2.4" fill="none" stroke-linecap="round"/></svg>',
        ghost: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avG" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#2563eb"/><stop offset="100%" stop-color="#0f172a"/></linearGradient></defs><rect width="64" height="64" fill="url(#avG)"/><path d="M16 50V30a16 16 0 0 1 32 0v20l-6-5-5 5-5-5-5 5-5-5z" fill="#38bdf8"/><circle cx="26" cy="30" r="4" fill="#fff"/><circle cx="38" cy="30" r="4" fill="#fff"/><circle cx="27" cy="30" r="2" fill="#0f172a"/><circle cx="39" cy="30" r="2" fill="#0f172a"/></svg>',
        crown: '<svg viewBox="0 0 64 64"><defs><linearGradient id="avR" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#d97706"/><stop offset="100%" stop-color="#451a03"/></linearGradient></defs><rect width="64" height="64" fill="url(#avR)"/><polygon points="14,44 14,24 24,33 32,18 40,33 50,24 50,44" fill="#fde047"/><rect x="14" y="44" width="36" height="5" rx="2" fill="#f59e0b"/><circle cx="32" cy="18" r="2.5" fill="#fff"/><circle cx="14" cy="24" r="2.2" fill="#fff"/><circle cx="50" cy="24" r="2.2" fill="#fff"/></svg>',
        guest: '<svg viewBox="0 0 64 64"><rect width="64" height="64" fill="#1e2430"/><circle cx="32" cy="24" r="10" fill="#64748b"/><path d="M14 54c0-10 8-17 18-17s18 7 18 17" fill="#64748b"/></svg>'
    };
    var getAvatarSvg = function (key) { return AVATAR_SVGS[key] || AVATAR_SVGS.guest; };
    var favKey = function (it) { return String(it.title || "").toLowerCase() + "|" + String(it.type || ""); };
    var getActiveProf = function () {
        var name = PROFILES.active || "Guest";
        return PROFILES.profiles[name] || { color: "#64748b", avatar: "guest", favorites: [] };
    };
    var isFav = function (it) {
        var favs = getActiveProf().favorites || [];
        var k = favKey(it);
        for (var i = 0; i < favs.length; i++) { if (favKey(favs[i]) === k) { return true; } }
        return false;
    };
    var managingProfiles = false;
    var creatingProfile = false;
    var chosenAvatar = "astro";
    var kbShift = true;
    var KB_LEFT = [
        ["q", "w", "e", "r", "t"],
        ["a", "s", "d", "f", "g"],
        ["z", "x", "c", "v", "b"],
        ["1", "2", "3", "4", "5"]
    ];
    var KB_RIGHT = [
        ["y", "u", "i", "o", "p"],
        ["h", "j", "k", "l", "'"],
        ["n", "m", "-", ".", "_"],
        ["6", "7", "8", "9", "0"]
    ];
    var kbSideHtml = function (rows, isLeft) {
        var out = '<div class="kb-side">';
        for (var r = 0; r < rows.length; r++) {
            for (var c = 0; c < rows[r].length; c++) {
                var ch = rows[r][c];
                var isAlpha = ch >= "a" && ch <= "z";
                var disp = (isAlpha && kbShift) ? ch.toUpperCase() : ch;
                out += '<button type="button" class="kb-key" data-kb="ch" data-kb-ch="' + esc(ch) + '">' + esc(disp) + '</button>';
            }
        }
        if (isLeft) {
            out += '<button type="button" class="kb-key kb-span2 kb-act' + (kbShift ? ' on' : '') + '" data-kb="shift">⇧ Shift</button>';
            out += '<button type="button" class="kb-key kb-span3" data-kb="space">␣ Space</button>';
        } else {
            out += '<button type="button" class="kb-key kb-span3 kb-del" data-kb="back">⌫ Back</button>';
            out += '<button type="button" class="kb-key kb-span2 kb-act" data-kb="clear">Clear</button>';
        }
        return out + '</div>';
    };
    var syncKbCase = function () {
        var keys = document.querySelectorAll("[data-kb-ch]");
        for (var i = 0; i < keys.length; i++) {
            var ch = keys[i].getAttribute("data-kb-ch");
            if (ch >= "a" && ch <= "z") { keys[i].textContent = kbShift ? ch.toUpperCase() : ch; }
        }
        var sh = document.querySelector("[data-kb='shift']");
        if (sh) { sh.classList.toggle("on", kbShift); }
    };
    var renderProfileModal = function () {
        var ov = document.getElementById("profileOverlay");
        var allNames = Object.keys(PROFILES.profiles || {});
        var realNames = [];
        for (var r = 0; r < allNames.length; r++) {
            if (allNames[r] !== "Guest") { realNames.push(allNames[r]); }
        }
        var activeName = PROFILES.active || "Guest";
        var buildCard = function (n, isGuest) {
            var p = PROFILES.profiles[n] || { color: "#64748b", avatar: "guest", favorites: [] };
            var act = n === activeName ? " active" : "";
            var gCls = isGuest ? " guest" : "";
            var cnt = (p.favorites || []).length;
            var del = (!isGuest && allNames.length > 1) ? '<button class="po-del" data-prof-del="' + esc(n) + '" title="Delete profile">×</button>' : '';
            var sub = isGuest ? 'Browse without saving' : (cnt + (cnt === 1 ? ' favorite' : ' favorites'));
            return '<div class="po-card' + gCls + act + '" style="--pcol:' + esc(p.color) + '" data-prof-switch="' + esc(n) + '">' +
                del +
                '<div class="po-avatar">' + getAvatarSvg(p.avatar) + '</div>' +
                '<div class="po-name">' + esc(n) + '</div>' +
                '<div class="po-sub">' + sub + '</div></div>';
        };
        var cards = "";
        if (PROFILES.profiles["Guest"]) {
            cards += buildCard("Guest", true) + '<div class="po-sep"></div>';
        }
        for (var i = 0; i < realNames.length; i++) {
            cards += buildCard(realNames[i], false);
        }
        cards += '<button class="po-card" id="openProfCreator"><div class="po-add-box">+</div><div class="po-name">Add Profile</div></button>';

        var avOpts = "";
        for (var j = 0; j < AVATAR_KEYS.length; j++) {
            var ak = AVATAR_KEYS[j];
            avOpts += '<button class="po-av-opt' + (ak === chosenAvatar ? ' sel' : '') + '" data-av-pick="' + ak + '">' + getAvatarSvg(ak) + '</button>';
        }

        ov.classList.toggle("managing", managingProfiles);
        var heading = creatingProfile ? 'Create Profile' : (managingProfiles ? 'Manage Profiles' : (PROMPT_SIGNIN && activeName === 'Guest' ? 'Sign in to save favorites' : 'Who’s Watching?'));
        var closeLbl = (activeName === 'Guest') ? 'Continue as Guest' : 'Back to Discover';
        ov.innerHTML =
            '<h2 class="po-heading">' + heading + '</h2>' +
            (creatingProfile
                ? '<div class="po-create-stage">' +
                    kbSideHtml(KB_LEFT, true) +
                    '<div class="po-creator open">' +
                        '<div class="po-av-pick">' + avOpts + '</div>' +
                        '<input class="po-input" id="newProfInput" type="text" placeholder="Enter profile name…" maxlength="20">' +
                        '<div class="po-footer"><button class="po-btn" id="cancelProfCreate">Cancel</button><button class="po-btn primary" id="newProfBtn">Create Profile</button></div>' +
                    '</div>' +
                    kbSideHtml(KB_RIGHT, false) +
                  '</div>'
                : '<div class="po-grid">' + cards + '</div>' +
                  '<div class="po-footer">' +
                    (realNames.length ? '<button class="po-btn" id="toggleManageProf">' + (managingProfiles ? 'Done' : 'Manage Profiles') + '</button>' : '') +
                    '<button class="po-btn primary" id="closeProfOverlay">' + closeLbl + '</button>' +
                  '</div>');
    };
    var renderProfileUI = function () {
        var name = PROFILES.active || "Guest";
        var prof = getActiveProf();
        var cnt = (prof.favorites || []).length;
        document.getElementById("profBtn").innerHTML =
            getAvatarSvg(prof.avatar) +
            '<span>' + esc(name) + '</span>' +
            '<span class="prof-cnt">' + cnt + '</span>' +
            '<span style="opacity:.6">▾</span>';
        if (document.getElementById("profileOverlay").classList.contains("open")) {
            renderProfileModal();
        }
    };

    var cardHtml = function (item, showPlat) {
        var scoreHtml = item.score ? '<div class="score" style="display:inline-flex;align-items:center;gap:4px">' + IMDB_SVG + '<span>' + item.score + '</span></div>' : '';
        var icon = item.type === "Movie" ? MOVIE_SVG : TV_SVG;
        var labelTitle = item.type === "Movie" ? "Movie" : "TV Show";
        var subRight = showPlat
            ? '<span class="type-ico" title="' + labelTitle + '">' + icon + brandLogo(item.pkg) + '</span>'
            : '<span class="type-ico" title="' + labelTitle + '">' + icon + '</span>';
        var favCls = isFav(item) ? "fav-btn on" : "fav-btn";
        var favBtn = '<button class="' + favCls + '" data-fav-pkg="' + esc(item.pkg) + '" data-fav-rank="' + item.rank + '" data-fav-title="' + esc(item.title) + '" title="Toggle favorite">' + HEART_SVG + '</button>';
        var poster = item.poster
            ? '<img loading="lazy" decoding="async" src="' + esc(item.poster) + '" alt="">'
            : '<div class="poster-fallback">' + esc(item.title) + '</div>';
        var pg = getProg(item.title);
        var epBadge = pg ? '<div class="ep-badge">' + (pg.season > 0 ? ('S' + pg.season + ' · E' + pg.episode) : 'Watched') + '</div>' : '';
        var watchLbl = (pg && pg.url) ? (pg.season > 0 ? ('▶ Resume S' + pg.season + ' E' + pg.episode) : '▶ Resume') : '▶ Watch on HydraHD';
        return '<div class="card" style="--accent:' + esc(item.accent) + '" data-pkg="' + esc(item.pkg) + '" data-rank="' + item.rank + '" data-title="' + esc(item.title) + '">' +
            '<div class="poster-wrap">' + poster +
                '<div class="rank">#' + item.rank + '</div>' + scoreHtml + epBadge +
                '<div class="watch-ov"><div class="watch-btn">' + watchLbl + '</div></div>' +
            '</div>' +
            '<div class="meta">' +
                '<div class="title" title="' + esc(item.title) + '">' + esc(item.title) + '</div>' +
                '<div class="sub"><span>' + esc(item.year || "") + '</span><span class="sub-right" style="color:' + esc(item.accent) + '">' + favBtn + subRight + '</span></div>' +
            '</div></div>';
    };

    var renderPills = function () {
        var favCnt = (getActiveProf().favorites || []).length;
        var html = '<button class="pill ' + (activePkg === "ALL" ? "active" : "") + '" data-pkg="ALL">All Platforms</button>';
        html += '<button class="pill ' + (activePkg === "__FAVS__" ? "active" : "") + '" data-pkg="__FAVS__"><span style="color:#f43f5e">' + HEART_SVG + '</span><span>Favorites (' + favCnt + ')</span></button>';
        for (var i = 0; i < CATALOG.length; i++) {
            var p = CATALOG[i];
            var act = activePkg === p.pkg ? "active" : "";
            html += '<button class="pill ' + act + '" data-pkg="' + esc(p.pkg) + '">' + brandLogo(p.pkg) + '<span>' + esc(p.name) + '</span></button>';
        }
        document.getElementById("platPills").innerHTML = html;
    };

    var filterItem = function (it) {
        if (activeType !== "ALL" && it.type !== activeType) { return false; }
        if (query && it.title.toLowerCase().indexOf(query) === -1) { return false; }
        return true;
    };

    var render = function () {
        var root = document.getElementById("content");
        if (!CATALOG || !CATALOG.length) {
            root.innerHTML = '<div class="loading"><div class="spinner"></div>Loading top charts from Netflix, Prime Video, Hulu, Max, Disney+ &amp; Apple TV+…</div>';
            return;
        }
        renderProfileUI();
        renderPills();
        var html = "";
        if (activePkg === "ALL" && !query) {
            var progMap = getActiveProf().progress || {};
            var progList = Object.keys(progMap).map(function (k) { return progMap[k]; })
                .sort(function (a, b) { return (b.updatedAt || 0) - (a.updatedAt || 0); })
                .filter(filterItem);
            if (progList.length) {
                html += '<div class="section" style="--row-accent:#38bdf8"><div class="sec-head">' +
                    '<div class="sec-title"><span style="color:#38bdf8;display:inline-flex">' + TV_SVG + '</span><span>Recently Watched</span></div>' +
                    '<span style="font-size:12.5px;color:#8b94a6">Auto-tracked &amp; editable in sidebar</span>' +
                    '</div><div class="row-wrap">' +
                    '<button class="row-nav prev" data-scroll="-1" title="Scroll left">‹</button>' +
                    '<div class="row" data-row-pkg="__CONTINUE__">';
                for (var ci = 0; ci < progList.length; ci++) {
                    var pgItem = progList[ci];
                    var catHit = (!pgItem.poster || !pgItem.score) ? findInCatalogByTitle(pgItem.title) : null;
                    var merged = catHit ? Object.assign({}, catHit, { title: catHit.title || pgItem.title }) : pgItem;
                    html += cardHtml(merged, true);
                }
                html += '</div><button class="row-nav next" data-scroll="1" title="Scroll right">›</button></div></div>';
            }
            var favItems = (getActiveProf().favorites || []).filter(filterItem);
            if (favItems.length) {
                html += '<div class="section" style="--row-accent:#f43f5e"><div class="sec-head">' +
                    '<div class="sec-title"><span style="color:#f43f5e;display:inline-flex">' + HEART_SVG + '</span><span>' + esc(PROFILES.active) + '’s Favorites</span></div>' +
                    '<button class="see-all" data-pkg="__FAVS__">View grid →</button>' +
                    '</div><div class="row-wrap">' +
                    '<button class="row-nav prev" data-scroll="-1" title="Scroll left">‹</button>' +
                    '<div class="row" data-row-pkg="__FAVS__">';
                for (var fi = 0; fi < favItems.length; fi++) { html += cardHtml(favItems[fi], true); }
                html += '</div><button class="row-nav next" data-scroll="1" title="Scroll right">›</button></div></div>';
            }
            for (var i = 0; i < CATALOG.length; i++) {
                var sec = CATALOG[i];
                var items = sec.items.filter(filterItem);
                if (!items.length) { continue; }
                var moreCard = sec.hasNext
                    ? '<div class="more-card" data-more="' + esc(sec.pkg) + '"><span style="font-size:22px">+</span><span>Show more</span></div>'
                    : '';
                var heading = (sec.pkg === "all" || sec.pkg === "kdrama" || sec.pkg === "animation")
                    ? sec.name
                    : ("Top on " + sec.name);
                html += '<div class="section" style="--row-accent:' + esc(sec.accent || "#3b82f6") + '"><div class="sec-head">' +
                    '<div class="sec-title">' + brandLogo(sec.pkg) + '<span>' + esc(heading) + '</span></div>' +
                    '<button class="see-all" data-pkg="' + esc(sec.pkg) + '">View grid →</button>' +
                    '</div><div class="row-wrap">' +
                    '<button class="row-nav prev" data-scroll="-1" title="Scroll left">‹</button>' +
                    '<div class="row" data-row-pkg="' + esc(sec.pkg) + '">';
                for (var j = 0; j < items.length; j++) { html += cardHtml(items[j], false); }
                html += moreCard + '</div><button class="row-nav next" data-scroll="1" title="Scroll right">›</button></div></div>';
            }
        } else if (activePkg === "__FAVS__") {
            var favFlat = (getActiveProf().favorites || []).filter(filterItem);
            if (!favFlat.length) {
                html = '<div class="loading">No favorites in this profile yet — click ♥ on any card to save it!</div>';
            } else {
                html = '<div class="grid" data-grid-pkg="__FAVS__">';
                for (var k = 0; k < favFlat.length; k++) { html += cardHtml(favFlat[k], true); }
                html += '</div>';
            }
        } else {
            var flat = [];
            var singleSec = null;
            for (var i = 0; i < CATALOG.length; i++) {
                var sec = CATALOG[i];
                if (activePkg !== "ALL" && sec.pkg !== activePkg) { continue; }
                if (activePkg !== "ALL") { singleSec = sec; }
                var items = sec.items.filter(filterItem);
                for (var j = 0; j < items.length; j++) { flat.push(items[j]); }
            }
            if (!flat.length) {
                html = '<div class="loading">No matching titles found.</div>';
            } else if (activePkg === "__FAVS__") {
            var favFlat = (getActiveProf().favorites || []).filter(filterItem);
            if (!favFlat.length) {
                html = '<div class="loading">No favorites in this profile yet — click ♥ on any card to save it!</div>';
            } else {
                html = '<div class="grid" data-grid-pkg="__FAVS__">';
                for (var k = 0; k < favFlat.length; k++) { html += cardHtml(favFlat[k], true); }
                html += '</div>';
            }
        } else {
                html = '<div class="grid" data-grid-pkg="' + esc(activePkg) + '">';
                for (var k = 0; k < flat.length; k++) { html += cardHtml(flat[k], activePkg === "ALL"); }
                html += '</div>';
                if (singleSec && singleSec.hasNext && !query) {
                    html += '<div class="grid-more-wrap"><button class="pill" data-more="' + esc(singleSec.pkg) + '">+ Load more from ' + esc(singleSec.name) + '</button></div>';
                }
            }
        }
        root.innerHTML = html;
    };

    var findItem = function (pkg, rank, title) {
        var nk = normTitle(title);
        for (var i = 0; i < CATALOG.length; i++) {
            if (CATALOG[i].pkg !== pkg) { continue; }
            var items = CATALOG[i].items;
            for (var j = 0; j < items.length; j++) {
                if (String(items[j].rank) === String(rank) && (!title || normTitle(items[j].title) === nk)) {
                    return items[j];
                }
            }
        }
        var byTitle = findInCatalogByTitle(title);
        if (byTitle) { return byTitle; }
        if (pkg === "__FAVS__" || title) {
            var favs = getActiveProf().favorites || [];
            for (var f = 0; f < favs.length; f++) {
                if (title && normTitle(favs[f].title) === nk) { return favs[f]; }
            }
        }
        return title ? getProg(title) : null;
    };

    var toggleFavItem = function (item) {
        if (!item) { return; }
        var prof = getActiveProf();
        var favs = prof.favorites || (prof.favorites = []);
        var k = favKey(item);
        var idx = -1;
        for (var i = 0; i < favs.length; i++) { if (favKey(favs[i]) === k) { idx = i; break; } }
        if (idx >= 0) { favs.splice(idx, 1); }
        else { favs.unshift(item); }
        if (window.chrome && window.chrome.webview) {
            window.chrome.webview.postMessage("HYDRA_FAV_TOGGLE:" + JSON.stringify(item));
        }
        render();
    };

    var sidebar = document.getElementById("detailSidebar");
    var showSidebar = function (card) {
        var item = findItem(card.getAttribute("data-pkg"), card.getAttribute("data-rank"), card.getAttribute("data-title"));
        if (!item) { return; }
        var rect = card.getBoundingClientRect();
        sidebar.classList.toggle("left", rect.right > window.innerWidth * 0.62);
        var icon = item.type === "Movie" ? MOVIE_SVG : TV_SVG;
        var typeLbl = item.type === "Movie" ? "Movie" : "TV Show";
        var scorePill = item.score ? '<span class="ds-pill">' + IMDB_SVG + ' ' + item.score + '</span>' : '';
        var yearPill = item.year ? '<span class="ds-pill">' + esc(item.year) + '</span>' : '';
        var posterImg = item.poster ? '<img class="ds-poster" src="' + esc(item.poster) + '" alt="">' : '';
        var descTxt = item.desc ? esc(item.desc) : '<span style="color:#8b94a6">No synopsis available.</span>';
        var favOn = isFav(item) ? " on" : "";
        var pg = getProg(item.title);
        var curS = pg && pg.season > 0 ? pg.season : 1;
        var curE = pg && pg.episode > 0 ? pg.episode : 1;
        var isShowProg = item.type !== "Movie" || (pg && pg.season > 0);
        var progHtml = isShowProg
            ? '<div class="ds-prog" data-prog-title="' + esc(item.title) + '" data-prog-pkg="' + esc(item.pkg) + '" data-prog-rank="' + item.rank + '">' +
                '<div class="ds-prog-row"><span class="ds-prog-lbl">Season</span><div class="ds-prog-ctrl">' +
                    '<button type="button" class="ds-step" data-prog-adj="s:-1">−</button>' +
                    '<span class="ds-prog-val">S' + curS + '</span>' +
                    '<button type="button" class="ds-step" data-prog-adj="s:1">+</button>' +
                '</div></div>' +
                '<div class="ds-prog-row"><span class="ds-prog-lbl">Episode</span><div class="ds-prog-ctrl">' +
                    '<button type="button" class="ds-step" data-prog-adj="e:-1">−</button>' +
                    '<span class="ds-prog-val">E' + curE + '</span>' +
                    '<button type="button" class="ds-step" data-prog-adj="e:1">+</button>' +
                    (pg ? '<button type="button" class="ds-step" data-prog-adj="del" title="Clear progress">×</button>' : '') +
                '</div></div>' +
              '</div>'
            : (pg ? '<div class="ds-prog" data-prog-title="' + esc(item.title) + '" data-prog-pkg="' + esc(item.pkg) + '" data-prog-rank="' + item.rank + '"><div class="ds-prog-row"><span class="ds-prog-lbl">Recently Watched</span><button type="button" class="ds-step" data-prog-adj="del" title="Remove from Recently Watched">Remove ×</button></div></div>' : '');
        var dsWatchLbl = (pg && pg.url) ? (pg.season > 0 ? ('▶ Resume S' + pg.season + ' E' + pg.episode) : '▶ Resume') : '▶ Watch on HydraHD';
        sidebar.innerHTML =
            '<div class="ds-top">' + posterImg +
                '<div class="ds-head">' +
                    '<h2 class="ds-title">' + esc(item.title) + '</h2>' +
                    '<div class="ds-badges">' +
                        '<span class="ds-pill" style="color:' + esc(item.accent) + '">' + brandLogo(item.pkg) + ' #' + item.rank + ' ' + esc(item.platform) + '</span>' +
                        '<span class="ds-pill">' + icon + ' ' + typeLbl + '</span>' +
                        yearPill + scorePill +
                    '</div>' +
                '</div>' +
            '</div>' +
            '<p class="ds-desc">' + descTxt + '</p>' +
            progHtml +
            '<div class="ds-actions">' +
                '<button class="ds-watch" data-watch="' + esc(item.title) + '">' + dsWatchLbl + '</button>' +
                '<button class="ds-fav' + favOn + '" data-ds-fav-pkg="' + esc(item.pkg) + '" data-ds-fav-rank="' + item.rank + '" data-ds-fav-title="' + esc(item.title) + '" title="Toggle favorite">' + HEART_SVG + '</button>' +
            '</div>';
        sidebar.classList.add("open");
    };

    var hideSidebar = function () {
        sidebar.classList.remove("open");
    };

    var triggerMore = function (moreBtn) {
        if (!moreBtn || moreBtn.classList.contains("busy")) { return; }
        var pkg = moreBtn.getAttribute("data-more");
        moreBtn.classList.add("busy");
        moreBtn.textContent = "Loading…";
        if (window.chrome && window.chrome.webview) {
            window.chrome.webview.postMessage("HYDRA_DISCOVER_MORE:" + pkg);
        }
    };

    var triggerRowNav = function (scrollBtn) {
        var wrap = scrollBtn.closest(".row-wrap");
        var row = wrap && wrap.querySelector(".row");
        if (!row) { return; }
        var dir = parseInt(scrollBtn.getAttribute("data-scroll"), 10);
        if (dir > 0 && row.scrollLeft + row.clientWidth >= row.scrollWidth - 28) {
            var moreEl = row.querySelector("[data-more]");
            if (moreEl) { triggerMore(moreEl); return; }
        }
        row.scrollBy({ left: dir * 680, behavior: "smooth" });
    };

    var triggerPageNav = function (btn) {
        var dir = parseInt(btn.getAttribute("data-page-scroll"), 10) || 1;
        var inGrid = !!document.querySelector(".grid");
        if (!inGrid) {
            var secs = document.querySelectorAll(".section");
            var topOff = 128;
            if (dir > 0) {
                for (var i = 0; i < secs.length; i++) {
                    var r = secs[i].getBoundingClientRect();
                    if (r.top > topOff + 24) {
                        window.scrollBy({ top: r.top - topOff, behavior: "smooth" });
                        return;
                    }
                }
            } else {
                for (var j = secs.length - 1; j >= 0; j--) {
                    var r2 = secs[j].getBoundingClientRect();
                    if (r2.top < topOff - 24) {
                        window.scrollBy({ top: r2.top - topOff, behavior: "smooth" });
                        return;
                    }
                }
            }
        }
        window.scrollBy({ top: dir * 460, behavior: "smooth" });
    };

    document.addEventListener("click", function (ev) {
        var profOv = document.getElementById("profileOverlay");
        if (ev.target.closest("#profBtn")) {
            managingProfiles = false;
            creatingProfile = false;
            renderProfileModal();
            profOv.classList.add("open");
            return;
        }
        if (ev.target.id === "closeProfOverlay") {
            PROMPT_SIGNIN = false;
            profOv.classList.remove("open");
            if (window.chrome && window.chrome.webview) { window.chrome.webview.postMessage("HYDRA_PROFILE_PROMPT_DONE"); }
            return;
        }
        if (ev.target.id === "toggleManageProf") {
            managingProfiles = !managingProfiles;
            renderProfileModal();
            return;
        }
        if (ev.target.closest("#openProfCreator")) {
            creatingProfile = true;
            kbShift = true;
            chosenAvatar = AVATAR_KEYS[Object.keys(PROFILES.profiles).length % AVATAR_KEYS.length];
            renderProfileModal();
            var inp0 = document.getElementById("newProfInput");
            if (inp0) { inp0.focus(); }
            return;
        }
        var kbEl = ev.target.closest("[data-kb]");
        if (kbEl) {
            var inpKb = document.getElementById("newProfInput");
            var kbAct = kbEl.getAttribute("data-kb");
            if (kbAct === "shift") {
                kbShift = !kbShift;
                syncKbCase();
            } else if (inpKb) {
                var val = inpKb.value || "";
                if (kbAct === "ch") {
                    if (val.length < 20) {
                        var rawCh = kbEl.getAttribute("data-kb-ch") || "";
                        var outCh = (kbShift && rawCh >= "a" && rawCh <= "z") ? rawCh.toUpperCase() : rawCh;
                        inpKb.value = val + outCh;
                        if (kbShift && rawCh >= "a" && rawCh <= "z") {
                            kbShift = false;
                            syncKbCase();
                        }
                    }
                } else if (kbAct === "space") {
                    if (val.length < 20 && val.length > 0 && val[val.length - 1] !== " ") {
                        inpKb.value = val + " ";
                        kbShift = true;
                        syncKbCase();
                    }
                } else if (kbAct === "back") {
                    inpKb.value = val.slice(0, -1);
                    if (!inpKb.value.length) {
                        kbShift = true;
                        syncKbCase();
                    }
                } else if (kbAct === "clear") {
                    inpKb.value = "";
                    kbShift = true;
                    syncKbCase();
                }
            }
            return;
        }
        if (ev.target.id === "cancelProfCreate") {
            creatingProfile = false;
            renderProfileModal();
            return;
        }
        var avPick = ev.target.closest("[data-av-pick]");
        if (avPick) {
            chosenAvatar = avPick.getAttribute("data-av-pick");
            var allAv = document.querySelectorAll("[data-av-pick]");
            for (var ai = 0; ai < allAv.length; ai++) { allAv[ai].classList.toggle("sel", allAv[ai] === avPick); }
            return;
        }
        var delProf = ev.target.closest("[data-prof-del]");
        if (delProf) {
            var dn = delProf.getAttribute("data-prof-del");
            if (Object.keys(PROFILES.profiles).length > 1) {
                delete PROFILES.profiles[dn];
                if (PROFILES.active === dn) { PROFILES.active = Object.keys(PROFILES.profiles)[0]; }
                if (window.chrome && window.chrome.webview) { window.chrome.webview.postMessage("HYDRA_PROFILE_DELETE:" + dn); }
                render();
            }
            return;
        }
        var swProf = ev.target.closest("[data-prof-switch]");
        if (swProf) {
            if (managingProfiles) { return; }
            var sn = swProf.getAttribute("data-prof-switch");
            PROFILES.active = sn;
            PROMPT_SIGNIN = false;
            profOv.classList.remove("open");
            if (window.chrome && window.chrome.webview) {
                window.chrome.webview.postMessage("HYDRA_PROFILE_PROMPT_DONE");
                window.chrome.webview.postMessage("HYDRA_PROFILE_SWITCH:" + sn);
            }
            render();
            return;
        }
        if (ev.target && ev.target.id === "newProfBtn") {
            var inp = document.getElementById("newProfInput");
            var nn = (inp && inp.value || "").trim();
            if (nn) {
                if (!PROFILES.profiles[nn]) {
                    var cols = ["#38bdf8", "#f43f5e", "#2ee58a", "#a855f7", "#fbc500", "#fb923c", "#22d3ee", "#f59e0b"];
                    PROFILES.profiles[nn] = {
                        color: cols[Object.keys(PROFILES.profiles).length % cols.length],
                        avatar: chosenAvatar,
                        favorites: []
                    };
                }
                PROFILES.active = nn;
                creatingProfile = false;
                PROMPT_SIGNIN = false;
                profOv.classList.remove("open");
                if (window.chrome && window.chrome.webview) {
                    window.chrome.webview.postMessage("HYDRA_PROFILE_PROMPT_DONE");
                    window.chrome.webview.postMessage("HYDRA_PROFILE_CREATE:" + JSON.stringify({ name: nn, avatar: chosenAvatar }));
                }
                render();
            }
            return;
        }
        var pStep = ev.target.closest("[data-prog-adj]");
        if (pStep) {
            var box = pStep.closest("[data-prog-title]");
            if (box) {
                var pTitle = box.getAttribute("data-prog-title");
                var pPkg = box.getAttribute("data-prog-pkg");
                var pRank = box.getAttribute("data-prog-rank");
                var it = findItem(pPkg, pRank, pTitle) || { title: pTitle, pkg: pPkg, rank: pRank, type: "Show" };
                var prof = getActiveProf();
                if (!prof.progress) { prof.progress = {}; }
                var pKey = normTitle(pTitle) || (pTitle || "").trim().toLowerCase();
                var act = pStep.getAttribute("data-prog-adj");
                if (act === "del") {
                    delete prof.progress[pKey];
                    if (window.chrome && window.chrome.webview) { window.chrome.webview.postMessage("HYDRA_PROGRESS_DEL:" + pKey); }
                } else {
                    var cur = prof.progress[pKey] || {
                        title: it.title, season: 1, episode: 1, url: "",
                        poster: it.poster || "", year: it.year || "", accent: it.accent || "#38bdf8",
                        pkg: it.pkg || "all", rank: it.rank || 1, platform: it.platform || "TV", desc: it.desc || "", type: "Show"
                    };
                    var parts = act.split(":");
                    var delta = parseInt(parts[1], 10) || 0;
                    if (parts[0] === "s") { cur.season = Math.max(1, Math.min(99, (cur.season || 1) + delta)); }
                    if (parts[0] === "e") { cur.episode = Math.max(1, Math.min(999, (cur.episode || 1) + delta)); }
                    cur.updatedAt = Math.floor(Date.now() / 1000);
                    prof.progress[pKey] = cur;
                    if (window.chrome && window.chrome.webview) { window.chrome.webview.postMessage("HYDRA_PROGRESS_SET:" + JSON.stringify(cur)); }
                }
                render();
                var cardRef = document.querySelector('.card[data-title="' + pTitle.replace(/"/g, '\\"') + '"]');
                if (cardRef) { showSidebar(cardRef); }
            }
            return;
        }
        var favEl = ev.target.closest("[data-fav-title]");
        if (favEl) {
            var it = findItem(favEl.getAttribute("data-fav-pkg"), favEl.getAttribute("data-fav-rank"), favEl.getAttribute("data-fav-title"));
            toggleFavItem(it);
            return;
        }
        var dsFavEl = ev.target.closest("[data-ds-fav-title]");
        if (dsFavEl) {
            var it2 = findItem(dsFavEl.getAttribute("data-ds-fav-pkg"), dsFavEl.getAttribute("data-ds-fav-rank"), dsFavEl.getAttribute("data-ds-fav-title"));
            toggleFavItem(it2);
            dsFavEl.classList.toggle("on", it2 ? isFav(it2) : false);
            return;
        }
        var pNavBtn = ev.target.closest(".page-nav[data-page-scroll]");
        if (pNavBtn) {
            triggerPageNav(pNavBtn);
            return;
        }
        var scrollBtn = ev.target.closest("[data-scroll]");
        if (scrollBtn) { clearFill(); triggerRowNav(scrollBtn); return; }
        var moreBtn = ev.target.closest("[data-more]");
        if (moreBtn) { clearFill(); triggerMore(moreBtn); return; }
        var dsWatch = ev.target.closest("[data-watch]");
        if (dsWatch) { clearFill(); watchTitle(dsWatch.getAttribute("data-watch"), dsWatch, ev); return; }
        var card = ev.target.closest(".card");
        if (card) { clearFill(); watchTitle(card.getAttribute("data-title"), card, ev); return; }
        var pBtn = ev.target.closest("[data-pkg]");
        if (pBtn) { hideSidebar(); activePkg = pBtn.getAttribute("data-pkg"); render(); return; }
        var tBtn = ev.target.closest("[data-type]");
        if (tBtn) {
            hideSidebar();
            activeType = tBtn.getAttribute("data-type");
            var allT = document.querySelectorAll("[data-type]");
            for (var i = 0; i < allT.length; i++) { allT[i].classList.toggle("active", allT[i] === tBtn); }
            if (INIT_STATE) {
        var sb = document.getElementById("searchBox");
        if (sb && query) { sb.value = query; }
        var allT = document.querySelectorAll("[data-type]");
        for (var ti = 0; ti < allT.length; ti++) {
            allT[ti].classList.toggle("active", allT[ti].getAttribute("data-type") === activeType);
        }
    }
    render();
    if (INIT_STATE) {
        requestAnimationFrame(function () {
            if (INIT_STATE.rowScrolls) {
                var rows = document.querySelectorAll(".row[data-row-pkg]");
                for (var i = 0; i < rows.length; i++) {
                    var pkg = rows[i].getAttribute("data-row-pkg");
                    if (INIT_STATE.rowScrolls[pkg]) { rows[i].scrollLeft = INIT_STATE.rowScrolls[pkg]; }
                }
            }
            if (INIT_STATE.scrollY) { window.scrollTo(0, INIT_STATE.scrollY); }
        });
    }
            return;
        }
        if (ev.target && ev.target.id === "refreshBtn") {
            hideSidebar();
            CATALOG = [];
            if (INIT_STATE) {
        var sb = document.getElementById("searchBox");
        if (sb && query) { sb.value = query; }
        var allT = document.querySelectorAll("[data-type]");
        for (var ti = 0; ti < allT.length; ti++) {
            allT[ti].classList.toggle("active", allT[ti].getAttribute("data-type") === activeType);
        }
    }
    render();
    if (INIT_STATE) {
        requestAnimationFrame(function () {
            if (INIT_STATE.rowScrolls) {
                var rows = document.querySelectorAll(".row[data-row-pkg]");
                for (var i = 0; i < rows.length; i++) {
                    var pkg = rows[i].getAttribute("data-row-pkg");
                    if (INIT_STATE.rowScrolls[pkg]) { rows[i].scrollLeft = INIT_STATE.rowScrolls[pkg]; }
                }
            }
            if (INIT_STATE.scrollY) { window.scrollTo(0, INIT_STATE.scrollY); }
        });
    }
            if (window.chrome && window.chrome.webview) {
                window.chrome.webview.postMessage("HYDRA_DISCOVER_REFRESH");
            }
        }
    });
    document.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" && ev.target && ev.target.id === "newProfInput") {
            var btn = document.getElementById("newProfBtn");
            if (btn) { btn.click(); }
        }
    });

    var hoverTimer = null;
    var hideTimer = null;
    var hoveredCard = null;
    var fillTimer = null;
    var fillTarget = null;
    var lastFillEv = null;

    var HOVER_FILL_SEL = ".watch-btn, .ds-watch, .row-nav, .page-nav, .more-card, .grid-more-wrap [data-more], .pill, .see-all, .fav-btn, .ds-fav, .ds-step, #profBtn, .po-del, .po-card, .po-btn, .po-av-opt, .kb-key";

    var clearFill = function () {
        if (fillTimer) { clearTimeout(fillTimer); fillTimer = null; }
        if (fillTarget) { fillTarget.classList.remove("filling"); fillTarget = null; }
    };

    document.addEventListener("click", clearFill, true);

    document.addEventListener("mousemove", function (ev) {
        if (fillTarget) { lastFillEv = ev; }
    });

    var startFill = function (el, ev) {
        if (!el || launching || el.classList.contains("busy")) { return; }
        fillTarget = el;
        lastFillEv = ev;
        void el.offsetWidth;
        el.classList.add("filling");
        var isWatch = el.classList.contains("watch-btn") || el.classList.contains("ds-watch");
        var isQuick = el.classList.contains("kb-key") || el.classList.contains("page-nav");
        var delay = isWatch ? 3000 : (isQuick ? 650 : 800);
        fillTimer = setTimeout(function () {
            if (fillTarget !== el || launching) { return; }
            clearFill();
            if (isWatch) {
                var title = el.getAttribute("data-watch");
                var hostCard = el.closest(".card");
                if (!title && hostCard) { title = hostCard.getAttribute("data-title"); }
                if (title) { watchTitle(title, hostCard || el, lastFillEv); }
            } else if (el.classList.contains("row-nav")) {
                triggerRowNav(el);
                startFill(el, lastFillEv);
            } else if (el.classList.contains("page-nav")) {
                triggerPageNav(el);
                startFill(el, lastFillEv);
            } else if (el.hasAttribute("data-more")) {
                triggerMore(el);
            } else {
                el.click();
                if (el.classList.contains("kb-key") && el.getAttribute("data-kb") === "back") {
                    var inpB = document.getElementById("newProfInput");
                    if (inpB && inpB.value.length) { startFill(el, lastFillEv); }
                }
            }
        }, delay);
    };

    document.addEventListener("mouseover", function (ev) {
        var fBtn = ev.target.closest(HOVER_FILL_SEL);
        if (fBtn !== fillTarget) {
            clearFill();
            if (fBtn) { startFill(fBtn, ev); }
        }
        if (ev.target.closest("#detailSidebar")) {
            if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
            return;
        }
        var card = ev.target.closest(".card");
        if (card === hoveredCard) { return; }
        if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; }
        if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
        hoveredCard = card;
        if (card) {
            hoverTimer = setTimeout(function () {
                if (hoveredCard === card) { showSidebar(card); }
            }, 320);
        } else if (activePkg === "__FAVS__") {
            var favFlat = (getActiveProf().favorites || []).filter(filterItem);
            if (!favFlat.length) {
                html = '<div class="loading">No favorites in this profile yet — click ♥ on any card to save it!</div>';
            } else {
                html = '<div class="grid" data-grid-pkg="__FAVS__">';
                for (var k = 0; k < favFlat.length; k++) { html += cardHtml(favFlat[k], true); }
                html += '</div>';
            }
        } else {
            hideTimer = setTimeout(hideSidebar, 160);
        }
    });
    document.addEventListener("mouseout", function (ev) {
        var rel = ev.relatedTarget;
        if (fillTarget && (!rel || !fillTarget.contains(rel))) { clearFill(); }
        if (rel && (sidebar.contains(rel) || (hoveredCard && hoveredCard.contains(rel)))) { return; }
        if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; }
        if (!rel || (!rel.closest(".card") && !sidebar.contains(rel))) {
            hoveredCard = null;
            if (hideTimer) { clearTimeout(hideTimer); }
            hideTimer = setTimeout(hideSidebar, 160);
        }
    });

    document.getElementById("searchBox").addEventListener("input", function (ev) {
        query = (ev.target.value || "").trim().toLowerCase();
        if (INIT_STATE) {
        var sb = document.getElementById("searchBox");
        if (sb && query) { sb.value = query; }
        var allT = document.querySelectorAll("[data-type]");
        for (var ti = 0; ti < allT.length; ti++) {
            allT[ti].classList.toggle("active", allT[ti].getAttribute("data-type") === activeType);
        }
    }
    render();
    if (INIT_STATE) {
        requestAnimationFrame(function () {
            if (INIT_STATE.rowScrolls) {
                var rows = document.querySelectorAll(".row[data-row-pkg]");
                for (var i = 0; i < rows.length; i++) {
                    var pkg = rows[i].getAttribute("data-row-pkg");
                    if (INIT_STATE.rowScrolls[pkg]) { rows[i].scrollLeft = INIT_STATE.rowScrolls[pkg]; }
                }
            }
            if (INIT_STATE.scrollY) { window.scrollTo(0, INIT_STATE.scrollY); }
        });
    }
    });

    window.__setDiscoverCatalog = function (data) {
        CATALOG = data || [];
        if (INIT_STATE) {
        var sb = document.getElementById("searchBox");
        if (sb && query) { sb.value = query; }
        var allT = document.querySelectorAll("[data-type]");
        for (var ti = 0; ti < allT.length; ti++) {
            allT[ti].classList.toggle("active", allT[ti].getAttribute("data-type") === activeType);
        }
    }
    render();
    if (INIT_STATE) {
        requestAnimationFrame(function () {
            if (INIT_STATE.rowScrolls) {
                var rows = document.querySelectorAll(".row[data-row-pkg]");
                for (var i = 0; i < rows.length; i++) {
                    var pkg = rows[i].getAttribute("data-row-pkg");
                    if (INIT_STATE.rowScrolls[pkg]) { rows[i].scrollLeft = INIT_STATE.rowScrolls[pkg]; }
                }
            }
            if (INIT_STATE.scrollY) { window.scrollTo(0, INIT_STATE.scrollY); }
        });
    }
    };

    window.__appendDiscoverItems = function (pkg, newItems, endCursor, hasNext) {
        for (var i = 0; i < CATALOG.length; i++) {
            if (CATALOG[i].pkg !== pkg) { continue; }
            var sec = CATALOG[i];
            sec.endCursor = endCursor;
            sec.hasNext = hasNext;
            for (var j = 0; j < newItems.length; j++) { sec.items.push(newItems[j]); }
            var filtered = newItems.filter(filterItem);
            var row = document.querySelector('.row[data-row-pkg="' + pkg + '"]');
            if (row) {
                var moreEl = row.querySelector('[data-more="' + pkg + '"]');
                var frag = document.createElement("div");
                var html = "";
                for (var k = 0; k < filtered.length; k++) { html += cardHtml(filtered[k], false); }
                frag.innerHTML = html;
                while (frag.firstChild) {
                    if (moreEl) { row.insertBefore(frag.firstChild, moreEl); }
                    else { row.appendChild(frag.firstChild); }
                }
                if (moreEl) {
                    if (hasNext) {
                        moreEl.classList.remove("busy");
                        moreEl.innerHTML = '<span style="font-size:22px">+</span><span>Show more</span>';
                    } else {
                        moreEl.remove();
                    }
                }
                return;
            }
            var grid = document.querySelector('.grid[data-grid-pkg="' + pkg + '"]');
            if (grid) {
                var frag = document.createElement("div");
                var html = "";
                for (var k = 0; k < filtered.length; k++) { html += cardHtml(filtered[k], false); }
                frag.innerHTML = html;
                while (frag.firstChild) { grid.appendChild(frag.firstChild); }
                var gMore = document.querySelector('.grid-more-wrap [data-more="' + pkg + '"]');
                if (gMore) {
                    if (hasNext) {
                        gMore.classList.remove("busy");
                        gMore.textContent = "+ Load more from " + sec.name;
                    } else {
                        gMore.parentNode.remove();
                    }
                }
                return;
            }
        }
    };

    if (INIT_STATE) {
        var sb = document.getElementById("searchBox");
        if (sb && query) { sb.value = query; }
        var allT = document.querySelectorAll("[data-type]");
        for (var ti = 0; ti < allT.length; ti++) {
            allT[ti].classList.toggle("active", allT[ti].getAttribute("data-type") === activeType);
        }
    }
    render();
    if (PROMPT_SIGNIN) {
        renderProfileModal();
        document.getElementById("profileOverlay").classList.add("open");
    }
    if (INIT_STATE) {
        requestAnimationFrame(function () {
            if (INIT_STATE.rowScrolls) {
                var rows = document.querySelectorAll(".row[data-row-pkg]");
                for (var i = 0; i < rows.length; i++) {
                    var pkg = rows[i].getAttribute("data-row-pkg");
                    if (INIT_STATE.rowScrolls[pkg]) { rows[i].scrollLeft = INIT_STATE.rowScrolls[pkg]; }
                }
            }
            if (INIT_STATE.scrollY) { window.scrollTo(0, INIT_STATE.scrollY); }
        });
    }
})();
</script></body></html>
"""


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _system_idle_seconds() -> float:
    """Seconds since last keyboard/mouse input (also advances across sleep)."""
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    tick_now = ctypes.windll.kernel32.GetTickCount()
    elapsed_ms = (tick_now - lii.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def _enable_dark_titlebar(hwnd: int) -> None:
    try:
        val = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win10 20H1+ / Win11)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd), 20, ctypes.byref(val), ctypes.sizeof(val)
        )
    except Exception:
        pass


def _cleanup_stale_temp_dirs() -> None:
    """Remove any leftover hydra_wv2_* profile dirs from previous runs."""
    tmp_root = tempfile.gettempdir()
    try:
        for entry in os.scandir(tmp_root):
            if entry.is_dir() and entry.name.startswith("hydra_wv2_"):
                shutil.rmtree(entry.path, ignore_errors=True)
    except Exception:
        pass


def host_allowed(url_str: str) -> bool:
    """Top-level navigation is allowed only for configured stream domains and subdomains."""
    try:
        parsed = urlparse(url_str)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return any(host == ah or host.endswith("." + ah) for ah in ALLOWED_HOSTS)


def request_is_blocked(url_str: str) -> bool:
    """True when the URL matches a known ad/pop-up/analytics endpoint."""
    return bool(_BLOCKED_RE.search(url_str.lower()))


def _scheme_of(url_str: str) -> str:
    idx = url_str.find(":")
    return url_str[:idx].lower() if idx > 0 else ""


def _rounded_path(rect: RectangleF, radius: float) -> GraphicsPath:
    path = GraphicsPath()
    d = max(1.0, radius * 2.0)
    path.AddArc(rect.X, rect.Y, d, d, 180, 90)
    path.AddArc(rect.Right - d, rect.Y, d, d, 270, 90)
    path.AddArc(rect.Right - d, rect.Bottom - d, d, d, 0, 90)
    path.AddArc(rect.X, rect.Bottom - d, d, d, 90, 90)
    path.CloseFigure()
    return path


def _create_app_icon() -> Icon | None:
    """Create a sleek dark crimson/play icon in memory for the titlebar."""
    try:
        bmp = Bitmap(32, 32)
        g = System.Drawing.Graphics.FromImage(bmp)
        g.SmoothingMode = SmoothingMode.AntiAlias
        g.Clear(Color.Transparent)

        bg_rect = RectangleF(1.0, 1.0, 30.0, 30.0)
        path = _rounded_path(bg_rect, 8.0)
        g.FillPath(SolidBrush(Color.FromArgb(20, 24, 32)), path)
        g.DrawPath(Pen(Color.FromArgb(185, 48, 42), 1.8), path)

        tri = System.Array[PointF]([
            PointF(12.0, 9.5),
            PointF(23.0, 16.0),
            PointF(12.0, 22.5),
        ])
        g.FillPolygon(SolidBrush(Color.FromArgb(235, 72, 66)), tri)
        g.Dispose()
        return Icon.FromHandle(bmp.GetHicon())
    except Exception:
        return None


def _draw_vector_icon(g, kind: str, cx: float, cy: float, color: Color, scale: float = 1.45) -> None:
    """Draw crisp vector icons for navbar buttons."""
    pen = Pen(color, 1.55 * scale)
    pen.StartCap = LineCap.Round
    pen.EndCap = LineCap.Round
    pen.LineJoin = LineJoin.Round
    s = scale

    if kind == "back":
        g.DrawLine(pen, cx + 5.0 * s, cy, cx - 5.0 * s, cy)
        g.DrawLine(pen, cx - 5.0 * s, cy, cx - 1.0 * s, cy - 4.0 * s)
        g.DrawLine(pen, cx - 5.0 * s, cy, cx - 1.0 * s, cy + 4.0 * s)
    elif kind == "forward":
        g.DrawLine(pen, cx - 5.0 * s, cy, cx + 5.0 * s, cy)
        g.DrawLine(pen, cx + 5.0 * s, cy, cx + 1.0 * s, cy - 4.0 * s)
        g.DrawLine(pen, cx + 5.0 * s, cy, cx + 1.0 * s, cy + 4.0 * s)
    elif kind == "reload":
        g.DrawArc(pen, cx - 5.2 * s, cy - 5.2 * s, 10.4 * s, 10.4 * s, 35.0, 275.0)
        g.DrawLine(pen, cx + 4.2 * s, cy - 5.4 * s, cx + 5.2 * s, cy - 2.0 * s)
        g.DrawLine(pen, cx + 1.8 * s, cy - 2.0 * s, cx + 5.2 * s, cy - 2.0 * s)
    elif kind == "home":
        pts = System.Array[PointF]([
            PointF(cx - 5.5 * s, cy - 0.8 * s),
            PointF(cx, cy - 5.5 * s),
            PointF(cx + 5.5 * s, cy - 0.8 * s),
            PointF(cx + 4.5 * s, cy - 0.8 * s),
            PointF(cx + 4.5 * s, cy + 5.2 * s),
            PointF(cx + 1.6 * s, cy + 5.2 * s),
            PointF(cx + 1.6 * s, cy + 1.6 * s),
            PointF(cx - 1.6 * s, cy + 1.6 * s),
            PointF(cx - 1.6 * s, cy + 5.2 * s),
            PointF(cx - 4.5 * s, cy + 5.2 * s),
            PointF(cx - 4.5 * s, cy - 0.8 * s),
        ])
        g.DrawPolygon(pen, pts)
    elif kind == "link_off":
        g.DrawArc(pen, cx - 6.0 * s, cy - 2.2 * s, 5.2 * s, 5.2 * s, 110.0, 220.0)
        g.DrawArc(pen, cx + 0.8 * s, cy - 3.2 * s, 5.2 * s, 5.2 * s, -70.0, 220.0)
        g.DrawLine(pen, cx - 5.0 * s, cy - 5.2 * s, cx + 5.0 * s, cy + 4.8 * s)
    elif kind == "gear":
        g.DrawEllipse(pen, cx - 2.6 * s, cy - 2.6 * s, 5.2 * s, 5.2 * s)
        g.DrawEllipse(pen, cx - 5.2 * s, cy - 5.2 * s, 10.4 * s, 10.4 * s)
        for i in range(8):
            ang = i * (math.pi / 4.0)
            x1 = cx + math.cos(ang) * 5.0 * s
            y1 = cy + math.sin(ang) * 5.0 * s
            x2 = cx + math.cos(ang) * 6.8 * s
            y2 = cy + math.sin(ang) * 6.8 * s
            g.DrawLine(pen, x1, y1, x2, y2)
    elif kind == "fullscreen":
        g.DrawLine(pen, cx - 5.2 * s, cy - 2.0 * s, cx - 5.2 * s, cy - 5.2 * s)
        g.DrawLine(pen, cx - 5.2 * s, cy - 5.2 * s, cx - 2.0 * s, cy - 5.2 * s)
        g.DrawLine(pen, cx + 2.0 * s, cy - 5.2 * s, cx + 5.2 * s, cy - 5.2 * s)
        g.DrawLine(pen, cx + 5.2 * s, cy - 5.2 * s, cx + 5.2 * s, cy - 2.0 * s)
        g.DrawLine(pen, cx - 5.2 * s, cy + 2.0 * s, cx - 5.2 * s, cy + 5.2 * s)
        g.DrawLine(pen, cx - 5.2 * s, cy + 5.2 * s, cx - 2.0 * s, cy + 5.2 * s)
        g.DrawLine(pen, cx + 2.0 * s, cy + 5.2 * s, cx + 5.2 * s, cy + 5.2 * s)
        g.DrawLine(pen, cx + 5.2 * s, cy + 5.2 * s, cx + 5.2 * s, cy + 2.0 * s)
    elif kind == "spark":
        pts = System.Array[PointF]([
            PointF(cx, cy - 6.0 * s),
            PointF(cx + 1.8 * s, cy - 1.8 * s),
            PointF(cx + 6.0 * s, cy),
            PointF(cx + 1.8 * s, cy + 1.8 * s),
            PointF(cx, cy + 6.0 * s),
            PointF(cx - 1.8 * s, cy + 1.8 * s),
            PointF(cx - 6.0 * s, cy),
            PointF(cx - 1.8 * s, cy - 1.8 * s),
        ])
        g.DrawPolygon(pen, pts)


def _dispose_gdi(*objs) -> None:
    """Safely dispose temporary GDI+ objects created during OnPaint."""
    for obj in objs:
        if obj is not None:
            try:
                obj.Dispose()
            except Exception:
                pass


class _HoverDwell:
    """Reusable hover-to-click dwell timer & fill progress (0.0..1.0) for WinForms controls."""

    def __init__(self, control: Control, dwell_ms: int, on_fire) -> None:
        self.control = control
        self.dwell_ms = max(250, dwell_ms)
        self.on_fire = on_fire
        self.progress = 0.0
        self.active = False
        self._last_mono = 0.0
        self._timer = WinTimer()
        self._timer.Interval = 30
        self._timer.Tick += self._on_tick

    def start(self) -> None:
        self.progress = 0.0
        self.active = True
        self._last_mono = time.monotonic()
        self._timer.Start()
        self.control.Invalidate()

    def stop(self) -> None:
        if not self.active and self.progress == 0.0:
            return
        self.active = False
        self.progress = 0.0
        self._timer.Stop()
        self.control.Invalidate()

    def _on_tick(self, _s, _e) -> None:
        if not self.active:
            self._timer.Stop()
            return
        now = time.monotonic()
        dt_ms = (now - self._last_mono) * 1000.0
        self._last_mono = now
        self.progress = min(1.0, self.progress + dt_ms / self.dwell_ms)
        self.control.Invalidate()
        if self.progress >= 1.0:
            self.active = False
            self.progress = 0.0
            self._timer.Stop()
            self.control.Invalidate()
            self.on_fire()


class PillButton(Control):
    """Anti-aliased rounded button with optional vector icon and smooth hover/press."""

    def __init__(
        self,
        text: str,
        width: int,
        height: int = 30,
        radius: float = 7.0,
        icon_kind: str | None = None,
    ) -> None:
        super().__init__()
        self.SetStyle(
            ControlStyles.AllPaintingInWmPaint
            | ControlStyles.UserPaint
            | ControlStyles.OptimizedDoubleBuffer
            | ControlStyles.ResizeRedraw,
            True,
        )
        self.Text = text
        self.Size = Size(width, height)
        self.BackColor = Color.FromArgb(16, 18, 24)
        self.Cursor = Cursors.Hand
        self._radius = radius
        self._icon_kind = icon_kind
        self._hovered = False
        self._pressed = False
        self._enabled_ui = True
        self._glow_active = False
        self._glow_angle = 0.0
        self._glow_phase = 0.0
        self._glow_timer = WinTimer()
        self._glow_timer.Interval = 35
        self._glow_timer.Tick += self._on_glow_tick
        self._on_click = None
        self._dwell = _HoverDwell(self, 750, self._fire_dwell)

        self.bg_normal = Color.FromArgb(16, 18, 24)
        self.bg_hover = Color.FromArgb(32, 38, 49)
        self.bg_press = Color.FromArgb(40, 47, 60)
        self.border_color = Color.Transparent
        self.fg_color = Color.FromArgb(216, 219, 226)
        self.fg_disabled = Color.FromArgb(78, 86, 102)
        self.Font = Font("Segoe UI", 9.0, FontStyle.Regular)

        self.Paint += self._on_paint
        self.MouseEnter += self._on_enter
        self.MouseLeave += self._on_leave
        self.MouseDown += self._on_down
        self.MouseUp += self._on_up

    def set_click(self, fn) -> None:
        self._on_click = fn

    def _fire_dwell(self) -> None:
        if self._enabled_ui and self._on_click:
            self._on_click()

    def set_enabled_ui(self, enabled: bool) -> None:
        if not enabled:
            self._dwell.stop()
        if self._enabled_ui != enabled:
            self._enabled_ui = enabled
            self.Cursor = Cursors.Hand if enabled else Cursors.Default
            self.Invalidate()

    def set_glow(self, active: bool) -> None:
        if self._glow_active == active:
            return
        self._glow_active = active
        if active:
            self._glow_phase = 0.0
            self._glow_timer.Start()
        else:
            self._glow_timer.Stop()
        self.Invalidate()

    def _on_glow_tick(self, _s, _e) -> None:
        self._glow_angle = (self._glow_angle + 4.5) % 360.0
        self._glow_phase = (self._glow_phase + 0.08) % (2.0 * math.pi)
        self.Invalidate()

    def _on_enter(self, _s, _e) -> None:
        if not self._enabled_ui or self._hovered:
            return
        self._hovered = True
        if self._on_click:
            self._dwell.start()
        self.Invalidate()

    def _on_leave(self, _s, _e) -> None:
        self._dwell.stop()
        if not self._hovered and not self._pressed:
            return
        self._hovered = False
        self._pressed = False
        self.Invalidate()

    def _on_down(self, _s, _e) -> None:
        if not self._enabled_ui:
            return
        self._dwell.stop()
        self._pressed = True
        self.Invalidate()

    def _on_up(self, _s, e) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self.Invalidate()
        if self._enabled_ui and was_pressed and self.ClientRectangle.Contains(e.Location) and self._on_click:
            self._on_click()

    def _on_paint(self, _s, e) -> None:
        g = e.Graphics
        g.Clear(self.BackColor)
        g.SmoothingMode = SmoothingMode.AntiAlias
        if not self._enabled_ui:
            bg = self.bg_normal
        else:
            bg = self.bg_press if self._pressed else (self.bg_hover if self._hovered else self.bg_normal)
        rect = RectangleF(0.5, 0.5, self.Width - 1.5, self.Height - 1.5)
        path = _rounded_path(rect, self._radius)
        bg_brush = SolidBrush(bg)
        try:
            g.FillPath(bg_brush, path)
            if self._dwell.progress > 0.01 and self._enabled_ui:
                fill_col = Color.FromArgb(110, 244, 63, 94) if self.bg_normal.R > 100 else Color.FromArgb(95, 59, 130, 246)
                dwell_br = SolidBrush(fill_col)
                saved_clip = g.Clip
                try:
                    g.SetClip(path)
                    g.FillRectangle(dwell_br, 0.5, 0.5, (self.Width - 1.5) * self._dwell.progress, self.Height - 1.5)
                finally:
                    g.Clip = saved_clip
                    dwell_br.Dispose()
        finally:
            bg_brush.Dispose()
        if self.border_color != Color.Transparent:
            border_pen = Pen(self.border_color, 1.0)
            try:
                g.DrawPath(border_pen, path)
            finally:
                border_pen.Dispose()
        path.Dispose()
        if self._glow_active:
            intensity = 0.5 - 0.5 * math.cos(self._glow_phase)
            if intensity > 0.02:
                a_border = int(255 * intensity)
                a_halo = int(85 * intensity)
                inner = RectangleF(1.2, 1.2, self.Width - 2.8, self.Height - 2.8)
                inner_path = _rounded_path(inner, max(1.0, self._radius - 0.5))
                blend = ColorBlend()
                blend.Positions = System.Array[System.Single]([0.0, 0.25, 0.5, 0.75, 1.0])
                blend.Colors = System.Array[Color]([
                    Color.FromArgb(a_border, 66, 133, 244),   # Google Blue
                    Color.FromArgb(a_border, 234, 67, 53),    # Google Red
                    Color.FromArgb(a_border, 251, 188, 5),    # Google Yellow
                    Color.FromArgb(a_border, 52, 168, 83),    # Google Green
                    Color.FromArgb(a_border, 66, 133, 244),   # Wrap back to Blue
                ])
                brush = LinearGradientBrush(inner, Color.White, Color.White, float(self._glow_angle))
                brush.InterpolationColors = blend
                halo_blend = ColorBlend()
                halo_blend.Positions = blend.Positions
                halo_blend.Colors = System.Array[Color]([
                    Color.FromArgb(a_halo, 66, 133, 244),
                    Color.FromArgb(a_halo, 234, 67, 53),
                    Color.FromArgb(a_halo, 251, 188, 5),
                    Color.FromArgb(a_halo, 52, 168, 83),
                    Color.FromArgb(a_halo, 66, 133, 244),
                ])
                halo_brush = LinearGradientBrush(inner, Color.White, Color.White, float(self._glow_angle))
                halo_brush.InterpolationColors = halo_blend
                halo_pen = Pen(halo_brush, 3.4)
                border_glow_pen = Pen(brush, 1.65)
                try:
                    g.DrawPath(halo_pen, inner_path)
                    g.DrawPath(border_glow_pen, inner_path)
                finally:
                    _dispose_gdi(halo_pen, border_glow_pen, halo_brush, brush, inner_path)

        fg = self.fg_color if self._enabled_ui else self.fg_disabled
        if self._icon_kind and not self.Text:
            _draw_vector_icon(g, self._icon_kind, self.Width / 2.0, self.Height / 2.0, fg)
        elif self._icon_kind and self.Text:
            _draw_vector_icon(g, self._icon_kind, 21.0, self.Height / 2.0, fg)
            t_rect = RectangleF(35.0, 0.0, self.Width - 41.0, float(self.Height))
            fmt = StringFormat()
            fmt.FormatFlags = fmt.FormatFlags | StringFormatFlags.NoWrap
            fmt.Alignment = StringAlignment.Center
            fmt.LineAlignment = StringAlignment.Center
            fg_brush = SolidBrush(fg)
            try:
                g.DrawString(self.Text, self.Font, fg_brush, t_rect, fmt)
            finally:
                _dispose_gdi(fg_brush, fmt)
        else:
            fmt = StringFormat()
            fmt.Alignment = StringAlignment.Center
            fmt.LineAlignment = StringAlignment.Center
            fg_brush = SolidBrush(fg)
            try:
                g.DrawString(self.Text, self.Font, fg_brush, rect, fmt)
            finally:
                _dispose_gdi(fg_brush, fmt)


class StatusBadge(Control):
    """LIVE/SEVERED pill + animated deflecting shield sprite + counters + Shield Active pill."""

    def __init__(self) -> None:
        super().__init__()
        self.SetStyle(
            ControlStyles.AllPaintingInWmPaint
            | ControlStyles.UserPaint
            | ControlStyles.OptimizedDoubleBuffer
            | ControlStyles.ResizeRedraw,
            True,
        )
        self.Size = Size(346, 30)
        self.BackColor = Color.FromArgb(16, 18, 24)
        self.severed = False
        self.popups = 0
        self.ads = 0
        self._pill_font = Font("Segoe UI", 8.5, FontStyle.Bold)
        self._num_font = Font("Segoe UI", 9.0, FontStyle.Bold)
        self._count_font = Font("Segoe UI", 9.0, FontStyle.Regular)
        self._tag_font = Font("Segoe UI", 8.0, FontStyle.Regular)

        # Shield deflect sprite animation state (0.0 = idle, >0 = animating)
        self._anim_progress = 0.0
        self._anim_timer = WinTimer()
        self._anim_timer.Interval = 30
        self._anim_timer.Tick += self._on_anim_tick

        self.Paint += self._on_paint

    def update_state(self, severed: bool, popups: int, ads: int) -> None:
        blocked_increased = (popups > self.popups) or (ads > self.ads)
        if (self.severed, self.popups, self.ads) == (severed, popups, ads):
            return
        self.severed = severed
        self.popups = popups
        self.ads = ads
        if blocked_increased and not severed:
            self.trigger_deflect()
        self.Invalidate()

    def trigger_deflect(self) -> None:
        self._anim_progress = 0.01
        if not self._anim_timer.Enabled:
            self._anim_timer.Start()

    def _on_anim_tick(self, _s, _e) -> None:
        self._anim_progress += 0.075
        if self._anim_progress >= 1.0:
            self._anim_progress = 0.0
            self._anim_timer.Stop()
        self.Invalidate()

    def _draw_shield(self, g, cx: float, cy: float) -> None:
        p = self._anim_progress
        pulse = 1.0
        if p > 0.22:
            pulse = 1.0 + 0.14 * math.sin(min(1.0, (p - 0.22) / 0.78) * math.pi)

        s = 7.2 * pulse
        pts = System.Array[PointF]([
            PointF(cx, cy - s),
            PointF(cx + s * 0.85, cy - s * 0.58),
            PointF(cx + s * 0.72, cy + s * 0.25),
            PointF(cx, cy + s * 1.02),
            PointF(cx - s * 0.72, cy + s * 0.25),
            PointF(cx - s * 0.85, cy - s * 0.58),
        ])

        if p > 0.0:
            flash = math.sin(min(1.0, p) * math.pi)
            r = int(148 + (56 - 148) * flash)
            gr = int(156 + (235 - 156) * flash)
            b = int(170 + (175 - 170) * flash)
            stroke = Color.FromArgb(r, gr, b)
            fill_a = int(75 * flash)
            g.FillPolygon(SolidBrush(Color.FromArgb(fill_a, 56, 235, 175)), pts)
        else:
            stroke = Color.FromArgb(148, 156, 170) if not self.severed else Color.FromArgb(220, 96, 96)

        pen = Pen(stroke, 1.45)
        pen.LineJoin = LineJoin.Round
        g.DrawPolygon(pen, pts)

        # Incoming orb -> deflect ripple + sparks
        if 0.0 < p < 0.30:
            t = p / 0.30
            ox = (cx - 12.0) + 10.5 * t
            oy = (cy - 9.0) + 7.5 * t
            g.FillEllipse(SolidBrush(Color.FromArgb(255, 195, 75)), RectangleF(ox - 2.0, oy - 2.0, 4.0, 4.0))
        elif p >= 0.25:
            t = (p - 0.25) / 0.75
            alpha = max(0, int(220 * (1.0 - t)))
            arc_r = 6.0 + 9.0 * t
            arc_pen = Pen(Color.FromArgb(alpha, 90, 240, 190), 1.4)
            arc_pen.StartCap = LineCap.Round
            arc_pen.EndCap = LineCap.Round
            g.DrawArc(arc_pen, cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0, 150.0, 95.0)
            for ang_deg in (165.0, 200.0, 232.0):
                rad = math.radians(ang_deg)
                dist = 5.5 + 8.5 * t
                sx = cx + math.cos(rad) * dist
                sy = cy + math.sin(rad) * dist
                g.FillEllipse(
                    SolidBrush(Color.FromArgb(alpha, 255, 205, 95)),
                    RectangleF(sx - 1.3, sy - 1.3, 2.6, 2.6),
                )

    def _on_paint(self, _s, e) -> None:
        g = e.Graphics
        g.SmoothingMode = SmoothingMode.AntiAlias

        # 1. LIVE / SEVERED pill
        if self.severed:
            pill_bg = Color.FromArgb(45, 18, 21)
            pill_border = Color.FromArgb(158, 48, 52)
            dot_fg = Color.FromArgb(255, 92, 92)
            label = "● SEVERED"
            pill_w = 82.0
        else:
            pill_bg = Color.FromArgb(14, 44, 29)
            pill_border = Color.FromArgb(31, 122, 77)
            dot_fg = Color.FromArgb(46, 229, 138)
            label = "● LIVE"
            pill_w = 64.0

        pill_rect = RectangleF(1.0, 3.0, pill_w, self.Height - 6.0)
        path = _rounded_path(pill_rect, 12.0)
        pill_bg_br = SolidBrush(pill_bg)
        pill_pen = Pen(pill_border, 1.0)
        dot_br = SolidBrush(dot_fg)
        c_fmt = StringFormat()
        c_fmt.Alignment = StringAlignment.Center
        c_fmt.LineAlignment = StringAlignment.Center
        l_fmt = StringFormat(StringFormat.GenericTypographic)
        l_fmt.FormatFlags = l_fmt.FormatFlags | StringFormatFlags.NoWrap
        l_fmt.Alignment = StringAlignment.Near
        l_fmt.LineAlignment = StringAlignment.Center
        bright = SolidBrush(Color.FromArgb(232, 236, 244))
        muted = SolidBrush(Color.FromArgb(142, 151, 168))
        tag_bg_br = SolidBrush(Color.FromArgb(27, 32, 41))
        tag_pen = Pen(Color.FromArgb(44, 51, 64), 1.0)
        tag_fg_br = SolidBrush(Color.FromArgb(154, 163, 180))
        tag_path = None
        try:
            g.FillPath(pill_bg_br, path)
            g.DrawPath(pill_pen, path)
            g.DrawString(label, self._pill_font, dot_br, pill_rect, c_fmt)

            # 2. Animated shield icon
            shield_cx = pill_w + 15.0
            self._draw_shield(g, shield_cx, self.Height / 2.0)

            # 3. Counters: "0 Pop-ups · 1 Ad Blocked"
            ad_word = "Ad" if self.ads == 1 else "Ads"
            pop_word = "Pop-up" if self.popups == 1 else "Pop-ups"
            x = shield_cx + 12.0
            segments = [
                (str(self.popups), self._num_font, bright),
                (f" {pop_word} · ", self._count_font, muted),
                (str(self.ads), self._num_font, bright),
                (f" {ad_word} Blocked", self._count_font, muted),
            ]
            for txt, fnt, br in segments:
                sz = g.MeasureString(txt, fnt, 300, l_fmt)
                w = sz.Width + 2.0
                g.DrawString(txt, fnt, br, RectangleF(x, 0.0, w + 8.0, float(self.Height)), l_fmt)
                x += sz.Width + 1.0

            # 4. "Shield Active" subtle tag pill
            tag_text = "Severed" if self.severed else "Shield Active"
            tag_w = 76.0 if not self.severed else 60.0
            tag_x = min(x + 6.0, self.Width - tag_w - 2.0)
            tag_rect = RectangleF(tag_x, 4.0, tag_w, self.Height - 8.0)
            tag_path = _rounded_path(tag_rect, 10.0)
            g.FillPath(tag_bg_br, tag_path)
            g.DrawPath(tag_pen, tag_path)
            g.DrawString(tag_text, self._tag_font, tag_fg_br, tag_rect, c_fmt)
        finally:
            _dispose_gdi(path, pill_bg_br, pill_pen, dot_br, c_fmt, l_fmt, bright, muted, tag_path, tag_bg_br, tag_pen, tag_fg_br)


class DarkToggle(Control):
    """Sleek pill toggle switch with stopwatch icon and label."""

    def __init__(self, text: str, checked: bool = True) -> None:
        super().__init__()
        self.SetStyle(
            ControlStyles.AllPaintingInWmPaint
            | ControlStyles.UserPaint
            | ControlStyles.OptimizedDoubleBuffer
            | ControlStyles.ResizeRedraw,
            True,
        )
        self.Text = text
        self.checked = checked
        self.Size = Size(118, 30)
        self.BackColor = Color.FromArgb(16, 18, 24)
        self.Cursor = Cursors.Hand
        self.Font = Font("Segoe UI", 8.8, FontStyle.Regular)
        self._on_change = None
        self._dwell = _HoverDwell(self, 750, lambda: self._toggle(None, None))
        self.Paint += self._on_paint
        self.MouseEnter += self._on_enter
        self.MouseLeave += self._on_leave
        self.MouseDown += self._on_down
        self.Click += self._toggle

    def _on_enter(self, _s, _e) -> None:
        self._dwell.start()

    def _on_leave(self, _s, _e) -> None:
        self._dwell.stop()

    def _on_down(self, _s, _e) -> None:
        self._dwell.stop()

    def set_on_change(self, fn) -> None:
        self._on_change = fn

    def _toggle(self, _s, _e) -> None:
        self._dwell.stop()
        self.checked = not self.checked
        self.Invalidate()
        if self._on_change:
            self._on_change()

    def _on_paint(self, _s, e) -> None:
        g = e.Graphics
        g.Clear(self.BackColor)
        g.SmoothingMode = SmoothingMode.AntiAlias

        track_rect = RectangleF(2.0, 6.0, 32.0, 18.0)
        track_path = _rounded_path(track_rect, 9.0)
        track_bg = Color.FromArgb(24, 185, 118) if self.checked else Color.FromArgb(45, 51, 62)
        track_br = SolidBrush(track_bg)
        thumb_br = SolidBrush(Color.FromArgb(245, 247, 250))
        sw_pen = Pen(Color.FromArgb(160, 168, 182), 1.25)
        sw_pen.StartCap = LineCap.Round
        sw_pen.EndCap = LineCap.Round
        fmt = StringFormat()
        fmt.FormatFlags = fmt.FormatFlags | StringFormatFlags.NoWrap
        fmt.Alignment = StringAlignment.Near
        fmt.LineAlignment = StringAlignment.Center
        txt_br = SolidBrush(Color.FromArgb(212, 216, 224))
        try:
            if self._dwell.progress > 0.01:
                dwell_path = _rounded_path(RectangleF(0.5, 1.5, self.Width - 1.5, self.Height - 3.0), 8.0)
                dwell_br = SolidBrush(Color.FromArgb(65, 59, 130, 246))
                saved_clip = g.Clip
                try:
                    g.SetClip(dwell_path)
                    g.FillRectangle(dwell_br, 0.5, 1.5, (self.Width - 1.5) * self._dwell.progress, self.Height - 3.0)
                finally:
                    g.Clip = saved_clip
                    _dispose_gdi(dwell_br, dwell_path)
            g.FillPath(track_br, track_path)
            thumb_x = 18.0 if self.checked else 4.0
            g.FillEllipse(thumb_br, RectangleF(thumb_x, 8.0, 14.0, 14.0))

            # Stopwatch icon
            cx, cy = 44.0, 15.5
            g.DrawEllipse(sw_pen, cx - 4.2, cy - 4.2, 8.4, 8.4)
            g.DrawLine(sw_pen, cx - 1.4, cy - 5.8, cx + 1.4, cy - 5.8)
            g.DrawLine(sw_pen, cx, cy, cx, cy - 2.4)
            g.DrawLine(sw_pen, cx, cy, cx + 1.8, cy + 1.1)

            t_rect = RectangleF(52.0, 0.0, self.Width - 52.0, float(self.Height))
            g.DrawString(self.Text, self.Font, txt_br, t_rect, fmt)
        finally:
            _dispose_gdi(track_path, track_br, thumb_br, sw_pen, fmt, txt_br)


class DarkStepper(Control):
    """Dark pill minute stepper: [ -  15m  + ] with mouse-wheel support."""

    def __init__(self, value: int = 15, minimum: int = 1, maximum: int = 180) -> None:
        super().__init__()
        self.SetStyle(
            ControlStyles.AllPaintingInWmPaint
            | ControlStyles.UserPaint
            | ControlStyles.OptimizedDoubleBuffer
            | ControlStyles.ResizeRedraw,
            True,
        )
        self.value = value
        self.minimum = minimum
        self.maximum = maximum
        self.Size = Size(84, 28)
        self.BackColor = Color.FromArgb(16, 18, 24)
        self.Cursor = Cursors.Hand
        self.Font = Font("Segoe UI", 8.8, FontStyle.Regular)
        self._hover_zone = 0  # -1 minus, +1 plus, 0 none
        self._on_change = None
        self._dwell = _HoverDwell(self, 750, self._fire_dwell)

        self.Paint += self._on_paint
        self.MouseMove += self._on_move
        self.MouseLeave += self._on_leave
        self.MouseDown += self._on_down
        self.MouseWheel += self._on_wheel

    def _fire_dwell(self) -> None:
        if self._hover_zone != 0:
            self._step(self._hover_zone)
            self._dwell.start()

    def set_on_change(self, fn) -> None:
        self._on_change = fn

    def _zone_at(self, x: int) -> int:
        if x < 22:
            return -1
        if x > self.Width - 22:
            return 1
        return 0

    def _step(self, delta: int) -> None:
        new_val = max(self.minimum, min(self.maximum, self.value + delta))
        if new_val != self.value:
            self.value = new_val
            self.Invalidate()
            if self._on_change:
                self._on_change()

    def _on_move(self, _s, e) -> None:
        z = self._zone_at(e.X)
        if z != self._hover_zone:
            self._hover_zone = z
            if z != 0:
                self._dwell.start()
            else:
                self._dwell.stop()
            self.Invalidate()

    def _on_leave(self, _s, _e) -> None:
        self._dwell.stop()
        self._hover_zone = 0
        self.Invalidate()

    def _on_down(self, _s, e) -> None:
        self._dwell.stop()
        z = self._zone_at(e.X)
        if z != 0:
            self._step(z)

    def _on_wheel(self, _s, e) -> None:
        self._step(1 if e.Delta > 0 else -1)

    def _on_paint(self, _s, e) -> None:
        g = e.Graphics
        g.SmoothingMode = SmoothingMode.AntiAlias

        rect = RectangleF(0.5, 1.5, self.Width - 1.5, self.Height - 3.0)
        path = _rounded_path(rect, 7.0)
        bg_br = SolidBrush(Color.FromArgb(13, 16, 22))
        border_pen = Pen(Color.FromArgb(42, 48, 60), 1.0)
        hover_br = None
        hover_path = None
        fmt = StringFormat()
        fmt.Alignment = StringAlignment.Center
        fmt.LineAlignment = StringAlignment.Center
        muted = SolidBrush(Color.FromArgb(165, 173, 188))
        bright = SolidBrush(Color.FromArgb(232, 234, 240))
        try:
            g.FillPath(bg_br, path)
            g.DrawPath(border_pen, path)

            if self._hover_zone == -1:
                hover_br = SolidBrush(Color.FromArgb(30, 36, 47))
                hover_path = _rounded_path(RectangleF(1.5, 2.5, 20.0, self.Height - 5.0), 6.0)
                g.FillPath(hover_br, hover_path)
            elif self._hover_zone == 1:
                hover_br = SolidBrush(Color.FromArgb(30, 36, 47))
                hover_path = _rounded_path(RectangleF(self.Width - 21.5, 2.5, 20.0, self.Height - 5.0), 6.0)
                g.FillPath(hover_br, hover_path)
            if self._hover_zone != 0 and self._dwell.progress > 0.01 and hover_path is not None:
                zx = 1.5 if self._hover_zone == -1 else (self.Width - 21.5)
                dwell_br = SolidBrush(Color.FromArgb(100, 59, 130, 246))
                saved_clip = g.Clip
                try:
                    g.SetClip(hover_path)
                    g.FillRectangle(dwell_br, zx, 2.5, 20.0 * self._dwell.progress, self.Height - 5.0)
                finally:
                    g.Clip = saved_clip
                    dwell_br.Dispose()

            g.DrawString("−", self.Font, muted, RectangleF(1.0, 1.0, 20.0, self.Height - 2.0), fmt)
            g.DrawString(f"{self.value}m", self.Font, bright, RectangleF(20.0, 1.0, self.Width - 40.0, self.Height - 2.0), fmt)
            g.DrawString("+", self.Font, muted, RectangleF(self.Width - 21.0, 1.0, 20.0, self.Height - 2.0), fmt)
        finally:
            _dispose_gdi(path, bg_br, border_pen, hover_br, hover_path, fmt, muted, bright)


class HydraStreamerForm(Form):
    STATS_REFRESH_MS = 400
    IDLE_PROBE_MS = 1000

    def __init__(self) -> None:
        super().__init__()
        self.Text = "HydraStreamer - www.hydrahd.app"
        self.Size = Size(1480, 900)
        self.MinimumSize = Size(800, 540)
        self.BackColor = Color.FromArgb(8, 9, 11)
        self.ForeColor = Color.FromArgb(232, 232, 238)
        self.KeyPreview = True
        icon = _create_app_icon()
        if icon is not None:
            self.Icon = icon

        _cleanup_stale_temp_dirs()
        self._temp_dir = tempfile.mkdtemp(prefix="hydra_wv2_")
        self._last_good_url = HOME_URL
        self._last_activity_mono = time.monotonic()
        self._last_tick_mono = self._last_activity_mono
        self._last_sys_idle = _system_idle_seconds()

        self.is_severed = False
        self.popup_count = 0
        self.net_blocked = 0
        self.last_blocked_url = ""
        self._local_doc_allowed = False
        self._core = None
        self._was_maximized = False
        self._restore_bounds = None
        self._is_fullscreen = False
        self._user_fullscreen = False
        self._video_fullscreen = False
        self._discover_cache: list[dict] | None = load_discover_cache(allow_stale=False)
        self._discover_state: dict | None = None
        self._discover_return_url: str | None = None
        self._discover_prompted = False
        self._profiles_data = load_profiles_data()
        self._idle_slides: list[dict] = []
        self._pending_idle_slides: list[dict] = []
        self._prefetch_started = False
        self._in_discover = False
        self._last_status_snapshot = None

        self._tooltip = ToolTip()
        self._tooltip.UseAnimation = False
        self._tooltip.UseFading = False
        self._tooltip.InitialDelay = 1100
        self._tooltip.ReshowDelay = 600
        self._build_toolbar()

        self._webview = WebView2()
        self._webview.Dock = DockStyle.Fill
        self._webview.DefaultBackgroundColor = Color.FromArgb(8, 9, 11)
        self.Controls.Add(self._webview)
        self._webview.BringToFront()

        self._webview.CoreWebView2InitializationCompleted += self._on_wv2_ready
        self.Shown += self._on_shown
        self.Activated += lambda _s, _e: self._webview.Focus()
        self.FormClosing += self._on_closing
        self.KeyDown += self._on_key_down

        self._stats_timer = WinTimer()
        self._stats_timer.Interval = self.STATS_REFRESH_MS
        self._stats_timer.Tick += self._on_stats_tick
        self._stats_timer.Start()

        self._idle_timer = WinTimer()
        self._idle_timer.Interval = self.IDLE_PROBE_MS
        self._idle_timer.Tick += self._on_idle_tick
        self._idle_timer.Start()

        self._update_sever_ui()
        self._refresh_status()

    # -- UI construction ----------------------------------------------------

    def _make_nav_button(
        self, icon_kind: str, tooltip: str, size: int, on_click, framed: bool = False
    ) -> PillButton:
        btn = PillButton("", size, height=size, radius=11.0 if size >= 48 else 7.0, icon_kind=icon_kind)
        if framed:
            btn.bg_normal = Color.FromArgb(24, 28, 36)
            btn.bg_hover = Color.FromArgb(35, 41, 52)
            btn.border_color = Color.FromArgb(42, 48, 60)
        v_pad = max(4, (80 - size) // 2)
        btn.Margin = Padding(3, v_pad, 3, v_pad)
        btn.set_click(on_click)
        self._tooltip.SetToolTip(btn, tooltip)
        return btn

    def _build_toolbar(self) -> None:
        tb = Panel()
        tb.Dock = DockStyle.Top
        tb.Height = 82
        tb.BackColor = Color.FromArgb(16, 18, 24)
        tb.Padding = Padding(12, 0, 12, 0)
        self._toolbar = tb

        # Bottom divider line
        divider = Panel()
        divider.Dock = DockStyle.Bottom
        divider.Height = 1
        divider.BackColor = Color.FromArgb(34, 38, 46)
        tb.Controls.Add(divider)

        # Left flow: Full-square Back, Forward, Reload, Home, Fullscreen | Big Sever & Discover
        left = System.Windows.Forms.FlowLayoutPanel()
        left.Dock = DockStyle.Left
        left.AutoSize = True
        left.WrapContents = False
        left.BackColor = Color.Transparent
        left.Padding = Padding(0, 1, 0, 0)

        self._back_btn = self._make_nav_button("back", "Back (Alt+Left)", 54, self._go_back, framed=True)
        self._fwd_btn = self._make_nav_button("forward", "Forward (Alt+Right)", 54, self._go_forward, framed=True)
        self._back_btn.set_enabled_ui(False)
        self._fwd_btn.set_enabled_ui(False)
        self._reload_btn = self._make_nav_button("reload", "Reload (Ctrl+R / F5)", 54, self._reload, framed=True)
        self._home_btn = self._make_nav_button("home", "Home - hydrahd.app (Alt+Home)", 54, self.go_home, framed=True)
        self._fullscreen_btn = self._make_nav_button("fullscreen", "Toggle Fullscreen (F11)", 54, self._toggle_window_fullscreen, framed=True)

        sep1 = Panel()
        sep1.Width = 1
        sep1.Height = 38
        sep1.BackColor = Color.FromArgb(38, 43, 54)
        sep1.Margin = Padding(8, 21, 10, 21)

        self._sever_button = PillButton("Sever Connection", 196, height=54, radius=11.0, icon_kind="link_off")
        self._sever_button._dwell.dwell_ms = 1100
        self._sever_button.Font = Font("Segoe UI", 10.0, FontStyle.Bold)
        self._sever_button.Margin = Padding(0, 13, 8, 13)
        self._sever_button.set_click(self._toggle_sever)

        self._discover_btn = PillButton("Discover", 118, height=54, radius=11.0, icon_kind="spark")
        self._discover_btn.Font = Font("Segoe UI", 10.5, FontStyle.Bold)
        self._discover_btn.bg_normal = Color.FromArgb(24, 28, 38)
        self._discover_btn.bg_hover = Color.FromArgb(34, 41, 56)
        self._discover_btn.bg_press = Color.FromArgb(20, 24, 32)
        self._discover_btn.border_color = Color.FromArgb(46, 54, 72)
        self._discover_btn.Margin = Padding(0, 13, 4, 13)
        self._discover_btn.set_click(self.open_discover)
        self._tooltip.SetToolTip(
            self._discover_btn, "Home Theatre Discover — Top on Netflix, Prime, Hulu, Max, Disney+ & Apple TV+"
        )

        left.Controls.Add(self._back_btn)
        left.Controls.Add(self._fwd_btn)
        left.Controls.Add(self._reload_btn)
        left.Controls.Add(self._home_btn)
        left.Controls.Add(self._fullscreen_btn)
        left.Controls.Add(sep1)
        left.Controls.Add(self._sever_button)
        left.Controls.Add(self._discover_btn)

        # Right flow (compact): StatusBadge | Auto-sever + Stepper | Settings Gear
        right = System.Windows.Forms.FlowLayoutPanel()
        right.Dock = DockStyle.Right
        right.AutoSize = True
        right.WrapContents = False
        right.BackColor = Color.Transparent
        right.Padding = Padding(0, 1, 0, 0)

        self._state_badge = StatusBadge()
        self._state_badge.Margin = Padding(4, 25, 4, 25)

        sep2 = Panel()
        sep2.Width = 1
        sep2.Height = 24
        sep2.BackColor = Color.FromArgb(38, 43, 54)
        sep2.Margin = Padding(4, 28, 6, 28)

        self._idle_checkbox = DarkToggle("Auto-sever", checked=True)
        self._idle_checkbox.Margin = Padding(0, 25, 6, 25)
        self._idle_checkbox.set_on_change(self._reset_idle_clock)
        self._tooltip.SetToolTip(
            self._idle_checkbox, "Sever the connection automatically after the idle period"
        )

        self._idle_spin = DarkStepper(value=15, minimum=1, maximum=180)
        self._idle_spin.Margin = Padding(0, 26, 4, 26)
        self._idle_spin.set_on_change(self._reset_idle_clock)
        self._tooltip.SetToolTip(
            self._idle_spin, "Idle minutes before severing (click −/+ or scroll)"
        )

        sep3 = Panel()
        sep3.Width = 1
        sep3.Height = 24
        sep3.BackColor = Color.FromArgb(38, 43, 54)
        sep3.Margin = Padding(6, 28, 4, 28)

        self._gear_btn = self._make_nav_button("gear", "Options", 32, self._show_settings_menu)

        right.Controls.Add(self._state_badge)
        right.Controls.Add(sep2)
        right.Controls.Add(self._idle_checkbox)
        right.Controls.Add(self._idle_spin)
        right.Controls.Add(sep3)
        right.Controls.Add(self._gear_btn)

        tb.Controls.Add(left)
        tb.Controls.Add(right)
        self.Controls.Add(tb)

        self._blocked_full = "no blocked pop-ups"

    def _set_blocked_text(self, text: str) -> None:
        self._blocked_full = text

    def _show_settings_menu(self) -> None:
        menu = ContextMenuStrip()
        menu.BackColor = Color.FromArgb(22, 26, 34)
        menu.ForeColor = Color.FromArgb(230, 234, 242)

        sever_lbl = "Restore Connection" if self.is_severed else "Sever Connection (Ctrl+Shift+X)"
        item_sever = ToolStripMenuItem(sever_lbl)
        item_sever.Click += lambda _s, _e: self._toggle_sever()

        item_reset_idle = ToolStripMenuItem("Reset Idle Timer")
        item_reset_idle.Click += lambda _s, _e: self._reset_idle_clock()

        item_clear = ToolStripMenuItem("Clear Blocked Counters")
        item_clear.Click += lambda _s, _e: self._clear_blocked_stats()

        item_copy = ToolStripMenuItem("Copy Last Blocked URL")
        item_copy.Enabled = bool(self.last_blocked_url)
        item_copy.Click += lambda _s, _e: Clipboard.SetText(self.last_blocked_url)

        item_domain = ToolStripMenuItem("Change Stream Domain...")
        item_domain.Click += lambda _s, _e: self._prompt_stream_domain()

        item_update = ToolStripMenuItem(f"Check for Updates (v{APP_VERSION})...")
        item_update.Click += lambda _s, _e: self._check_for_updates(interactive=True)

        item_data = ToolStripMenuItem("Open Data Folder")
        item_data.Click += lambda _s, _e: self._open_data_folder()

        menu.Items.Add(item_sever)
        menu.Items.Add(ToolStripSeparator())
        menu.Items.Add(item_reset_idle)
        menu.Items.Add(item_clear)
        menu.Items.Add(item_copy)
        menu.Items.Add(ToolStripSeparator())
        menu.Items.Add(item_domain)
        menu.Items.Add(item_update)
        menu.Items.Add(item_data)
        menu.Show(self._gear_btn, Point(0, self._gear_btn.Height + 2))

    def _open_data_folder(self) -> None:
        try:
            os.makedirs(_data_dir(), exist_ok=True)
            os.startfile(_data_dir())
        except Exception:
            pass

    def _prompt_input_box(self, title: str, prompt: str, initial: str) -> str | None:
        dlg = Form()
        dlg.Text = title
        dlg.Size = Size(440, 165)
        dlg.FormBorderStyle = FormBorderStyle.FixedDialog
        dlg.MaximizeBox = False
        dlg.MinimizeBox = False
        dlg.StartPosition = System.Windows.Forms.FormStartPosition.CenterParent
        dlg.BackColor = Color.FromArgb(16, 18, 24)
        dlg.ForeColor = Color.FromArgb(232, 232, 238)

        lbl = Label()
        lbl.Text = prompt
        lbl.Location = Point(16, 14)
        lbl.AutoSize = True

        tb = System.Windows.Forms.TextBox()
        tb.Text = initial
        tb.Location = Point(16, 40)
        tb.Width = 392
        tb.BackColor = Color.FromArgb(11, 13, 18)
        tb.ForeColor = Color.White

        ok = System.Windows.Forms.Button()
        ok.Text = "Save"
        ok.DialogResult = System.Windows.Forms.DialogResult.OK
        ok.Location = Point(242, 78)
        ok.Width = 80
        ok.BackColor = Color.FromArgb(37, 99, 235)
        ok.ForeColor = Color.White

        cancel = System.Windows.Forms.Button()
        cancel.Text = "Cancel"
        cancel.DialogResult = System.Windows.Forms.DialogResult.Cancel
        cancel.Location = Point(328, 78)
        cancel.Width = 80

        dlg.Controls.Add(lbl)
        dlg.Controls.Add(tb)
        dlg.Controls.Add(ok)
        dlg.Controls.Add(cancel)
        dlg.AcceptButton = ok
        dlg.CancelButton = cancel

        res = None
        if dlg.ShowDialog(self) == System.Windows.Forms.DialogResult.OK:
            val = (tb.Text or "").strip()
            if val:
                res = val
        dlg.Dispose()
        return res

    def _prompt_stream_domain(self) -> None:
        val = self._prompt_input_box("Stream Domain", "Enter stream home URL (saved to config.json):", HOME_URL)
        if val:
            save_config(home_url=val)
            self._last_good_url = HOME_URL
            if self._core is not None and not self.is_severed:
                self._in_discover = False
                self._local_doc_allowed = False
                self._update_discover_glow()
                self._core.Navigate(HOME_URL)

    def _check_for_updates(self, interactive: bool = True) -> None:
        repo = UPDATE_REPO
        if not repo:
            if not interactive:
                return
            repo_in = self._prompt_input_box(
                "GitHub Update Repo",
                "Enter GitHub repo (e.g. username/Hydra_Streamer):",
                "",
            )
            if not repo_in or "/" not in repo_in:
                return
            save_config(update_repo=repo_in)
            repo = UPDATE_REPO

        def worker() -> None:
            try:
                rel = _fetch_latest_github_release(repo)
            except Exception as exc:
                rel = {"error": str(exc)}

            def on_ui() -> None:
                if not rel or rel.get("error"):
                    if interactive:
                        System.Windows.Forms.MessageBox.Show(
                            self,
                            f"Could not check updates: {(rel or {}).get('error', 'no response')}",
                            "HydraStreamer Updater",
                        )
                    return
                tag = rel.get("tag") or ""
                exe_url = rel.get("exe_url") or ""
                if _parse_version(tag) <= _parse_version(APP_VERSION):
                    if interactive:
                        System.Windows.Forms.MessageBox.Show(
                            self,
                            f"You're up to date (v{APP_VERSION}).",
                            "HydraStreamer Updater",
                        )
                    return
                if not exe_url:
                    if interactive:
                        System.Windows.Forms.MessageBox.Show(
                            self,
                            f"Update {tag} found, but no .exe asset is attached.",
                            "HydraStreamer Updater",
                        )
                    return
                if not getattr(sys, "frozen", False):
                    if interactive:
                        System.Windows.Forms.MessageBox.Show(
                            self,
                            f"Update {tag} is available on GitHub ({rel.get('html_url')}).\nSelf-update runs automatically on the packaged .exe build.",
                            "HydraStreamer Updater",
                        )
                    return
                ans = System.Windows.Forms.MessageBox.Show(
                    self,
                    f"HydraStreamer {tag} is available (current v{APP_VERSION}).\nDownload and restart now?",
                    "Update Available",
                    System.Windows.Forms.MessageBoxButtons.YesNo,
                )
                if ans == System.Windows.Forms.DialogResult.Yes:
                    self._download_and_apply_update(exe_url, tag=tag)

            try:
                if not self.IsDisposed:
                    self.BeginInvoke(System.Action(on_ui))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _create_update_progress_dialog(self, tag: str):
        dlg = Form()
        dlg.Text = f"Updating HydraStreamer {tag}".strip()
        dlg.Size = Size(440, 145)
        dlg.FormBorderStyle = FormBorderStyle.FixedDialog
        dlg.MaximizeBox = False
        dlg.MinimizeBox = False
        dlg.ControlBox = False
        dlg.StartPosition = System.Windows.Forms.FormStartPosition.CenterParent
        dlg.BackColor = Color.FromArgb(16, 18, 24)
        dlg.ForeColor = Color.FromArgb(232, 232, 238)

        lbl = Label()
        lbl.Text = f"Downloading {tag}..." if tag else "Downloading update..."
        lbl.Location = Point(20, 18)
        lbl.Size = Size(390, 24)
        lbl.Font = Font("Segoe UI", 10.0, FontStyle.Bold)

        pct = [0.0]
        bar = Panel()
        bar.Location = Point(20, 52)
        bar.Size = Size(390, 22)
        bar.BackColor = Color.FromArgb(16, 18, 24)

        def paint_bar(_s, e) -> None:
            g = e.Graphics
            g.Clear(bar.BackColor)
            g.SmoothingMode = SmoothingMode.AntiAlias
            rect = RectangleF(0.5, 0.5, bar.Width - 1.5, bar.Height - 1.5)
            path = _rounded_path(rect, 9.0)
            track_br = SolidBrush(Color.FromArgb(26, 32, 44))
            border_pen = Pen(Color.FromArgb(48, 58, 78), 1.0)
            fill_br = None
            saved_clip = None
            try:
                g.FillPath(track_br, path)
                if pct[0] > 0.005:
                    w = max(8.0, (bar.Width - 2.0) * min(1.0, pct[0]))
                    fill_br = LinearGradientBrush(
                        RectangleF(0.0, 0.0, float(bar.Width), float(bar.Height)),
                        Color.FromArgb(56, 189, 248),
                        Color.FromArgb(37, 99, 235),
                        0.0,
                    )
                    saved_clip = g.Clip
                    g.SetClip(path)
                    g.FillRectangle(fill_br, 1.0, 1.0, w, bar.Height - 2.0)
                    g.Clip = saved_clip
                g.DrawPath(border_pen, path)
            finally:
                if saved_clip is not None:
                    g.Clip = saved_clip
                _dispose_gdi(path, track_br, border_pen, fill_br)

        bar.Paint += paint_bar
        sub = Label()
        sub.Text = "Connecting to GitHub..."
        sub.Location = Point(20, 82)
        sub.Size = Size(390, 20)
        sub.ForeColor = Color.FromArgb(156, 163, 175)
        sub.Font = Font("Segoe UI", 8.8, FontStyle.Regular)

        dlg.Controls.Add(lbl)
        dlg.Controls.Add(bar)
        dlg.Controls.Add(sub)
        dlg.Shown += lambda _s, _e: _enable_dark_titlebar(dlg.Handle.ToInt64())

        def update_ui(text: str, ratio: float) -> None:
            if dlg.IsDisposed:
                return
            pct[0] = max(0.0, min(1.0, ratio))
            sub.Text = text
            bar.Invalidate()

        return dlg, update_ui

    def _download_and_apply_update(self, exe_url: str, tag: str = "") -> None:
        dlg, update_ui = self._create_update_progress_dialog(tag)
        dlg.Show(self)

        def dl_worker() -> None:
            new_exe = os.path.join(_data_dir(), "HydraStreamer.new.exe")
            bat_path = os.path.join(_data_dir(), "_apply_update.bat")
            cur_exe = sys.executable

            def post_ui(fn) -> None:
                try:
                    if not self.IsDisposed:
                        self.BeginInvoke(System.Action(fn))
                except Exception:
                    pass

            try:
                os.makedirs(_data_dir(), exist_ok=True)
                req = urllib.request.Request(exe_url, headers={"User-Agent": "HydraStreamer-Updater"})
                with urllib.request.urlopen(req, timeout=45, context=_HTTP_SSL_CTX) as resp, open(new_exe, "wb") as fh:
                    total = int(resp.headers.get("Content-Length") or 0)
                    got = 0
                    last_ui = 0.0
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        now = time.monotonic()
                        if now - last_ui >= 0.08 or (total and got >= total):
                            last_ui = now
                            mb_got = got / (1024 * 1024)
                            if total > 0:
                                ratio = got / total
                                mb_tot = total / (1024 * 1024)
                                msg = f"{mb_got:.1f} / {mb_tot:.1f} MB ({int(ratio * 100)}%)"
                            else:
                                ratio = 0.5
                                msg = f"Downloaded {mb_got:.1f} MB..."
                            post_ui(lambda m=msg, r=ratio: update_ui(m, r))

                post_ui(lambda: update_ui("Applying update & restarting...", 1.0))
                bat = (
                    "@echo off\r\n"
                    'set "_MEIPASS="\r\n'
                    'set "_MEIPASS2="\r\n'
                    'set "PYINSTALLER_RESET_ENVIRONMENT=1"\r\n'
                    "ping 127.0.0.1 -n 3 > nul\r\n"
                    f'move /Y "{new_exe}" "{cur_exe}" > nul\r\n'
                    "if errorlevel 1 (\r\n"
                    "    ping 127.0.0.1 -n 3 > nul\r\n"
                    f'    move /Y "{new_exe}" "{cur_exe}" > nul\r\n'
                    ")\r\n"
                    f'start "" "{cur_exe}"\r\n'
                    f'del "%~f0"\r\n'
                )
                with open(bat_path, "w", encoding="utf-8") as fh:
                    fh.write(bat)
                clean_env = {
                    k: v
                    for k, v in os.environ.items()
                    if k.upper() not in ("_MEIPASS", "_MEIPASS2", "PYTHONHOME", "PYTHONPATH")
                }
                clean_env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
                subprocess.Popen(
                    ["cmd", "/c", bat_path],
                    env=clean_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
                post_ui(lambda: (dlg.Close(), self.Close()))
            except Exception as exc:
                _log_error(f"Update download failed: {exc}")
                post_ui(lambda err=str(exc): (
                    dlg.Close(),
                    System.Windows.Forms.MessageBox.Show(self, f"Update failed: {err}", "HydraStreamer Updater"),
                ))

        threading.Thread(target=dl_worker, daemon=True).start()

    def _clear_blocked_stats(self) -> None:
        self.popup_count = 0
        self.net_blocked = 0
        self.last_blocked_url = ""
        self._refresh_status()

    # -- WebView2 initialization & hooks ------------------------------------

    def _on_shown(self, _sender, _args) -> None:
        _enable_dark_titlebar(self.Handle.ToInt64())
        try:
            env_opts = CoreWebView2EnvironmentOptions()
            env_task = CoreWebView2Environment.CreateAsync(None, self._temp_dir, env_opts)
            while not env_task.IsCompleted:
                Application.DoEvents()
                time.sleep(0.01)
            env = env_task.Result
            ctrl_opts = env.CreateCoreWebView2ControllerOptions()
            ctrl_opts.IsInPrivateModeEnabled = True
            self._webview.EnsureCoreWebView2Async(env, ctrl_opts)
        except Exception as exc:
            self._set_blocked_text(f"WebView2 init error: {exc}")

    def _on_wv2_ready(self, _sender, args) -> None:
        if not args.IsSuccess:
            self._set_blocked_text(f"WebView2 error: {args.InitializationException}")
            return

        core = self._webview.CoreWebView2
        self._core = core

        settings = core.Settings
        settings.IsStatusBarEnabled = False
        settings.AreDefaultContextMenusEnabled = True
        settings.IsBuiltInErrorPageEnabled = True
        settings.AreBrowserAcceleratorKeysEnabled = True
        settings.IsPasswordAutosaveEnabled = False
        settings.IsGeneralAutofillEnabled = False
        try:
            settings.IsReputationCheckingRequired = False
        except Exception:
            pass

        core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All)
        core.WebResourceRequested += self._on_web_resource_requested
        core.NavigationStarting += self._on_navigation_starting
        core.NewWindowRequested += self._on_new_window_requested
        core.DownloadStarting += self._on_download_starting
        core.WebMessageReceived += self._on_web_message
        core.ContainsFullScreenElementChanged += self._on_fullscreen_changed
        core.DocumentTitleChanged += self._on_title_changed
        core.SourceChanged += self._on_source_changed
        core.NavigationCompleted += self._on_navigation_completed

        core.AddScriptToExecuteOnDocumentCreatedAsync(GUARD_JS)
        core.Navigate(HOME_URL)
        self._prefetch_idle_showcase()
        if getattr(sys, "frozen", False) and UPDATE_REPO:
            self._check_for_updates(interactive=False)

    def _on_web_resource_requested(self, _sender, args) -> None:
        uri = args.Request.Uri
        if _scheme_of(uri) in LOCAL_SCHEMES:
            return
        if self.is_severed or request_is_blocked(uri):
            args.Response = self._core.Environment.CreateWebResourceResponse(
                None, 403, "Blocked", ""
            )
            self.net_blocked += 1
            self.last_blocked_url = uri

    def _on_navigation_starting(self, _sender, args) -> None:
        uri = args.Uri or ""
        scheme = _scheme_of(uri)
        if self._local_doc_allowed and scheme in ("about", "data"):
            return
        if self.is_severed:
            args.Cancel = True
            return
        if scheme == "about":
            return
        if host_allowed(uri):
            return
        args.Cancel = True
        self._note_popup(uri)

    def _on_new_window_requested(self, _sender, args) -> None:
        args.Handled = True
        self._note_popup(args.Uri or "window.open() / target=_blank")

    def _on_download_starting(self, _sender, args) -> None:
        args.Cancel = True
        args.Handled = True
        try:
            name = os.path.basename(args.ResultFilePath or "") or "unknown"
        except Exception:
            name = "unknown"
        self._set_blocked_text(f"⛔ download blocked: {name}")

    def _on_web_message(self, _sender, args) -> None:
        try:
            msg = args.TryGetWebMessageAsString() or ""
        except Exception:
            return
        if msg.startswith("HYDRA_SHORTCUT:"):
            cmd = msg[len("HYDRA_SHORTCUT:"):]
            if cmd == "sever":
                self._toggle_sever()
            elif cmd == "back":
                self._go_back()
            elif cmd == "home":
                self.go_home()
            elif cmd == "reload":
                self._reload()
            elif cmd == "fullscreen":
                self._toggle_window_fullscreen()
            elif cmd == "escape" and self._user_fullscreen and not self._video_fullscreen:
                self._user_fullscreen = False
                self._apply_fullscreen_state()
            elif cmd == "restore" and self.is_severed:
                self.set_severed(False)
            return
        if msg == "HYDRA_SHOWCASE_WAKE":
            if not self._video_fullscreen:
                self._toolbar.Visible = True
            return
        if msg == "HYDRA_DISCOVER_REFRESH":
            self._discover_cache = None
            self._load_discover_async(force_refresh=True)
            return
        if msg == "HYDRA_PROFILE_PROMPT_DONE":
            self._discover_prompted = True
            return
        if msg.startswith("HYDRA_PROFILE_SWITCH:"):
            name = msg[len("HYDRA_PROFILE_SWITCH:"):].strip()
            if name in self._profiles_data["profiles"]:
                self._profiles_data["active"] = name
                save_profiles_data(self._profiles_data)
            return
        if msg.startswith("HYDRA_PROFILE_CREATE:"):
            raw_p = msg[len("HYDRA_PROFILE_CREATE:"):].strip()
            avatar = None
            try:
                pdata = json.loads(raw_p)
                name = (pdata.get("name") or "").strip()
                avatar = pdata.get("avatar")
            except Exception:
                name = raw_p
            if name:
                if name not in self._profiles_data["profiles"]:
                    idx = len(self._profiles_data["profiles"])
                    color = _PROFILE_COLORS[idx % len(_PROFILE_COLORS)]
                    if avatar not in _PROFILE_AVATARS:
                        avatar = _PROFILE_AVATARS[idx % len(_PROFILE_AVATARS)]
                    self._profiles_data["profiles"][name] = {"color": color, "avatar": avatar, "favorites": [], "progress": {}}
                self._profiles_data["active"] = name
                save_profiles_data(self._profiles_data)
            return
        if msg.startswith("HYDRA_PROFILE_DELETE:"):
            name = msg[len("HYDRA_PROFILE_DELETE:"):].strip()
            profs = self._profiles_data["profiles"]
            if name != "Guest" and name in profs and len(profs) > 1:
                del profs[name]
                if self._profiles_data["active"] == name:
                    self._profiles_data["active"] = "Guest" if "Guest" in profs else next(iter(profs))
                save_profiles_data(self._profiles_data)
            return
        if msg.startswith("HYDRA_FAV_TOGGLE:"):
            try:
                item = json.loads(msg[len("HYDRA_FAV_TOGGLE:"):])
                active_name = self._profiles_data["active"]
                favs = self._profiles_data["profiles"][active_name]["favorites"]
                key = f"{(item.get('title') or '').lower()}|{item.get('type') or ''}"
                idx = next(
                    (i for i, f in enumerate(favs) if f"{(f.get('title') or '').lower()}|{f.get('type') or ''}" == key),
                    -1,
                )
                if idx >= 0:
                    favs.pop(idx)
                else:
                    favs.insert(0, item)
                save_profiles_data(self._profiles_data)
            except Exception:
                pass
            return
        if msg.startswith("HYDRA_PROGRESS_SET:"):
            try:
                p = json.loads(msg[len("HYDRA_PROGRESS_SET:"):])
                self._record_progress(
                    p.get("title") or "",
                    int(p.get("season") or 1),
                    int(p.get("episode") or 1),
                    url=p.get("url") or None,
                    meta=p,
                )
            except Exception:
                pass
            return
        if msg.startswith("HYDRA_PROGRESS_DEL:"):
            key = msg[len("HYDRA_PROGRESS_DEL:"):].strip().lower()
            prof = self._profiles_data["profiles"].get(self._profiles_data["active"]) or {}
            prog = prof.get("progress")
            if isinstance(prog, dict) and key in prog:
                del prog[key]
                save_profiles_data(self._profiles_data)
            return
        if msg.startswith("HYDRA_PROGRESS_HINT:"):
            try:
                p = json.loads(msg[len("HYDRA_PROGRESS_HINT:"):])
                hint_url = str(p.get("url") or "")
                if host_allowed(hint_url):
                    clean_t = _clean_show_title(str(p.get("title") or ""))
                    if clean_t:
                        kind = str(p.get("type") or ("Show" if int(p.get("season") or 0) > 0 else "Movie"))
                        self._record_progress(
                            clean_t,
                            int(p.get("season") or 0),
                            int(p.get("episode") or 0),
                            url=hint_url,
                            media_type=kind,
                        )
            except Exception:
                pass
            return
        if msg.startswith("HYDRA_DISCOVER_MORE:"):
            pkg = msg[len("HYDRA_DISCOVER_MORE:"):].strip()
            self._load_more_discover_async(pkg)
            return
        if msg.startswith("HYDRA_DISCOVER_WATCH:"):
            raw = msg[len("HYDRA_DISCOVER_WATCH:"):].strip()
            direct_url = ""
            item_type = ""
            try:
                payload = json.loads(raw)
                title = (payload.get("title") or "").strip()
                direct_url = (payload.get("url") or "").strip()
                item_type = (payload.get("type") or "").strip()
                self._discover_state = payload.get("state")
            except Exception:
                title = raw
            if (title or direct_url) and not self.is_severed and self._core is not None:
                if title and item_type == "Movie":
                    self._record_progress(title, 0, 0, url=direct_url or None, media_type="Movie")
                self._in_discover = False
                self._local_doc_allowed = False
                self._update_discover_glow()
                target_url = direct_url if (direct_url and host_allowed(direct_url)) else f"{HOME_URL}/index.php?menu=search&query={quote_plus(title)}"
                self._discover_return_url = target_url
                self._core.Navigate(target_url)
            return
        prefix = "HYDRA_BLOCK_EVT:"
        if msg.startswith(prefix):
            _, _, target = msg[len(prefix):].partition(":")
            self._note_popup(target)

    def _on_source_changed(self, _sender, _args) -> None:
        if self._core is None:
            return
        can_back = bool(self._core.CanGoBack) or self._on_discover_return_page()
        self._back_btn.set_enabled_ui(not self.is_severed and can_back)
        self._fwd_btn.set_enabled_ui(not self.is_severed and bool(self._core.CanGoForward))
        if self.is_severed:
            return
        uri = self._core.Source or ""
        if host_allowed(uri):
            self._last_good_url = uri
            if self._in_discover:
                self._in_discover = False
                self._local_doc_allowed = False
            self._maybe_track_hydra_progress(uri, self._core.DocumentTitle or "")
        self._update_discover_glow()

    def _record_progress(
        self, title: str, season: int, episode: int, url: str | None = None, meta: dict | None = None, media_type: str = ""
    ) -> None:
        t = _clean_show_title(title or "")
        key = _norm_show_key(t)
        if not t or not key:
            return
        prof = self._profiles_data["profiles"].get(self._profiles_data["active"])
        if not prof:
            return
        prog = prof.setdefault("progress", {})
        prev = prog.get(key) or {}
        cat_match: dict = {}
        if not ((meta or {}).get("poster") or prev.get("poster")):
            for sec in self._discover_cache or []:
                for it in sec.get("items", []):
                    if _norm_show_key(it.get("title") or "") == key:
                        cat_match = it
                        break
                if cat_match:
                    break
        mtype = (meta or {}).get("type") or media_type or cat_match.get("type") or prev.get("type") or ("Show" if int(season) > 0 else "Movie")
        s_val = 0 if mtype == "Movie" and int(season) <= 0 else max(1, min(99, int(season or 1)))
        e_val = 0 if mtype == "Movie" and int(episode) <= 0 else max(1, min(999, int(episode or 1)))
        entry = {
            "title": cat_match.get("title") or prev.get("title") or t,
            "season": s_val,
            "episode": e_val,
            "url": url or prev.get("url") or "",
            "poster": (meta or {}).get("poster") or prev.get("poster") or cat_match.get("poster") or "",
            "year": (meta or {}).get("year") or prev.get("year") or cat_match.get("year") or "",
            "accent": (meta or {}).get("accent") or prev.get("accent") or cat_match.get("accent") or "#38bdf8",
            "pkg": (meta or {}).get("pkg") or prev.get("pkg") or cat_match.get("pkg") or "all",
            "rank": (meta or {}).get("rank") or prev.get("rank") or cat_match.get("rank") or 1,
            "platform": (meta or {}).get("platform") or prev.get("platform") or cat_match.get("platform") or "Recently Watched",
            "desc": (meta or {}).get("desc") or prev.get("desc") or cat_match.get("desc") or "",
            "type": mtype,
            "updatedAt": int(time.time()),
        }
        prog[key] = entry
        save_profiles_data(self._profiles_data)

    def _maybe_track_hydra_progress(self, url_str: str, doc_title: str) -> None:
        parsed = _extract_progress_from_page(url_str, doc_title)
        if parsed:
            t, s, e, kind = parsed
            self._record_progress(t, s, e, url=url_str, media_type=kind)

    def _on_navigation_completed(self, _sender, args) -> None:
        if not args.IsSuccess or not self.is_severed or not self._pending_idle_slides or self._core is None:
            return
        pending = self._pending_idle_slides
        self._pending_idle_slides = []
        for i in range(0, len(pending), 4):
            chunk = json.dumps(pending[i : i + 4])
            self._core.ExecuteScriptAsync(f"window.__pushIdleSlides && window.__pushIdleSlides({chunk});")

    def _on_title_changed(self, _sender, _args) -> None:
        if self._core is None:
            return
        title = self._core.DocumentTitle or ""
        self.Text = f"HydraStreamer - {title}" if title else "HydraStreamer"
        if not self.is_severed and not self._in_discover:
            uri = self._core.Source or ""
            if host_allowed(uri):
                self._maybe_track_hydra_progress(uri, title)

    def _apply_fullscreen_state(self) -> None:
        want_fs = self._user_fullscreen or self._video_fullscreen
        if want_fs and not self._is_fullscreen:
            self._is_fullscreen = True
            self._was_maximized = self.WindowState == FormWindowState.Maximized
            self._restore_bounds = self.Bounds
            self.WindowState = FormWindowState.Normal
            self.FormBorderStyle = getattr(FormBorderStyle, "None")
            self.Bounds = System.Windows.Forms.Screen.FromControl(self).Bounds
        elif not want_fs and self._is_fullscreen:
            self._is_fullscreen = False
            self.FormBorderStyle = FormBorderStyle.Sizable
            if self._was_maximized:
                self.WindowState = FormWindowState.Maximized
            else:
                self.WindowState = FormWindowState.Normal
                if self._restore_bounds is not None:
                    self.Bounds = self._restore_bounds
        self._toolbar.Visible = not self._video_fullscreen
        if hasattr(self, "_state_badge"):
            self._state_badge.Width = 265 if self.ClientSize.Width < 1260 else 346

    def _toggle_window_fullscreen(self) -> None:
        self._user_fullscreen = not self._user_fullscreen
        self._apply_fullscreen_state()

    def _on_fullscreen_changed(self, _sender, _args) -> None:
        if self._core is None:
            return
        self._video_fullscreen = bool(self._core.ContainsFullScreenElement)
        self._apply_fullscreen_state()

    # -- Navigation, Discover & shortcuts -----------------------------------

    def _prefetch_idle_showcase(self) -> None:
        if self._prefetch_started:
            return
        self._prefetch_started = True

        def _dl_slide(item: dict) -> dict | None:
            url = (item.get("poster") or "").replace("/s166/", "/s592/")
            if not url:
                return None
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    b64 = base64.b64encode(r.read(512 * 1024)).decode("ascii")
                return {
                    "title": item["title"],
                    "year": item["year"],
                    "type": item["type"],
                    "score": item["score"],
                    "rank": item["rank"],
                    "platform": item["platform"],
                    "accent": item["accent"],
                    "desc": item.get("desc", ""),
                    "dataUri": f"data:image/webp;base64,{b64}",
                }
            except Exception:
                return None

        def worker() -> None:
            if self.is_severed:
                return
            if not self._discover_cache:
                self._discover_cache = fetch_discover_catalog()
            picks = []
            seen_titles: set[str] = set()
            for sec in self._discover_cache or []:
                added = 0
                for it in sec.get("items", []):
                    key = (it.get("title") or "").strip().lower()
                    if key and key not in seen_titles and it.get("poster") and it.get("desc"):
                        seen_titles.add(key)
                        picks.append(it)
                        added += 1
                        if added >= 6:
                            break
            slides = []
            with ThreadPoolExecutor(max_workers=8) as pool:
                for res in pool.map(_dl_slide, picks[:48]):
                    if res is not None:
                        slides.append(res)
            if slides:
                random.shuffle(slides)
                self._idle_slides = slides

        threading.Thread(target=worker, daemon=True).start()

    def _load_more_discover_async(self, pkg: str) -> None:
        if not self._discover_cache:
            return
        sec = next((s for s in self._discover_cache if s["pkg"] == pkg), None)
        if not sec or not sec.get("hasNext") or not sec.get("endCursor"):
            return
        after = sec["endCursor"]
        start_rank = len(sec["items"]) + 1
        name = sec["name"]
        accent = sec["accent"]

        def worker() -> None:
            res = _fetch_platform_chart(pkg, name, accent, after=after, start_rank=start_rank, count=24)
            new_items = res.get("items") or []
            end_cursor = res.get("endCursor")
            has_next = bool(res.get("hasNext"))
            sec["items"].extend(new_items)
            sec["endCursor"] = end_cursor
            sec["hasNext"] = has_next
            args_js = f"{json.dumps(pkg)}, {json.dumps(new_items)}, {json.dumps(end_cursor)}, {json.dumps(has_next)}"

            def apply_ui() -> None:
                if self._core is not None and self._in_discover and not self.is_severed:
                    self._core.ExecuteScriptAsync(
                        f"window.__appendDiscoverItems && window.__appendDiscoverItems({args_js});"
                    )

            try:
                if not self.IsDisposed:
                    self.BeginInvoke(System.Action(apply_ui))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def open_discover(self, restore_state: bool = False) -> None:
        if self._core is None or self.is_severed:
            return
        self._in_discover = True
        self._local_doc_allowed = True
        self._update_discover_glow()
        initial_json = json.dumps(self._discover_cache) if self._discover_cache else "[]"
        profiles_json = json.dumps(self._profiles_data)
        state_json = json.dumps(self._discover_state) if (restore_state and self._discover_state) else "null"
        prompt_signin = (not restore_state) and (not self._discover_prompted)
        html = (
            DISCOVER_HTML.replace("__INITIAL_DATA__", initial_json)
            .replace("__INITIAL_PROFILES__", profiles_json)
            .replace("__INITIAL_STATE__", state_json)
            .replace("__PROMPT_SIGNIN__", "true" if prompt_signin else "false")
        )
        self._core.NavigateToString(html)
        if not self._discover_cache:
            self._load_discover_async()

    def _load_discover_async(self, force_refresh: bool = False) -> None:
        def worker() -> None:
            data = fetch_discover_catalog(force_refresh=force_refresh)
            self._discover_cache = data
            payload = json.dumps(data)

            def apply_ui() -> None:
                if self._core is not None and self._in_discover and not self.is_severed:
                    self._core.ExecuteScriptAsync(f"window.__setDiscoverCatalog && window.__setDiscoverCatalog({payload});")

            try:
                if not self.IsDisposed:
                    self.BeginInvoke(System.Action(apply_ui))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def go_home(self) -> None:
        if self._core is None:
            return
        self._in_discover = False
        self._discover_return_url = None
        self._update_discover_glow()
        if self.is_severed:
            self.set_severed(False, restore_url=HOME_URL)
        else:
            self._local_doc_allowed = False
            self._core.Navigate(HOME_URL)

    def _on_discover_return_page(self) -> bool:
        if not self._discover_return_url or self._core is None:
            return False
        src = (self._core.Source or "").replace("://www.", "://")
        ret = self._discover_return_url.replace("://www.", "://")
        return src == ret

    def _go_back(self) -> None:
        if self._core is None or self.is_severed:
            return
        if self._on_discover_return_page():
            self._discover_return_url = None
            self.open_discover(restore_state=True)
            return
        if self._core.CanGoBack:
            self._core.GoBack()

    def _go_forward(self) -> None:
        if self._core is not None and not self.is_severed and self._core.CanGoForward:
            self._core.GoForward()

    def _reload(self) -> None:
        if self._core is not None and not self.is_severed:
            self._core.Reload()

    def _handle_shortcut(self, key_data: Keys) -> bool:
        if key_data == (Keys.Alt | Keys.Left):
            self._go_back()
            return True
        if key_data == (Keys.Alt | Keys.Home):
            self.go_home()
            return True
        if key_data == (Keys.Control | Keys.R) or key_data == Keys.F5:
            self._reload()
            return True
        if key_data == (Keys.Control | Keys.Shift | Keys.X):
            self._toggle_sever()
            return True
        if key_data == Keys.F11:
            self._toggle_window_fullscreen()
            return True
        if key_data == Keys.Escape and self._user_fullscreen and not self._video_fullscreen:
            self._user_fullscreen = False
            self._apply_fullscreen_state()
            return True
        return False

    def _on_key_down(self, _sender, args) -> None:
        if self._handle_shortcut(args.KeyData):
            args.Handled = True
            args.SuppressKeyPress = True

    # -- Kill switch --------------------------------------------------------

    def _toggle_sever(self) -> None:
        self.set_severed(not self.is_severed)

    def set_severed(
        self, severed: bool, reason: str = "manual override", restore_url: str | None = None
    ) -> None:
        if self._core is None:
            return
        if severed:
            self._in_discover = False
            self._video_fullscreen = False
            self._apply_fullscreen_state()
            self._core.Stop()
            self._core.IsMuted = True
            self.is_severed = True
            slides = list(self._idle_slides)
            if slides:
                random.shuffle(slides)
                self._toolbar.Visible = False
            # WebView2 NavigateToString has a 2 MB limit; pass first 4 slides inline
            # and stream the rest via ExecuteScriptAsync after NavigationCompleted.
            head_slides = slides[:4]
            self._pending_idle_slides = slides[4:]
            html = (
                OFFLINE_TEMPLATE.replace("__REASON__", reason)
                .replace("__STAMP__", time.strftime("%Y-%m-%d %H:%M:%S"))
                .replace("__SLIDES__", json.dumps(head_slides))
            )
            self._local_doc_allowed = True
            self._core.NavigateToString(html)
        else:
            self._pending_idle_slides = []
            self._local_doc_allowed = False
            self.is_severed = False
            self._core.IsMuted = False
            self._toolbar.Visible = not self._video_fullscreen
            self._reset_idle_clock()
            self._core.Navigate(restore_url or self._last_good_url or HOME_URL)
        self._update_sever_ui()
        self._refresh_status()

    def _update_sever_ui(self) -> None:
        if self.is_severed:
            self._sever_button.Text = "Restore Connection"
            self._sever_button.bg_normal = Color.FromArgb(179, 38, 30)
            self._sever_button.bg_hover = Color.FromArgb(207, 49, 40)
            self._sever_button.bg_press = Color.FromArgb(150, 30, 24)
            self._sever_button.border_color = Color.FromArgb(255, 107, 107)
            self._sever_button.fg_color = Color.White
        else:
            self._sever_button.Text = "Sever Connection"
            self._sever_button.bg_normal = Color.FromArgb(28, 36, 50)
            self._sever_button.bg_hover = Color.FromArgb(39, 50, 68)
            self._sever_button.bg_press = Color.FromArgb(22, 29, 40)
            self._sever_button.border_color = Color.FromArgb(56, 70, 94)
            self._sever_button.fg_color = Color.FromArgb(232, 232, 238)
        self._sever_button.Invalidate()
        self._update_discover_glow()

    def _update_discover_glow(self) -> None:
        on_hydra = not self.is_severed and not self._in_discover
        self._discover_btn.set_glow(on_hydra)

    def _refresh_status(self) -> None:
        snap = (self.is_severed, self.popup_count, self.net_blocked, self.last_blocked_url)
        if snap == self._last_status_snapshot:
            return
        self._last_status_snapshot = snap
        self._state_badge.update_state(self.is_severed, self.popup_count, self.net_blocked)
        self._tooltip.SetToolTip(
            self._state_badge,
            f"Blocked pop-ups/redirects: {self.popup_count}\n"
            f"Blocked ad/tracker requests: {self.net_blocked}\n"
            f"Last blocked: {self.last_blocked_url or 'none'}",
        )

    def _note_popup(self, target: str) -> None:
        self.popup_count += 1
        self.last_blocked_url = target or "new window"
        self._set_blocked_text(f"⛔ {self.last_blocked_url}")
        self._refresh_status()

    def _on_stats_tick(self, _sender, _args) -> None:
        self._refresh_status()

    # -- Idle / sleep guard -------------------------------------------------

    def _reset_idle_clock(self) -> None:
        now = time.monotonic()
        self._last_activity_mono = now
        self._last_tick_mono = now
        self._last_sys_idle = _system_idle_seconds()

    def _on_idle_tick(self, _sender, _args) -> None:
        if self.is_severed or not self._idle_checkbox.checked:
            return
        sys_idle = _system_idle_seconds()
        now = time.monotonic()
        slept = (now - self._last_tick_mono) > 15.0
        self._last_tick_mono = now

        # Reset activity anchor on user input, or while media is actively playing
        # (unless the machine just woke from sleep/hibernate).
        playing_audio = bool(self._core is not None and self._core.IsDocumentPlayingAudio)
        if sys_idle < self._last_sys_idle or (playing_audio and not slept):
            self._last_activity_mono = now
        self._last_sys_idle = sys_idle

        idle_mins = self._idle_spin.value
        limit = idle_mins * 60
        idle_for = now - self._last_activity_mono
        if not playing_audio:
            idle_for = max(idle_for, sys_idle)
        if idle_for >= limit:
            self.set_severed(True, reason=f"no input for {idle_mins} min")

    # -- Cleanup ------------------------------------------------------------

    def _on_closing(self, _sender, _args) -> None:
        self._stats_timer.Stop()
        self._idle_timer.Stop()
        self._discover_btn.set_glow(False)
        self._state_badge._anim_timer.Stop()
        self.is_severed = True
        if self._core is not None:
            try:
                self._core.Stop()
                self._core.IsMuted = True
            except Exception:
                pass
        try:
            self._webview.Dispose()
        except Exception:
            pass
        shutil.rmtree(self._temp_dir, ignore_errors=True)


def _log_ui_exception(_sender, args) -> None:
    """Log unhandled UI-thread exceptions without popping a blocking modal dialog."""
    try:
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        log_dir = os.path.join(base, "HydraStreamer")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "error.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) > 512 * 1024:
            os.replace(log_path, log_path + ".old")
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] UI ThreadException: {args.Exception}\n")
    except Exception:
        pass


def main() -> int:
    Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException)
    Application.ThreadException += _log_ui_exception
    Application.EnableVisualStyles()
    Application.SetCompatibleTextRenderingDefault(False)
    form = HydraStreamerForm()
    Application.Run(form)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
