"""gui/mini_browser.py — Instant (<1s) Controllable WebKit2GTK Mini Browser for JARVIS.

Single-instance built-in browser powered by Linux `python3-gi` + `WebKit2 4.1/4.0`
with persistent SQLite cookies, zero Chrome/system-browser fallback, OAuth capture,
and a local 127.0.0.1 HTTP + `run_javascript` automation bridge so JARVIS can
research, navigate, click, type, scroll, and read pages directly inside the app.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

_BASE_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_PROFILE_DIR = _BASE_DIR / "memory" / "webkit_profile"
_CTL_FILE = _DEFAULT_PROFILE_DIR / "mini_browser_ctl.json"

_WEBKIT_READY_CACHE: Optional[bool] = None


def is_webkit_available() -> bool:
    """Return True if PyGObject (`gi`) + WebKit2 typelibs exist (never imports Gtk in Qt process)."""
    global _WEBKIT_READY_CACHE
    if _WEBKIT_READY_CACHE is not None:
        return _WEBKIT_READY_CACHE
    import importlib.util
    if importlib.util.find_spec("gi") is None:
        _WEBKIT_READY_CACHE = False
        return False
    typelib_roots = (
        Path("/usr/lib/x86_64-linux-gnu/girepository-1.0"),
        Path("/usr/lib/aarch64-linux-gnu/girepository-1.0"),
        Path("/usr/lib/girepository-1.0"),
        Path("/usr/lib64/girepository-1.0"),
    )
    for root in typelib_roots:
        if (root / "WebKit2-4.1.typelib").is_file() or (root / "WebKit2-4.0.typelib").is_file():
            _WEBKIT_READY_CACHE = True
            return True
    try:
        r = subprocess.run(
            [sys.executable, "-c",
             "import gi; gi.require_version('WebKit2','4.1'); from gi.repository import WebKit2, Gtk"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        _WEBKIT_READY_CACHE = (r.returncode == 0)
    except Exception:
        _WEBKIT_READY_CACHE = False
    return bool(_WEBKIT_READY_CACHE)


def extract_oauth_code(url: str) -> str:
    """Extract `?code=...` from an OAuth callback redirect URL, or '' if absent."""
    u = str(url or "").strip()
    if "code=" not in u:
        return ""
    try:
        parsed = urlparse(u)
        vals = parse_qs(parsed.query).get("code")
        if vals and vals[0].strip():
            return vals[0].strip()
    except Exception:
        pass
    return ""


def _ctl_http(port: int, path: str, payload: Optional[dict] = None,
              method: Optional[str] = None, timeout: float = 4.0) -> dict[str, Any]:
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_method = method or ("POST" if payload is not None else "GET")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=req_method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {"ok": True}


def get_live_controller_port() -> Optional[int]:
    """Return loopback port of the currently open Mini Browser, or None if not running."""
    if not _CTL_FILE.is_file():
        return None
    try:
        meta = json.loads(_CTL_FILE.read_text(encoding="utf-8"))
        port = int(meta.get("port") or 0)
        pid = int(meta.get("pid") or 0)
        if port <= 0:
            return None
        if pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return None
            except PermissionError:
                pass
        res = _ctl_http(port, "/health", timeout=2.5)
        if isinstance(res, dict) and res.get("ok"):
            return port
    except Exception:
        pass
    return None


def ensure_mini_browser(
    url: str = "",
    profile: str = "default",
    title: str = "JARVIS Mini Browser",
    timeout_s: float = 20.0,
) -> Optional[int]:
    """Reuse the open Mini Browser (or launch it once) and navigate to `url` if provided."""
    target = str(url or "").strip()
    live_port = get_live_controller_port()
    if live_port is not None:
        if target and target.startswith(("http://", "https://", "about:", "file://")):
            try:
                _ctl_http(live_port, "/navigate", {"url": target}, timeout=2.5)
            except Exception:
                pass
        return live_port

    if not is_webkit_available():
        return None

    proc = open_mini_browser(target or "https://www.google.com", profile=profile, title=title)
    if proc is None:
        return None

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        live_port = get_live_controller_port()
        if live_port is not None:
            return live_port
        if proc.poll() is not None:
            break
        time.sleep(0.08)
    return get_live_controller_port()


def mini_browser_request(
    path: str,
    payload: Optional[dict] = None,
    *,
    method: Optional[str] = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Send an action/query to the built-in controllable Mini Browser (launches if needed)."""
    port = ensure_mini_browser()
    if port is None:
        return {"ok": False, "error": "WebKit2 Mini Browser is unavailable on this host."}
    try:
        return _ctl_http(port, path, payload, method=method, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def open_mini_browser(
    url: str,
    profile: str = "default",
    title: str = "JARVIS Mini Browser",
    oauth_out: Optional[str] = None,
    on_oauth_code: Optional[Callable[[str], None]] = None,
) -> Optional[subprocess.Popen]:
    """Open `url` in JARVIS's single-instance WebKit2 Mini Browser (never Chrome/system browser)."""
    target = str(url or "").strip()
    if not target.startswith(("http://", "https://", "about:", "file://")):
        return None

    # Reuse the already-open Mini Browser whenever no isolated OAuth stdout watcher is requested.
    if not oauth_out and on_oauth_code is None:
        live_port = get_live_controller_port()
        if live_port is not None:
            try:
                _ctl_http(live_port, "/navigate", {"url": target}, timeout=2.5)
                return None
            except Exception:
                pass

    script = str(Path(__file__).resolve())
    cmd = [sys.executable, script, "--url", target, "--profile", profile, "--title", title]
    if oauth_out:
        cmd.extend(["--oauth-out", str(oauth_out)])
    if on_oauth_code is not None and not oauth_out:
        cmd.append("--capture-oauth")

    try:
        _DEFAULT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        log_fp = (_DEFAULT_PROFILE_DIR / "mini_browser.log").open("a", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if on_oauth_code is not None else log_fp,
            stderr=log_fp,
            text=True,
            close_fds=True,
            start_new_session=True,
        )
        if on_oauth_code is None:
            log_fp.close()
        if on_oauth_code is not None and proc.stdout is not None:
            def _watch_stdout() -> None:
                try:
                    for raw in iter(proc.stdout.readline, ""):
                        s = raw.strip()
                        if s.startswith("OAUTH_CODE:"):
                            code = s.split(":", 1)[1].strip()
                            if code:
                                on_oauth_code(code)
                                break
                except Exception:
                    pass

            threading.Thread(target=_watch_stdout, daemon=True, name="mini-browser-oauth").start()
        return proc
    except Exception:
        return None


def _run_gtk_window(
    url: str,
    profile: str,
    title: str,
    oauth_out: str,
    capture_oauth: bool,
) -> int:
    os.environ.setdefault("WEBKIT_DISABLE_COMPOSITING_MODE", "1")
    os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
    import gi  # type: ignore

    webkit_ver = None
    for ver in ("4.1", "4.0"):
        try:
            gi.require_version("WebKit2", ver)
            webkit_ver = ver
            break
        except Exception:
            continue
    if webkit_ver is None:
        return 2
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk, WebKit2  # type: ignore

    safe_prof = "".join(c if c.isalnum() or c in "-_" else "_" for c in (profile or "default")) or "default"
    prof_dir = _DEFAULT_PROFILE_DIR / safe_prof
    data_dir = prof_dir / "data"
    cache_dir = prof_dir / "cache"
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Low-RAM WebKit2 memory pressure guard: aggressive GC without killing live tabs/videos
    mps = None
    try:
        if hasattr(WebKit2, "MemoryPressureSettings"):
            mps = WebKit2.MemoryPressureSettings()
            mps.set_memory_limit(360)
            mps.set_poll_interval(6.0)
            mps.set_kill_threshold(0.0)
            mps.set_strict_threshold(0.75)
            mps.set_conservative_threshold(0.45)
    except Exception:
        mps = None

    mgr = WebKit2.WebsiteDataManager(
        base_data_directory=str(data_dir),
        base_cache_directory=str(cache_dir),
    )
    try:
        if mps is not None and hasattr(mgr, "set_memory_pressure_settings"):
            mgr.set_memory_pressure_settings(mps)
    except Exception:
        pass
    cookie_mgr = mgr.get_cookie_manager()
    cookie_mgr.set_persistent_storage(
        str(prof_dir / "cookies.sqlite"),
        WebKit2.CookiePersistentStorage.SQLITE,
    )
    ctx = WebKit2.WebContext.new_with_website_data_manager(mgr)
    try:
        ctx.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)
    except Exception:
        pass

    # Prefer fast H.264 over heavy software AV1/VP9 on low-RAM / older dual-core CPUs
    ucm_shared = WebKit2.UserContentManager()
    try:
        _h264_script = WebKit2.UserScript(
            """
            (function(){
              if (window.__jarvisCodecGuard) return;
              window.__jarvisCodecGuard = true;
              const h = (location.hostname || '').toLowerCase();
              const forceH264 = /(^|\\.)(youtube\\.com|youtube-nocookie\\.com|youtu\\.be|twitch\\.tv|vimeo\\.com)$/.test(h);
              const blocked = (t) => {
                const s = String(t || '').toLowerCase();
                if (/av01|av1/.test(s)) return true;
                if (forceH264 && /vp0?9|vp0?8/.test(s)) return true;
                return false;
              };
              const origCanPlay = HTMLMediaElement.prototype.canPlayType;
              HTMLMediaElement.prototype.canPlayType = function(t){
                if (blocked(t)) return '';
                return origCanPlay.call(this, t);
              };
              if (window.MediaSource && MediaSource.isTypeSupported) {
                const origMSE = MediaSource.isTypeSupported.bind(MediaSource);
                MediaSource.isTypeSupported = function(t){
                  if (blocked(t)) return false;
                  return origMSE(t);
                };
              }
              if (navigator.mediaCapabilities && typeof navigator.mediaCapabilities.decodingInfo === 'function') {
                const proto = Object.getPrototypeOf(navigator.mediaCapabilities);
                const origDec = proto.decodingInfo;
                if (typeof origDec === 'function') {
                  proto.decodingInfo = function(cfg){
                    try {
                      const v = cfg && cfg.video;
                      if (v) {
                        if (blocked(v.contentType)) {
                          return Promise.resolve({supported:false, smooth:false, powerEfficient:false});
                        }
                        if (forceH264 && ((v.height && v.height > 720) || (v.framerate && v.framerate > 35))) {
                          return origDec.call(this, cfg).then(r => Object.assign({}, r, {smooth:false, powerEfficient:false}));
                        }
                      }
                    } catch(_) {}
                    return origDec.call(this, cfg);
                  };
                }
              }
            })();
            """,
            WebKit2.UserContentInjectedFrames.ALL_FRAMES,
            WebKit2.UserScriptInjectionTime.START,
            None,
            None,
        )
        ucm_shared.add_script(_h264_script)
        _yt_lite_css = WebKit2.UserStyleSheet(
            "#cinematics,#cinematics-container,ytd-watch-flexy #cinematics{display:none!important}"
            "ytd-app,ytd-watch-flexy{backdrop-filter:none!important;-webkit-backdrop-filter:none!important}",
            WebKit2.UserContentInjectedFrames.ALL_FRAMES,
            WebKit2.UserStyleLevel.USER,
            ["*://*.youtube.com/*", "*://*.youtu.be/*"],
            None,
        )
        ucm_shared.add_style_sheet(_yt_lite_css)
    except Exception:
        pass

    downloads_dir = Path.home() / "Downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    def _unique_download_path(suggested: str) -> Path:
        clean_name = os.path.basename(str(suggested or "").strip()) or "download.bin"
        clean_name = clean_name.replace("\x00", "")
        cand = downloads_dir / clean_name
        if not cand.exists():
            return cand
        stem, suf = cand.stem, cand.suffix
        for n in range(1, 500):
            nxt = downloads_dir / f"{stem} ({n}){suf}"
            if not nxt.exists():
                return nxt
        return downloads_dir / f"{stem}_{int(time.time())}{suf}"

    download_history: list[dict[str, Any]] = []

    def _seed_existing_downloads() -> None:
        try:
            recent = sorted(
                (p for p in downloads_dir.iterdir() if p.is_file() and not p.name.startswith(".")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:12]
            for p in recent:
                download_history.append({
                    "name": p.name,
                    "path": str(p),
                    "status": "saved",
                    "progress": 100,
                    "bytes": p.stat().st_size,
                })
        except Exception:
            pass

    _seed_existing_downloads()

    def _refresh_downloads_ui() -> None:
        def _upd():
            for child in list(dl_list_box.get_children()):
                dl_list_box.remove(child)
            if not download_history:
                empty_l = Gtk.Label(label="No downloads yet — files save automatically to ~/Downloads")
                empty_l.set_xalign(0.0)
                dl_list_box.pack_start(empty_l, False, False, 2)
            else:
                for item in download_history[:10]:
                    mb = float(item.get("bytes", 0)) / (1024.0 * 1024.0)
                    st = item.get("status", "saved")
                    pct = int(item.get("progress", 0))
                    row_lbl = Gtk.Label(
                        label=f"• {item['name']} — {st} ({pct}%, {mb:.2f} MB)"
                    )
                    row_lbl.set_xalign(0.0)
                    dl_list_box.pack_start(row_lbl, False, False, 1)
            dl_list_box.show_all()
            return False

        GLib.idle_add(_upd)

    def _on_download_started(_ctx, dl):
        dl_entry: dict[str, Any] = {"name": "download", "path": "", "status": "starting", "progress": 0, "bytes": 0}
        download_history.insert(0, dl_entry)

        def _set_status(msg_txt: str) -> None:
            GLib.idle_add(lambda t=msg_txt: (status_lbl.set_text(t), False)[1])

        def _decide(_dl, suggested):
            dest = _unique_download_path(suggested)
            dl_entry["name"] = dest.name
            dl_entry["path"] = str(dest)
            dl_entry["status"] = "downloading"
            _dl.set_destination(dest.as_uri())
            _set_status(f"⬇ Starting download: {dest.name}…")
            _refresh_downloads_ui()
            return True

        def _progress(_dl, data_len):
            dl_entry["bytes"] += int(data_len or 0)
            pct = int(max(0.0, min(1.0, _dl.get_estimated_progress() or 0.0)) * 100)
            dl_entry["progress"] = pct
            mb = dl_entry["bytes"] / (1024.0 * 1024.0)
            _set_status(f"⬇ Downloading {dl_entry['name']}: {pct}% ({mb:.1f} MB)")
            _refresh_downloads_ui()

        def _finished(_dl):
            dl_entry["status"] = "saved"
            dl_entry["progress"] = 100
            _set_status(f"✓ Saved to ~/Downloads/{dl_entry['name']}")
            _refresh_downloads_ui()

        def _failed(_dl, err):
            msg = str(getattr(err, "message", err) or "failed")
            dl_entry["status"] = f"failed: {msg}"
            _set_status(f"✖ Download failed ({dl_entry['name']}): {msg}")
            _refresh_downloads_ui()

        dl.connect("decide-destination", _decide)
        dl.connect("received-data", _progress)
        dl.connect("finished", _finished)
        dl.connect("failed", _failed)

    ctx.connect("download-started", _on_download_started)

    win = Gtk.Window(title=title)
    win.set_default_size(1080, 760)
    win.connect("destroy", Gtk.main_quit)

    css = Gtk.CssProvider()
    css.load_from_data(
        b"window, box { background-color: #0d1117; color: #dbe6f2; }"
        b"entry { background-color: #131922; color: #f8fafc; border: 1px solid #33475e; padding: 4px 8px; }"
        b"button { background-color: #1a2230; color: #dbe6f2; border: 1px solid #33475e; padding: 4px 9px; }"
        b"notebook header { background-color: #090d13; }"
        b"notebook tab { background-color: #131922; color: #94a3b8; padding: 3px 8px; border: 1px solid #223042; }"
        b"notebook tab:checked { background-color: #1c293b; color: #38bdf8; border-color: #38bdf8; }"
        b"button.tab-close-btn { padding: 0 5px; border: none; background: transparent; color: #94a3b8; }"
    )
    screen = Gdk.Screen.get_default()
    if screen is not None:
        Gtk.StyleContext.add_provider_for_screen(
            screen, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    win.add(vbox)

    bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    bar.set_margin_top(6)
    bar.set_margin_bottom(4)
    bar.set_margin_start(8)
    bar.set_margin_end(8)

    btn_back = Gtk.Button(label="◀")
    btn_fwd = Gtk.Button(label="▶")
    btn_reload = Gtk.Button(label="↻")
    btn_new_tab = Gtk.Button(label="＋ New Tab")
    btn_new_tab.set_tooltip_text("Open New Tab (Ctrl+T)")
    btn_prev_tab = Gtk.Button(label="◀ Tab")
    btn_prev_tab.set_tooltip_text("Previous Tab (Ctrl+PgUp)")
    btn_next_tab = Gtk.Button(label="Tab 1/1 ▶")
    btn_next_tab.set_tooltip_text("Next / Switch Tab (Ctrl+Tab)")
    url_entry = Gtk.Entry()
    url_entry.set_text(url)
    btn_downloads = Gtk.Button(label="⬇ Downloads")
    btn_downloads.set_tooltip_text("Show Downloads List & Progress (Ctrl+J)")
    btn_mpv = Gtk.Button(label="🎬 MPV")
    btn_mpv.set_tooltip_text("Play current video/YouTube tab in ultra-low-RAM MPV player (~50MB RAM)")
    btn_clean_ram = Gtk.Button(label="🧹 RAM")
    btn_clean_ram.set_tooltip_text("Free browser memory & disk cache while keeping sign-ins")
    jarvis_badge = Gtk.Label(label="🤖 JARVIS")
    jarvis_badge.set_margin_start(4)

    bar.pack_start(btn_back, False, False, 0)
    bar.pack_start(btn_fwd, False, False, 0)
    bar.pack_start(btn_reload, False, False, 0)
    bar.pack_start(btn_new_tab, False, False, 0)
    bar.pack_start(btn_prev_tab, False, False, 0)
    bar.pack_start(btn_next_tab, False, False, 0)
    bar.pack_start(url_entry, True, True, 0)
    bar.pack_start(btn_mpv, False, False, 0)
    bar.pack_start(btn_clean_ram, False, False, 0)
    bar.pack_start(btn_downloads, False, False, 0)
    bar.pack_start(jarvis_badge, False, False, 0)
    vbox.pack_start(bar, False, False, 0)

    # Collapsible Downloads Panel
    dl_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    dl_panel.set_margin_start(10)
    dl_panel.set_margin_end(10)
    dl_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    dl_title = Gtk.Label(label="⬇ Downloads (~/Downloads)")
    dl_title.set_xalign(0.0)
    btn_open_dl_dir = Gtk.Button(label="📁 Open Folder")
    btn_open_dl_dir.connect("clicked", lambda *_: subprocess.Popen(["xdg-open", str(downloads_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    btn_hide_dl = Gtk.Button(label="✕")
    dl_hdr.pack_start(dl_title, True, True, 0)
    dl_hdr.pack_start(btn_open_dl_dir, False, False, 0)
    dl_hdr.pack_start(btn_hide_dl, False, False, 0)
    dl_panel.pack_start(dl_hdr, False, False, 0)
    dl_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    dl_panel.pack_start(dl_list_box, False, False, 2)
    dl_panel.set_no_show_all(True)
    vbox.pack_start(dl_panel, False, False, 2)

    def _toggle_downloads_panel(*_a) -> None:
        if dl_panel.get_visible():
            dl_panel.hide()
        else:
            _refresh_downloads_ui()
            dl_panel.show()
            dl_hdr.show_all()
            dl_list_box.show_all()

    btn_downloads.connect("clicked", _toggle_downloads_panel)
    btn_hide_dl.connect("clicked", lambda *_: dl_panel.hide())

    # Multi-Tab Notebook
    notebook = Gtk.Notebook()
    notebook.set_scrollable(True)
    notebook.set_show_tabs(True)

    status_lbl = Gtk.Label(label="Built-in WebKit2 Browser (Ctrl+T New Tab · Ctrl+Tab Switch · Ctrl+J Downloads · no Chrome)")
    status_lbl.set_xalign(0.0)
    status_lbl.set_margin_start(10)
    vbox.pack_start(notebook, True, True, 0)
    vbox.pack_start(status_lbl, False, False, 2)

    captured = {"done": False}
    state_ref: dict[str, Any] = {"url": url, "title": title, "tabs": 1}

    def _current_webview() -> WebKit2.WebView:
        idx = notebook.get_current_page()
        pg = notebook.get_nth_page(idx) if idx >= 0 else None
        return pg if pg is not None else notebook.get_nth_page(0)

    def _check_oauth(uri: str) -> None:
        if captured["done"] or not (capture_oauth or oauth_out):
            return
        if "oauth-callback" in uri or "127.0.0.1" in uri or "localhost" in uri:
            code = extract_oauth_code(uri)
            if code:
                captured["done"] = True
                if oauth_out:
                    try:
                        Path(oauth_out).write_text(code, encoding="utf-8")
                    except Exception:
                        pass
                print(f"OAUTH_CODE:{code}", flush=True)
                status_lbl.set_text("✓ Sign-in captured! Returning to JARVIS...")
                GLib.timeout_add(1100, win.close)

    def _on_perm_req(wv, req):
        try:
            cur_uri = wv.get_uri() or ""
            if ("127.0.0.1" in cur_uri or "localhost" in cur_uri) and hasattr(
                WebKit2, "UserMediaPermissionRequest"
            ) and isinstance(req, WebKit2.UserMediaPermissionRequest):
                req.allow()
                return True
        except Exception:
            pass
        return False

    def _clear_ram_cache(*_a) -> None:
        try:
            types = WebKit2.WebsiteDataTypes.MEMORY_CACHE | WebKit2.WebsiteDataTypes.DISK_CACHE
            mgr.clear(types, 0, None, None, None)
        except Exception:
            pass
        try:
            ctx.clear_cache()
        except Exception:
            pass
        # Pause media in background tabs to reclaim decoder buffers immediately
        cur_idx = notebook.get_current_page()
        for i in range(notebook.get_n_pages()):
            if i == cur_idx:
                continue
            pg = notebook.get_nth_page(i)
            try:
                pg.run_javascript("document.querySelectorAll('video,audio').forEach(m=>{try{m.pause()}catch(e){}})", None, None, None)
            except Exception:
                pass
        status_lbl.set_text("✓ Browser cache cleared & background media paused (logins preserved)")

    def _play_current_in_mpv(*_a) -> None:
        cur = _current_webview()
        target = (cur.get_uri() or url_entry.get_text() or "").strip()
        if not target.startswith(("http://", "https://")):
            status_lbl.set_text("⚠ Open a YouTube or video URL first to play in MPV")
            return
        try:
            cur.run_javascript("document.querySelectorAll('video,audio').forEach(m=>{try{m.pause()}catch(e){}})", None, None, None)
        except Exception:
            pass
        import shutil as _sh
        mpv_bin = _sh.which("mpv") or _sh.which("celluloid")
        if not mpv_bin:
            status_lbl.set_text("⚠ mpv not installed")
            return
        try:
            subprocess.Popen(
                [mpv_bin, "--force-window=yes", target],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            status_lbl.set_text(f"🎬 Playing in low-RAM MPV: {target[:65]}")
        except Exception as exc:
            status_lbl.set_text(f"✖ MPV failed: {exc}")

    btn_clean_ram.connect("clicked", _clear_ram_cache)
    btn_mpv.connect("clicked", _play_current_in_mpv)

    def _close_tab_widget(wv: WebKit2.WebView) -> None:
        n_pages = notebook.get_n_pages()
        if n_pages <= 1:
            wv.load_uri("https://www.google.com")
            return
        idx = notebook.page_num(wv)
        if idx >= 0:
            try:
                wv.stop_loading()
                wv.load_uri("about:blank")
            except Exception:
                pass
            notebook.remove_page(idx)
            wv.destroy()
            _clear_ram_cache()
            state_ref["tabs"] = notebook.get_n_pages()

    def _add_tab(target_url: str = "https://www.google.com", switch_to: bool = True) -> WebKit2.WebView:
        try:
            wv = WebKit2.WebView(web_context=ctx, user_content_manager=ucm_shared)
        except Exception:
            wv = WebKit2.WebView.new_with_context(ctx)
        settings = wv.get_settings()
        try:
            settings.set_enable_javascript(True)
            settings.set_javascript_can_open_windows_automatically(True)
            settings.set_enable_webgl(False)
            if hasattr(settings, "set_enable_media"):
                settings.set_enable_media(True)
            if hasattr(settings, "set_enable_mediasource"):
                settings.set_enable_mediasource(True)
            if hasattr(settings, "set_media_playback_requires_user_gesture"):
                settings.set_media_playback_requires_user_gesture(False)
            if hasattr(settings, "set_enable_page_cache"):
                settings.set_enable_page_cache(False)
            if hasattr(settings, "set_enable_smooth_scrolling"):
                settings.set_enable_smooth_scrolling(False)
            if hasattr(settings, "set_hardware_acceleration_policy"):
                settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.NEVER)
            if hasattr(settings, "set_enable_media_stream"):
                settings.set_enable_media_stream(True)
            if hasattr(settings, "set_enable_webrtc"):
                settings.set_enable_webrtc(True)
            settings.set_user_agent(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        except Exception:
            pass

        tab_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tab_lbl = Gtk.Label(label="Loading…")
        tab_lbl.set_max_width_chars(22)
        tab_close = Gtk.Button(label="✕")
        tab_close.set_relief(Gtk.ReliefStyle.NONE)
        tab_close.get_style_context().add_class("tab-close-btn")
        tab_close.connect("clicked", lambda *_: _close_tab_widget(wv))
        tab_box.pack_start(tab_lbl, True, True, 0)
        tab_box.pack_start(tab_close, False, False, 0)
        tab_box.show_all()

        def _on_uri(cur_wv, _param) -> None:
            uri = cur_wv.get_uri() or ""
            if uri:
                if cur_wv is _current_webview():
                    state_ref["url"] = uri
                    url_entry.set_text(uri)
                _check_oauth(uri)

        def _on_title(cur_wv, _param) -> None:
            t = (cur_wv.get_title() or "").strip()
            if t:
                tab_lbl.set_text((t[:20] + "…") if len(t) > 21 else t)
                if cur_wv is _current_webview():
                    state_ref["title"] = t
                    win.set_title(f"{t} — JARVIS Mini Browser")

        def _on_create(cur_wv, nav_action):
            try:
                uri = nav_action.get_request().get_uri() or ""
                if uri:
                    _add_tab(uri, switch_to=True)
            except Exception:
                pass
            return None

        wv.connect("permission-request", _on_perm_req)
        wv.connect("create", _on_create)
        wv.connect("notify::uri", _on_uri)
        wv.connect("notify::title", _on_title)

        wv.show()
        idx = notebook.append_page(wv, tab_box)
        notebook.set_tab_reorderable(wv, True)
        state_ref["tabs"] = notebook.get_n_pages()
        if switch_to:
            notebook.set_current_page(idx)
            url_entry.set_text(target_url)
        wv.load_uri(target_url)
        return wv

    def _sync_tab_switcher_label() -> None:
        n = max(1, notebook.get_n_pages())
        cur = max(0, notebook.get_current_page()) + 1
        btn_next_tab.set_label(f"Tab {cur}/{n} ▶")

    def _cycle_tab(step: int) -> None:
        n = notebook.get_n_pages()
        if n > 1:
            notebook.set_current_page((notebook.get_current_page() + step) % n)
        _sync_tab_switcher_label()

    def _on_tab_switched(_nb, page, _page_num) -> None:
        if page is None:
            return
        uri = page.get_uri() or state_ref.get("url") or ""
        ttl = (page.get_title() or "").strip()
        if uri:
            state_ref["url"] = uri
            url_entry.set_text(uri)
        if ttl:
            state_ref["title"] = ttl
            win.set_title(f"{ttl} — JARVIS Mini Browser")
        _sync_tab_switcher_label()

    notebook.connect("switch-page", _on_tab_switched)
    notebook.connect("page-added", lambda *_: _sync_tab_switcher_label())
    notebook.connect("page-removed", lambda *_: _sync_tab_switcher_label())

    btn_back.connect("clicked", lambda *_: _current_webview().go_back())
    btn_fwd.connect("clicked", lambda *_: _current_webview().go_forward())
    btn_reload.connect("clicked", lambda *_: _current_webview().reload())
    btn_new_tab.connect("clicked", lambda *_: _add_tab("https://www.google.com", switch_to=True))
    btn_prev_tab.connect("clicked", lambda *_: _cycle_tab(-1))
    btn_next_tab.connect("clicked", lambda *_: _cycle_tab(1))
    url_entry.connect("activate", lambda e: _current_webview().load_uri(
        e.get_text().strip() if "://" in e.get_text() else "https://" + e.get_text().strip()
    ))

    def _on_key_press(_w, ev) -> bool:
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        if not ctrl:
            return False
        kv = ev.keyval
        if kv in (Gdk.KEY_t, Gdk.KEY_T):
            _add_tab("https://www.google.com", switch_to=True)
            return True
        if kv in (Gdk.KEY_w, Gdk.KEY_W):
            _close_tab_widget(_current_webview())
            return True
        if kv in (Gdk.KEY_j, Gdk.KEY_J):
            _toggle_downloads_panel()
            return True
        if kv in (Gdk.KEY_Tab, Gdk.KEY_Page_Down):
            n = notebook.get_n_pages()
            if n > 1:
                notebook.set_current_page((notebook.get_current_page() + 1) % n)
            return True
        if kv in (Gdk.KEY_ISO_Left_Tab, Gdk.KEY_Page_Up):
            n = notebook.get_n_pages()
            if n > 1:
                notebook.set_current_page((notebook.get_current_page() - 1) % n)
            return True
        return False

    win.connect("key-press-event", _on_key_press)

    # ── Local HTTP -> GTK thread automation helpers ────────────────────────────
    def _run_on_gtk(fn: Callable[[], Any], timeout: float = 5.0) -> Any:
        q: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def _cb():
            try:
                q.put((True, fn()))
            except Exception as exc:
                q.put((False, str(exc)))
            return False

        GLib.idle_add(_cb)
        ok, val = q.get(timeout=timeout)
        if not ok:
            raise RuntimeError(val)
        return val

    def _eval_js_json(js_body: str, timeout: float = 6.0) -> Any:
        q: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)
        wrapped = f"(function(){{ try {{ return JSON.stringify((function(){{ {js_body} }})()); }} catch(e) {{ return JSON.stringify({{ok:false,error:String(e)}}); }} }})()"

        def _invoke():
            wv = _current_webview()
            def _done(cur_wv, res, _ud):
                try:
                    js_res = cur_wv.run_javascript_finish(res)
                    val_obj = js_res.get_js_value() if hasattr(js_res, "get_js_value") else None
                    raw_s = val_obj.to_string() if val_obj is not None and hasattr(val_obj, "to_string") else ""
                    q.put((True, json.loads(raw_s) if raw_s else {"ok": True}))
                except Exception as exc:
                    q.put((False, str(exc)))

            wv.run_javascript(wrapped, None, _done, None)
            return False

        GLib.idle_add(_invoke)
        try:
            ok, val = q.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "error": "WebView JS evaluation timed out while page is loading"}
        if not ok:
            return {"ok": False, "error": val}
        return val if isinstance(val, dict) else {"ok": True, "value": val}

    class _CtlHandler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def _reply(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _body(self) -> dict[str, Any]:
            ln = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(ln).decode("utf-8", errors="replace") if ln > 0 else "{}"
            try:
                return json.loads(raw) if raw.strip() else {}
            except Exception:
                return {}

        def do_GET(self):
            p = self.path.split("?", 1)[0]
            try:
                if p == "/health":
                    self._reply(200, {"ok": True, **state_ref})
                elif p == "/state":
                    res = _run_on_gtk(lambda: {"ok": True, "url": _current_webview().get_uri() or state_ref["url"], "title": _current_webview().get_title() or state_ref["title"], "active_tab": notebook.get_current_page(), "tab_count": notebook.get_n_pages()})
                    self._reply(200, res)
                elif p == "/tabs":
                    def _list_tabs():
                        tabs = []
                        for i in range(notebook.get_n_pages()):
                            pg = notebook.get_nth_page(i)
                            tabs.append({"index": i, "url": pg.get_uri() or "", "title": pg.get_title() or ""})
                        return {"ok": True, "active_index": notebook.get_current_page(), "tabs": tabs}
                    self._reply(200, _run_on_gtk(_list_tabs))
                elif p == "/downloads":
                    self._reply(200, {"ok": True, "downloads_dir": str(downloads_dir), "downloads": download_history[:25]})
                elif p == "/text":
                    res = _eval_js_json("return {ok:true, url:location.href, title:document.title, text:(document.body?document.body.innerText:'').slice(0, 14000)};")
                    self._reply(200, res)
                elif p == "/elements":
                    res = _eval_js_json("""
                        const out = [];
                        const els = document.querySelectorAll('a,button,input,textarea,select,[role=button]');
                        for (let i = 0; i < els.length && out.length < 100; i++) {
                          const el = els[i];
                          const r = el.getBoundingClientRect();
                          if (r.width < 2 || r.height < 2) continue;
                          const txt = (el.innerText || el.value || el.placeholder || el.getAttribute('aria-label') || '').trim().slice(0, 60);
                          out.push({tag: el.tagName.toLowerCase(), type: el.type || '', text: txt, id: el.id || '', name: el.name || ''});
                        }
                        return {ok: true, url: location.href, title: document.title, elements: out};
                    """)
                    self._reply(200, res)
                else:
                    self._reply(404, {"ok": False, "error": "Unknown GET path"})
            except Exception as exc:
                self._reply(500, {"ok": False, "error": str(exc)})

        def do_POST(self):
            p = self.path.split("?", 1)[0]
            body = self._body()
            try:
                if p == "/navigate":
                    u = str(body.get("url") or "").strip()
                    if not u:
                        self._reply(400, {"ok": False, "error": "url required"})
                        return
                    def _nav():
                        win.deiconify()
                        win.present()
                        wv = _current_webview()
                        wv.load_uri(u)
                        state_ref["url"] = u
                        status_lbl.set_text(f"Loaded: {u[:90]}")
                        return True
                    _run_on_gtk(_nav)
                    self._reply(200, {"ok": True, "url": u})
                elif p == "/new_tab":
                    u = str(body.get("url") or "https://www.google.com").strip()
                    def _nt():
                        win.deiconify()
                        win.present()
                        _add_tab(u, switch_to=True)
                        return {"ok": True, "url": u, "active_tab": notebook.get_current_page(), "tab_count": notebook.get_n_pages()}
                    self._reply(200, _run_on_gtk(_nt))
                elif p == "/switch_tab":
                    idx_raw = body.get("index")
                    needle = str(body.get("title") or body.get("url") or "").lower().strip()
                    def _sw():
                        n = notebook.get_n_pages()
                        chosen = -1
                        if idx_raw is not None:
                            i = int(idx_raw)
                            if 0 <= i < n:
                                chosen = i
                        elif needle:
                            for i in range(n):
                                pg = notebook.get_nth_page(i)
                                if needle in (pg.get_title() or "").lower() or needle in (pg.get_uri() or "").lower():
                                    chosen = i
                                    break
                        if chosen < 0:
                            return {"ok": False, "error": "Matching tab not found"}
                        notebook.set_current_page(chosen)
                        pg = notebook.get_nth_page(chosen)
                        return {"ok": True, "active_tab": chosen, "url": pg.get_uri() or "", "title": pg.get_title() or ""}
                    self._reply(200, _run_on_gtk(_sw))
                elif p == "/close_tab":
                    idx_raw = body.get("index")
                    def _ct():
                        i = int(idx_raw) if idx_raw is not None else notebook.get_current_page()
                        pg = notebook.get_nth_page(i) if 0 <= i < notebook.get_n_pages() else _current_webview()
                        _close_tab_widget(pg)
                        return {"ok": True, "active_tab": notebook.get_current_page(), "tab_count": notebook.get_n_pages()}
                    self._reply(200, _run_on_gtk(_ct))
                elif p == "/click":
                    sel = json.dumps(str(body.get("selector") or ""))
                    txt = json.dumps(str(body.get("text") or body.get("description") or "").lower())
                    px = body.get("x")
                    py = body.get("y")
                    if px is not None and py is not None:
                        js = f"const el = document.elementFromPoint({int(px)}, {int(py)}); if(!el) return {{ok:false,error:'nothing at point'}}; el.click(); return {{ok:true, clicked:(el.innerText||el.tagName||'element').slice(0,60)}};"
                    else:
                        js = f"""
                        const sel = {sel}; const needle = {txt};
                        let el = sel ? document.querySelector(sel) : null;
                        if (!el && needle) {{
                          const groups = ['button,a,input[type=submit],input[type=button],[role=button]', 'label,span,div'];
                          for (const grp of groups) {{
                            const cands = Array.from(document.querySelectorAll(grp));
                            let best = null; let bestLen = 1e9;
                            for (const c of cands) {{
                              const r = c.getBoundingClientRect();
                              if (r.width < 2 || r.height < 2) continue;
                              const label = ((c.innerText || c.value || c.getAttribute('aria-label') || c.placeholder || '') + '').trim().toLowerCase();
                              if (label.includes(needle) && label.length < bestLen) {{
                                best = c; bestLen = label.length;
                              }}
                            }}
                            if (best) {{ el = best; break; }}
                          }}
                        }}
                        if (!el) return {{ok:false, error:'Element not found in Mini Browser'}};
                        el.scrollIntoView({{block:'center'}});
                        el.click();
                        return {{ok:true, clicked:(el.innerText||el.value||el.tagName||'element').slice(0,60), url:location.href}};
                        """
                    self._reply(200, _eval_js_json(js))
                elif p == "/type":
                    sel = json.dumps(str(body.get("selector") or ""))
                    desc = json.dumps(str(body.get("description") or "").lower())
                    val = json.dumps(str(body.get("text") or ""))
                    clr = "true" if body.get("clear_first", True) else "false"
                    js = f"""
                    const sel = {sel}; const desc = {desc}; const val = {val}; const clr = {clr};
                    let el = sel ? document.querySelector(sel) : null;
                    if (!el && desc) {{
                      const cands = document.querySelectorAll('input,textarea,[contenteditable=true]');
                      for (const c of cands) {{
                        const label = ((c.placeholder || c.getAttribute('aria-label') || c.name || c.id || '') + '').toLowerCase();
                        if (label.includes(desc)) {{ el = c; break; }}
                      }}
                    }}
                    if (!el) el = document.activeElement && ['INPUT','TEXTAREA'].includes(document.activeElement.tagName) ? document.activeElement : document.querySelector('input:not([type=hidden]),textarea');
                    if (!el) return {{ok:false, error:'No editable field found in Mini Browser'}};
                    el.focus();
                    const nextVal = (clr ? '' : (el.value || '')) + val;
                    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value')?.set;
                    if (setter) setter.call(el, nextVal); else el.value = nextVal;
                    el.dispatchEvent(new Event('input', {{bubbles:true}}));
                    el.dispatchEvent(new Event('change', {{bubbles:true}}));
                    return {{ok:true, typed: val.slice(0, 50)}};
                    """
                    self._reply(200, _eval_js_json(js))
                elif p == "/scroll":
                    direction = str(body.get("direction") or "down").lower()
                    amt = int(body.get("amount") or 500)
                    dy = -abs(amt) if direction == "up" else (abs(amt) if direction == "down" else 0)
                    dx = -abs(amt) if direction == "left" else (abs(amt) if direction == "right" else 0)
                    self._reply(200, _eval_js_json(f"window.scrollBy({dx}, {dy}); return {{ok:true, y:window.scrollY}};"))
                elif p == "/press":
                    key = str(body.get("key") or "Enter")
                    kjson = json.dumps(key)
                    js = f"""
                    const k = {kjson};
                    const el = document.activeElement || document.body;
                    el.dispatchEvent(new KeyboardEvent('keydown', {{key: k, bubbles: true}}));
                    el.dispatchEvent(new KeyboardEvent('keypress', {{key: k, bubbles: true}}));
                    el.dispatchEvent(new KeyboardEvent('keyup', {{key: k, bubbles: true}}));
                    if (k === 'Enter' && el && el.form && typeof el.form.submit === 'function') {{
                      if (typeof el.form.requestSubmit === 'function') el.form.requestSubmit();
                      else el.form.submit();
                    }}
                    return {{ok:true, key: k}};
                    """
                    self._reply(200, _eval_js_json(js))
                elif p == "/back":
                    _run_on_gtk(lambda: (_current_webview().go_back(), True)[1])
                    self._reply(200, {"ok": True})
                elif p == "/forward":
                    _run_on_gtk(lambda: (_current_webview().go_forward(), True)[1])
                    self._reply(200, {"ok": True})
                elif p == "/reload":
                    _run_on_gtk(lambda: (_current_webview().reload(), True)[1])
                    self._reply(200, {"ok": True})
                elif p == "/clear_cache":
                    _run_on_gtk(lambda: (_clear_ram_cache(), True)[1])
                    self._reply(200, {"ok": True, "cleared": True})
                elif p == "/close":
                    self._reply(200, {"ok": True})
                    GLib.idle_add(win.close)
                else:
                    self._reply(404, {"ok": False, "error": "Unknown POST path"})
            except Exception as exc:
                self._reply(500, {"ok": False, "error": str(exc)})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CtlHandler)
    srv.daemon_threads = True
    ctl_port = srv.server_address[1]
    _DEFAULT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_ctl = _CTL_FILE.with_name(f"{_CTL_FILE.name}.{os.getpid()}.tmp")
    tmp_ctl.write_text(json.dumps({"port": ctl_port, "pid": os.getpid(), "url": url}), encoding="utf-8")
    os.replace(tmp_ctl, _CTL_FILE)
    try:
        os.chmod(_CTL_FILE, 0o600)
    except OSError:
        pass
    threading.Thread(target=srv.serve_forever, daemon=True, name="mini-browser-ctl").start()

    try:
        _add_tab(url, switch_to=True)
        win.show_all()
        Gtk.main()
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            _CTL_FILE.unlink(missing_ok=True)
        except Exception:
            pass
    return 0


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="JARVIS WebKit2 Mini Browser")
    ap.add_argument("--url", default="https://www.google.com")
    ap.add_argument("--profile", default="default")
    ap.add_argument("--title", default="JARVIS Mini Browser")
    ap.add_argument("--oauth-out", default="")
    ap.add_argument("--capture-oauth", action="store_true")
    args = ap.parse_args()
    return _run_gtk_window(args.url, args.profile, args.title, args.oauth_out, args.capture_oauth)


if __name__ == "__main__":
    raise SystemExit(main())
