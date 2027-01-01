#!/usr/bin/env python3
#
# SPDX-License-Identifier: BSD-2-Clause
"""Empirical A/B/C fingerprint-resistance comparison for Ladybird builds (stdlib only).

Launches a stock (unpatched) Ladybird binary and a patched one headlessly with isolated
``--profile-path`` / HOME / XDG directories under /tmp/opencode/fp-compare, reads fingerprint
observables through the DevTools console (reusing the harness helpers from
Tests/LibWebView/test-anti-fingerprinting-behaviours.py) and a local HTTP server, prints a
markdown comparison table, identity hashes, and PASS/FAIL checks.

Default binary discovery:
  --patched  $LADYBIRD_PATCHED, else ./dist/ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage,
             else ./ladybird/Build/release/bin/ladybird, else ``ladybird`` on PATH
  --stock    $LADYBIRD_STOCK, else ~/.local/bin/ladybird
  --harness  ./ladybird/Tests/LibWebView/test-anti-fingerprinting-behaviours.py

    python3 compare-fingerprints.py
    python3 compare-fingerprints.py --patched /path/to/ladybird --stock /path/to/stock-ladybird
    python3 compare-fingerprints.py --patched dist/ladybird-....AppImage --stock ~/bin/ladybird

Safety: never touches ~/.config/Ladybird or the official binary; every launch runs with
HOME/XDG_* inside /tmp/opencode/fp-compare/home and a fresh --profile-path.
"""

import argparse
import hashlib
import http.server
import json
import os
import runpy
import shutil
import subprocess
import sys
import threading
import time

from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_HARNESS = ROOT / "ladybird" / "Tests" / "LibWebView" / "test-anti-fingerprinting-behaviours.py"


def resolve_patched_default():
    """Locate the patched build: $LADYBIRD_PATCHED, else AppImage, else build tree, else PATH."""
    env = os.environ.get("LADYBIRD_PATCHED")
    if env:
        return Path(env).expanduser()
    for candidate in (
        ROOT / "dist" / "ladybird-2026.52.1-fp-patch-Linux-x86_64.AppImage",
        ROOT / "ladybird" / "Build" / "release" / "bin" / "ladybird",
    ):
        if candidate.exists():
            return candidate
    found = shutil.which("ladybird")
    return Path(found) if found else Path("ladybird")


def resolve_stock_default():
    """Locate the stock build: $LADYBIRD_STOCK, else ~/.local/bin/ladybird, else None.

    Deliberately does not fall back to ``ladybird`` on PATH: that could be the patched build
    itself, which would silently compare a binary against itself.
    """
    env = os.environ.get("LADYBIRD_STOCK")
    if env:
        return Path(env).expanduser()
    candidate = Path.home() / ".local" / "bin" / "ladybird"
    if candidate.exists():
        return candidate
    return None


DEFAULT_STOCK = resolve_stock_default()
DEFAULT_PATCHED = resolve_patched_default()

SCRATCH = Path("/tmp/opencode/fp-compare")
ISOLATED_HOME = SCRATCH / "home"
REAL_SETTINGS = Path.home() / ".config" / "Ladybird" / "Profiles" / "default" / "Settings.json"

PAGE_PATH = "/page"
PAGE_TITLE = "/page"
READY_TIMEOUT_SECONDS = 25
EVALUATION_TIMEOUT_SECONDS = 20

RUNS = [
    {
        "label": "A",
        "name": "A stock default",
        "binary": "stock",
        "settings": {},
        "extra_args": (),
    },
    {
        "label": "B1",
        "name": "B1 patched Tier A OFF",
        "binary": "patched",
        "settings": {"antiFingerprinting": False},
        "extra_args": (),
    },
    {
        "label": "B2",
        "name": "B2 patched Tier A OFF + Firefox preset + fr-FR languages",
        "binary": "patched",
        "settings": {"antiFingerprinting": False, "languages": ["fr-FR", "fr"]},
        "extra_args": ("--user-agent-preset=Firefox Linux Desktop",),
    },
    {
        "label": "C1",
        "name": "C1 patched Tier A ON clean",
        "binary": "patched",
        "settings": {"antiFingerprinting": True},
        "extra_args": (),
    },
    {
        "label": "C2",
        "name": "C2 patched Tier A ON + conflicting preset/languages/timezone",
        "binary": "patched",
        "settings": {"antiFingerprinting": True, "languages": ["fr-FR", "fr"]},
        "extra_args": (
            "--user-agent-preset=Firefox Linux Desktop",
            "--default-time-zone=America/New_York",
        ),
    },
]

MINI_SNAPSHOT_JS = r"""
function miniSnapshot() {
    var tz = null;
    try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) { tz = 'ERROR:' + e; }
    return {
        userAgent: navigator.userAgent,
        platform: navigator.platform,
        hardwareConcurrency: navigator.hardwareConcurrency,
        language: navigator.language,
        languages: Array.from(navigator.languages),
        timeZone: tz,
        tzOffsets: [new Date(2026, 0, 15).getTimezoneOffset(), new Date(2026, 6, 15).getTimezoneOffset()],
    };
}
"""

WORKER_JS = MINI_SNAPSHOT_JS + "\npostMessage(miniSnapshot());\n"

CHILD_HTML = (
    "<!doctype html><title>/child</title><script>"
    + MINI_SNAPSHOT_JS
    + "\nparent.postMessage({source: 'iframe', data: miniSnapshot()}, '*');\n"
    + "</script>"
)

PAGE_HTML = """<!doctype html>
<title>/page</title>
<body>
<script>
window.__hdr = null;
window.__iframe = null;
window.__worker = null;
fetch('/hdr').then(function (r) { return r.text(); }).then(function (t) { window.__hdr = t; })
    .catch(function (e) { window.__hdr = 'ERROR: ' + e; });
window.addEventListener('message', function (e) {
    var d = e.data;
    if (!d || typeof d !== 'object') return;
    if (d.source === 'iframe') window.__iframe = d.data;
    if (d.source === 'worker') window.__worker = d.data;
});
var frame = document.createElement('iframe');
frame.src = '/child';
document.body.appendChild(frame);
var worker = new Worker('/worker.js');
worker.onmessage = function (e) { window.__worker = e.data; };
</script>
</body>
"""

PROBE_JS = r"""JSON.stringify((function () {
    var out = {};
    var safe = function (name, fn) {
        try { out[name] = fn(); } catch (e) { out[name] = 'ERROR:' + e; }
    };
    safe('userAgent', function () { return navigator.userAgent; });
    safe('platform', function () { return navigator.platform; });
    safe('vendor', function () { return navigator.vendor; });
    safe('appVersion', function () { return navigator.appVersion; });
    safe('hardwareConcurrency', function () { return navigator.hardwareConcurrency; });
    safe('deviceMemory', function () {
        return typeof navigator.deviceMemory === 'undefined' ? null : navigator.deviceMemory;
    });
    safe('language', function () { return navigator.language; });
    safe('languages', function () { return Array.from(navigator.languages); });
    safe('timeZone', function () { return Intl.DateTimeFormat().resolvedOptions().timeZone; });
    safe('tzOffsets', function () {
        return [new Date(2026, 0, 15).getTimezoneOffset(), new Date(2026, 6, 15).getTimezoneOffset()];
    });
    safe('screen', function () {
        return {
            width: screen.width,
            height: screen.height,
            availWidth: screen.availWidth,
            availHeight: screen.availHeight,
            availLeft: screen.availLeft,
            availTop: screen.availTop,
            colorDepth: screen.colorDepth,
        };
    });
    safe('innerWidth', function () { return innerWidth; });
    safe('innerHeight', function () { return innerHeight; });
    safe('devicePixelRatio', function () { return devicePixelRatio; });
    safe('hdr', function () { return window.__hdr; });
    safe('iframe', function () { return window.__iframe === undefined ? null : window.__iframe; });
    safe('worker', function () { return window.__worker === undefined ? null : window.__worker; });

    var webgl = { available: false };
    (function () {
        var canvas;
        try { canvas = document.createElement('canvas'); } catch (e) { webgl.error = String(e); return; }
        var gl = null;
        try { gl = canvas.getContext('webgl'); } catch (e) { webgl.error = 'getContext: ' + e; }
        webgl.available = !!gl;
        if (!gl) return;
        var nameError = function (code) {
            if (code === 0) return 'NO_ERROR';
            if (code === 0x0500) return 'INVALID_ENUM';
            return 'GL_ERROR_' + code;
        };
        var probeRaw = function (pname) {
            var value = gl.getParameter(pname);
            var error = gl.getError();
            return {
                value: value === undefined ? '__undefined__' : value,
                error: nameError(error),
            };
        };
        try {
            var ext = gl.getExtension('WEBGL_debug_renderer_info');
            webgl.debugExtAvailable = !!ext;
            webgl.extensionStrictlyNull = ext === null;
            var supported = null;
            try { supported = gl.getSupportedExtensions(); } catch (e) { supported = null; }
            webgl.supportedExtensionsIncludeDebug = supported === null ? null : supported.includes('WEBGL_debug_renderer_info');
            webgl.extensionQueryError = nameError(gl.getError());
            webgl.maskedVendor = gl.getParameter(gl.VENDOR);
            webgl.maskedRenderer = gl.getParameter(gl.RENDERER);
            webgl.version = gl.getParameter(gl.VERSION);
            webgl.maxTextureSize = gl.getParameter(gl.MAX_TEXTURE_SIZE);
            webgl.unmaskedVendor = null;
            webgl.unmaskedRenderer = null;
            if (ext) {
                webgl.unmaskedVendor = gl.getParameter(ext.UNMASKED_VENDOR_WEBGL);
                webgl.unmaskedRenderer = gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
            }
            webgl.raw9245 = probeRaw(0x9245);
            webgl.raw9246 = probeRaw(0x9246);
        } catch (e) {
            webgl.probeError = String(e);
        }
    })();
    out.webgl = webgl;

    var canvas2d = {};
    (function () {
        try {
            var canvas = document.createElement('canvas');
            canvas.width = 220;
            canvas.height = 60;
            var ctx = canvas.getContext('2d');
            ctx.fillStyle = '#f60';
            ctx.fillRect(0, 0, 220, 60);
            ctx.fillStyle = '#069';
            ctx.font = '16px sans-serif';
            ctx.fillText('fingerprint \u2603', 4, 24);
            ctx.strokeStyle = 'rgba(0, 0, 255, 0.5)';
            ctx.beginPath();
            ctx.arc(180, 30, 18, 0, Math.PI * 2);
            ctx.stroke();
            var url = canvas.toDataURL();
            var hash = 0x811c9dc5;
            for (var i = 0; i < url.length; i++) {
                hash ^= url.charCodeAt(i);
                hash = Math.imul(hash, 0x01000193) >>> 0;
            }
            canvas2d = {
                dataUrlLength: url.length,
                fnv1a: hash.toString(16),
                prefix: url.slice(0, 48),
            };
        } catch (e) {
            canvas2d = { error: String(e) };
        }
    })();
    out.canvas2d = canvas2d;
    return out;
})())"""

READY_JS = r"""JSON.stringify({
    hdr: window.__hdr !== null && window.__hdr !== undefined,
    iframe: window.__iframe !== null && window.__iframe !== undefined,
    worker: window.__worker !== null && window.__worker !== undefined
})"""


class FixtureHandler(http.server.BaseHTTPRequestHandler):
    def _respond(self, content_type, body):
        payload = body.encode() if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        server = self.server
        if self.path == "/favicon.ico":
            self.send_error(404)
            return
        with server.lock:
            server.records.append(
                {
                    "path": self.path,
                    "user-agent": self.headers.get("User-Agent"),
                    "accept-language": self.headers.get("Accept-Language"),
                    "host": self.headers.get("Host"),
                }
            )
        if self.path == PAGE_PATH:
            return self._respond("text/html; charset=utf-8", PAGE_HTML)
        if self.path == "/child":
            return self._respond("text/html; charset=utf-8", CHILD_HTML)
        if self.path == "/worker.js":
            return self._respond("application/javascript", WORKER_JS)
        if self.path == "/hdr":
            return self._respond("text/plain", "ok")
        self.send_error(404)

    def log_message(self, format, *args):
        pass


class FixtureServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # Avoid the reverse DNS lookup HTTPServer does in server_bind.
        super(http.server.ThreadingHTTPServer, self).server_bind()
        host, self.server_port = self.server_address[:2]
        self.server_name = str(host)


def start_server():
    server = FixtureServer(("127.0.0.1", 0), FixtureHandler)
    server.records = []
    server.lock = threading.Lock()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def load_harness(path):
    # Resolve to an absolute path so the harness (and any relative lookups it does) works no
    # matter which directory compare-fingerprints.py is invoked from.
    harness = Path(path).expanduser().resolve()
    if not harness.is_file():
        raise SystemExit(f"harness not found: {harness}")
    helpers = runpy.run_path(str(harness))
    for name in ("DevToolsClient", "wait_for_page", "LineCapture", "terminate"):
        if name not in helpers:
            raise SystemExit(f"harness {harness} is missing helper {name!r}")
    return helpers


def isolated_env():
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(ISOLATED_HOME),
        "XDG_CONFIG_HOME": str(ISOLATED_HOME / "config"),
        "XDG_DATA_HOME": str(ISOLATED_HOME / "data"),
        "XDG_CACHE_HOME": str(ISOLATED_HOME / "cache"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "LADYBIRD_ISOLATED_HOME": str(ISOLATED_HOME),
    }


def prepare_profile(label, settings):
    base = SCRATCH / "runs" / f"{label}-{os.getpid()}"
    if base.exists():
        shutil.rmtree(base)
    profile = base / "profile"
    (profile / "config").mkdir(parents=True)
    (profile / "config" / "Settings.json").write_text(json.dumps(settings))
    return base, profile


def launch_browser(helpers, binary, profile, url, extra_args, env):
    command = [
        str(binary),
        "--headless=manual",
        f"--profile-path={profile}",
        "--devtools=0",
        *extra_args,
        url,
    ]
    process = subprocess.Popen(
        command, stderr=subprocess.PIPE, bufsize=0, start_new_session=True, env=env
    )
    output = helpers["LineCapture"](process.stderr)
    client = None
    try:
        port_text = output.wait_for_line("DevTools server listening on port ", process)
        client = helpers["DevToolsClient"](int(port_text))
        client.socket.settimeout(EVALUATION_TIMEOUT_SECONDS)
        helpers["wait_for_page"](client, url, PAGE_TITLE)
        client.watch_frame_targets()
    except BaseException:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        helpers["terminate"](process)
        try:
            process.stderr.close()
        except OSError:
            pass
        raise
    return process, client, output


def close_browser(helpers, process, client):
    try:
        if client is not None:
            client.close()
    finally:
        helpers["terminate"](process)
        try:
            process.stderr.close()
        except OSError:
            pass


def evaluate_json(client, script):
    result = client.evaluate(script)
    if isinstance(result, str):
        return json.loads(result)
    return result


def wait_ready(client, timeout=READY_TIMEOUT_SECONDS):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            state = evaluate_json(client, READY_JS)
            last = state
            if state.get("hdr") and state.get("iframe") and state.get("worker"):
                return True, state
        except Exception as error:  # target switch mid-load, etc.
            last = repr(error)
        time.sleep(0.1)
    return False, last


def collect_run(helpers, label, binary, settings, extra_args, server, env):
    base, profile = prepare_profile(label, settings)
    process = client = None
    try:
        url = f"http://127.0.0.1:{server.server_port}{PAGE_PATH}"
        process, client, _ = launch_browser(helpers, binary, profile, url, extra_args, env)
        ready, ready_state = wait_ready(client)
        probe = evaluate_json(client, PROBE_JS)
        with server.lock:
            records = list(server.records)
    finally:
        if process is not None:
            close_browser(helpers, process, client)
        shutil.rmtree(base, ignore_errors=True)

    hdr_record = next((r for r in reversed(records) if r["path"] == "/hdr"), None)
    nav_record = next((r for r in records if r["path"] == PAGE_PATH), None)
    worker_record = next((r for r in records if r["path"] == "/worker.js"), None)
    child_record = next((r for r in records if r["path"] == "/child"), None)
    return {
        "label": label,
        "ready": ready,
        "ready_state": ready_state,
        "navigator": probe,
        "hdr": {
            "userAgent": hdr_record["user-agent"] if hdr_record else None,
            "acceptLanguage": hdr_record["accept-language"] if hdr_record else None,
        },
        "nav_headers": {
            "userAgent": nav_record["user-agent"] if nav_record else None,
            "acceptLanguage": nav_record["accept-language"] if nav_record else None,
        },
        "worker_headers": {
            "userAgent": worker_record["user-agent"] if worker_record else None,
            "acceptLanguage": worker_record["accept-language"] if worker_record else None,
        },
        "child_headers": {
            "userAgent": child_record["user-agent"] if child_record else None,
            "acceptLanguage": child_record["accept-language"] if child_record else None,
        },
        "records": records,
    }


def identity_bundle(rec):
    nav = rec["navigator"]
    webgl = nav["webgl"]
    screen = nav["screen"]
    return {
        "userAgent": nav["userAgent"],
        "platform": nav["platform"],
        "hardwareConcurrency": nav["hardwareConcurrency"],
        "language": nav["language"],
        "languages": nav["languages"],
        "timeZone": nav["timeZone"],
        "tzOffsets": nav["tzOffsets"],
        "screen": [
            screen["width"],
            screen["height"],
            screen["availWidth"],
            screen["availHeight"],
        ],
        "httpUserAgent": rec["hdr"]["userAgent"],
        "acceptLanguage": rec["hdr"]["acceptLanguage"],
        "webglRenderer": webgl.get("maskedRenderer"),
        "webglVendor": webgl.get("maskedVendor"),
        "unmaskedVendorOrNull": webgl.get("unmaskedVendor"),
        "unmaskedRendererOrNull": webgl.get("unmaskedRenderer"),
    }


def tier_a_bundle(rec):
    bundle = identity_bundle(rec)
    bundle.pop("unmaskedVendorOrNull")
    bundle.pop("unmaskedRendererOrNull")
    return bundle


def full_bundle(rec):
    bundle = identity_bundle(rec)
    nav = rec["navigator"]
    webgl = nav["webgl"]
    screen = nav["screen"]
    bundle.update(
        {
            "deviceMemory": nav["deviceMemory"],
            "vendor": nav["vendor"],
            "appVersion": nav["appVersion"],
            "screenColorDepth": screen["colorDepth"],
            "availLeft": screen["availLeft"],
            "availTop": screen["availTop"],
            "innerWidth": nav["innerWidth"],
            "innerHeight": nav["innerHeight"],
            "devicePixelRatio": nav["devicePixelRatio"],
            "webglAvailable": webgl.get("available"),
            "debugExtAvailable": webgl.get("debugExtAvailable"),
            "supportedExtensionsIncludeDebug": webgl.get("supportedExtensionsIncludeDebug"),
            "extensionQueryError": webgl.get("extensionQueryError"),
            "webglVersion": webgl.get("version"),
            "maxTextureSize": webgl.get("maxTextureSize"),
            "raw9245": webgl.get("raw9245"),
            "raw9246": webgl.get("raw9246"),
        }
    )
    return bundle


def sha256_json(obj):
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def diff_bundles(left, right):
    keys = sorted(set(left) | set(right))
    return [
        (key, left.get(key, "<missing>"), right.get(key, "<missing>"))
        for key in keys
        if left.get(key) != right.get(key)
    ]


def cell(value, limit=44):
    if value is None:
        return "`null`"
    if isinstance(value, bool):
        return "`true`" if value else "`false`"
    if isinstance(value, (list, tuple)):
        text = "[" + ", ".join(str(item) for item in value) + "]"
    elif isinstance(value, dict):
        text = json.dumps(value)
    else:
        text = str(value)
    text = text.replace("|", "\\|").replace("\n", " ")
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return "`" + text + "`"


def mini_summary(mini):
    if not isinstance(mini, dict):
        return None
    return (
        f"ua={mini.get('userAgent', '')[:34]!r} platform={mini.get('platform')!r} "
        f"lang={mini.get('language')!r} languages={mini.get('languages')} "
        f"tz={mini.get('timeZone')!r} offsets={mini.get('tzOffsets')} "
        f"hc={mini.get('hardwareConcurrency')}"
    )


def print_table(results):
    labels = [r["label"] for r in results]

    def webgl_of(r):
        return r["navigator"]["webgl"]

    def raw_of(r, key):
        raw = webgl_of(r).get(key)
        if not isinstance(raw, dict):
            return raw
        return f"{raw.get('value')!r} / {raw.get('error')}"

    rows = [
        ("navigator.userAgent", lambda r: r["navigator"]["userAgent"], 44),
        ("navigator.platform", lambda r: r["navigator"]["platform"], 30),
        ("navigator.vendor", lambda r: r["navigator"]["vendor"], 30),
        ("navigator.appVersion", lambda r: r["navigator"]["appVersion"], 30),
        ("navigator.hardwareConcurrency", lambda r: r["navigator"]["hardwareConcurrency"], 30),
        ("navigator.deviceMemory", lambda r: r["navigator"]["deviceMemory"], 30),
        ("navigator.language", lambda r: r["navigator"]["language"], 30),
        ("navigator.languages", lambda r: r["navigator"]["languages"], 40),
        ("Intl timeZone", lambda r: r["navigator"]["timeZone"], 30),
        ("tzOffsets [Jan, Jul]", lambda r: r["navigator"]["tzOffsets"], 30),
        ("screen w x h", lambda r: f"{r['navigator']['screen']['width']} x {r['navigator']['screen']['height']}", 30),
        (
            "screen avail w x h",
            lambda r: f"{r['navigator']['screen']['availWidth']} x {r['navigator']['screen']['availHeight']}",
            30,
        ),
        ("screen.availLeft/availTop", lambda r: [r["navigator"]["screen"]["availLeft"], r["navigator"]["screen"]["availTop"]], 30),
        ("screen.colorDepth", lambda r: r["navigator"]["screen"]["colorDepth"], 30),
        ("innerWidth x innerHeight", lambda r: f"{r['navigator']['innerWidth']} x {r['navigator']['innerHeight']}", 30),
        ("devicePixelRatio", lambda r: r["navigator"]["devicePixelRatio"], 30),
        ("HTTP User-Agent (/hdr fetch)", lambda r: r["hdr"]["userAgent"], 44),
        ("HTTP Accept-Language (/hdr fetch)", lambda r: r["hdr"]["acceptLanguage"], 36),
        ("HTTP UA on page navigation", lambda r: r["nav_headers"]["userAgent"], 44),
        ("WEBGL getExtension(debug_renderer_info) non-null", lambda r: webgl_of(r).get("debugExtAvailable"), 30),
        ("WEBGL getSupportedExtensions includes debug", lambda r: webgl_of(r).get("supportedExtensionsIncludeDebug"), 30),
        ("WEBGL getExtension query leaves error", lambda r: webgl_of(r).get("extensionQueryError"), 30),
        ("WEBGL VENDOR (masked)", lambda r: webgl_of(r).get("maskedVendor"), 34),
        ("WEBGL RENDERER (masked)", lambda r: webgl_of(r).get("maskedRenderer"), 34),
        ("WEBGL UNMASKED_VENDOR_WEBGL (via ext)", lambda r: webgl_of(r).get("unmaskedVendor"), 44),
        ("WEBGL UNMASKED_RENDERER_WEBGL (via ext)", lambda r: webgl_of(r).get("unmaskedRenderer"), 44),
        ("WEBGL raw getParameter(0x9245)", lambda r: raw_of(r, "raw9245"), 44),
        ("WEBGL raw getParameter(0x9246)", lambda r: raw_of(r, "raw9246"), 44),
        ("WEBGL VERSION", lambda r: webgl_of(r).get("version"), 44),
        ("WEBGL MAX_TEXTURE_SIZE", lambda r: webgl_of(r).get("maxTextureSize"), 30),
        ("Canvas 2D toDataURL FNV-1a / length", lambda r: f"{r['navigator']['canvas2d'].get('fnv1a')} / {r['navigator']['canvas2d'].get('dataUrlLength')}", 34),
        ("iframe mini (ua/platform/lang/tz/off/hc)", lambda r: mini_summary(r["navigator"].get("iframe")), 60),
        ("worker mini (ua/platform/lang/tz/off/hc)", lambda r: mini_summary(r["navigator"].get("worker")), 60),
    ]

    print("## Measured values\n")
    print("| Field | " + " | ".join(labels) + " |")
    print("| --- | " + " | ".join("---" for _ in labels) + " |")
    for title, getter, limit in rows:
        cells = []
        for result in results:
            try:
                value = getter(result)
            except Exception as error:
                value = f"ERROR:{error}"
            cells.append(cell(value, limit))
        print(f"| {title} | " + " | ".join(cells) + " |")
    print()

    print("## Full verbatim strings\n")
    print("### navigator.userAgent / HTTP User-Agent per run\n")
    print("```text")
    for result in results:
        nav = result["navigator"]
        print(f"{result['label']:>2} navigator.userAgent : {nav['userAgent']}")
        print(f"{result['label']:>2} HTTP /hdr UA         : {result['hdr']['userAgent']}")
        print(f"{result['label']:>2} HTTP nav UA          : {result['nav_headers']['userAgent']}")
    print("```\n")

    print("### WebGL GPU strings (verbatim)\n")
    print("```text")
    for result in results:
        webgl = result["navigator"]["webgl"]
        print(f"{result['label']:>2} debugExt={webgl.get('debugExtAvailable')} supportedHasDebug={webgl.get('supportedExtensionsIncludeDebug')}")
        print(f"{result['label']:>2} VENDOR={webgl.get('maskedVendor')!r} RENDERER={webgl.get('maskedRenderer')!r} VERSION={webgl.get('version')!r} MAX_TEXTURE_SIZE={webgl.get('maxTextureSize')}")
        print(f"{result['label']:>2} UNMASKED_VENDOR_WEBGL={webgl.get('unmaskedVendor')!r} UNMASKED_RENDERER_WEBGL={webgl.get('unmaskedRenderer')!r}")
        print(f"{result['label']:>2} raw 0x9245={webgl.get('raw9245')} raw 0x9246={webgl.get('raw9246')}")
    print("```\n")

    print("### iframe / worker coherence summaries\n")
    print("```text")
    for result in results:
        nav = result["navigator"]
        print(f"{result['label']:>2} iframe: {mini_summary(nav.get('iframe'))}")
        print(f"{result['label']:>2} worker: {mini_summary(nav.get('worker'))}")
        print(f"{result['label']:>2} worker.js HTTP UA={result['worker_headers']['userAgent']!r} Accept-Language={result['worker_headers']['acceptLanguage']!r}")
        print(f"{result['label']:>2} child HTTP UA={result['child_headers']['userAgent']!r} Accept-Language={result['child_headers']['acceptLanguage']!r}")
        print(f"{result['label']:>2} canvas2d={nav['canvas2d']}")
    print("```\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--stock",
        type=Path,
        default=DEFAULT_STOCK,
        help="stock (unpatched) Ladybird binary [$LADYBIRD_STOCK; default: ~/.local/bin/ladybird]",
    )
    parser.add_argument(
        "--patched",
        type=Path,
        default=DEFAULT_PATCHED,
        help="patched Ladybird binary [$LADYBIRD_PATCHED; default: dist/*.AppImage, else ./ladybird/Build/release/bin/ladybird, else ladybird on PATH]",
    )
    parser.add_argument(
        "--harness",
        type=Path,
        default=DEFAULT_HARNESS,
        help="test-anti-fingerprinting-behaviours.py from a Ladybird source checkout (default: ./ladybird/Tests/LibWebView/...)",
    )
    parser.add_argument("--skip-hygiene", action="store_true", help="do not assert real-profile/process hygiene")
    args = parser.parse_args()

    if args.stock is None:
        raise SystemExit(
            "stock Ladybird binary not found (default probe: ~/.local/bin/ladybird).\n"
            "Pass --stock /path/to/stock-ladybird or set LADYBIRD_STOCK to the unpatched build you want to compare against."
        )

    binaries = {}
    for key, path in (("stock", args.stock), ("patched", args.patched)):
        path = Path(path).expanduser()
        if not path.exists():
            on_path = shutil.which(str(path))
            if on_path is None:
                raise SystemExit(
                    f"{key} binary not found: {path}\n"
                    f"Pass --{key} /path/to/binary or set LADYBIRD_{key.upper()}."
                )
            path = Path(on_path)
        binaries[key] = path
    args.stock = binaries["stock"]
    args.patched = binaries["patched"]

    if not args.harness.exists():
        raise SystemExit(
            f"harness not found: {args.harness}\n"
            "The comparison reuses the DevTools helpers from a Ladybird source checkout. Clone Ladybird into\n"
            f"{ROOT / 'ladybird'} (or pass --harness /path/to/test-anti-fingerprinting-behaviours.py)."
        )

    started = time.monotonic()

    stock_before = {
        "link": os.path.islink(args.stock),
        "resolved": os.path.realpath(args.stock),
        "size": os.path.getsize(os.path.realpath(args.stock)),
        "mtime_ns": os.stat(os.path.realpath(args.stock)).st_mtime_ns,
    }
    patched_before = {
        "size": args.patched.stat().st_size,
        "mtime_ns": args.patched.stat().st_mtime_ns,
    }
    try:
        real_settings_before = REAL_SETTINGS.stat().st_mtime_ns if REAL_SETTINGS.exists() else None
    except OSError:
        real_settings_before = None

    ISOLATED_HOME.mkdir(parents=True, exist_ok=True)
    for sub in ("config", "data", "cache"):
        (ISOLATED_HOME / sub).mkdir(parents=True, exist_ok=True)

    helpers = load_harness(args.harness)
    server = start_server()
    env = isolated_env()
    results = []
    try:
        for spec in RUNS:
            label = spec["label"]
            print(f"[run] {spec['name']} ({binaries[spec['binary']]})", file=sys.stderr)
            server.records.clear()
            result = collect_run(
                helpers,
                label,
                binaries[spec["binary"]],
                spec["settings"],
                spec["extra_args"],
                server,
                env,
            )
            results.append(result)
            print(
                f"[run] {label} done in {time.monotonic() - started:.1f}s (ready={result['ready']})",
                file=sys.stderr,
            )
    finally:
        server.shutdown()
        server.server_close()

    by_label = {result["label"]: result for result in results}

    identity_bundles = {label: identity_bundle(rec) for label, rec in by_label.items()}
    tier_a_bundles = {label: tier_a_bundle(rec) for label, rec in by_label.items()}
    full_bundles = {label: full_bundle(rec) for label, rec in by_label.items()}

    identity_hashes = {label: sha256_json(bundle) for label, bundle in identity_bundles.items()}
    tier_a_hashes = {label: sha256_json(bundle) for label, bundle in tier_a_bundles.items()}
    full_hashes = {label: sha256_json(bundle) for label, bundle in full_bundles.items()}

    print("=" * 100)
    print("Ladybird fingerprint-resistance A/B/C comparison")
    print("=" * 100)
    print(f"stock binary   : {args.stock} -> {stock_before['resolved']}")
    print(f"patched binary : {args.patched}")
    print()

    print_table(results)

    print("## Identity hashes\n")
    print("| Run | identity_hash (incl. unmasked GPU fields) | tier_a_controlled_hash | full_bundle_hash |")
    print("| --- | --- | --- | --- |")
    for label in [spec["label"] for spec in RUNS]:
        print(
            f"| {label} | `{identity_hashes[label][:16]}` | `{tier_a_hashes[label][:16]}` | `{full_hashes[label][:16]}` |"
        )
    print()
    print("Full hashes:")
    for label in [spec["label"] for spec in RUNS]:
        print(f"  {label:>2} identity={identity_hashes[label]}")
        print(f"  {label:>2} tier_a  ={tier_a_hashes[label]}")
        print(f"  {label:>2} full    ={full_hashes[label]}")
    print()

    checks = []

    def check(name, condition, detail=""):
        checks.append((name, bool(condition), detail))

    # --- Check 1: WebGL debug info + GPU strings + stock Linux UA vs patched hidden ---
    stock_a = by_label["A"]["navigator"]
    stock_webgl = stock_a["webgl"]
    patched_c = [by_label["C1"], by_label["C2"]]

    stock_gpu_exposed = bool(
        stock_webgl.get("debugExtAvailable") or stock_webgl.get("unmaskedRenderer")
    )
    check(
        "1a. Stock A exposes WEBGL_debug_renderer_info or unmasked GPU strings",
        stock_gpu_exposed,
        f"debugExt={stock_webgl.get('debugExtAvailable')} unmaskedRenderer={stock_webgl.get('unmaskedRenderer')!r} unmaskedVendor={stock_webgl.get('unmaskedVendor')!r}",
    )
    check(
        "1b. Stock A leaks real GPU strings via unmasked parameters",
        isinstance(stock_webgl.get("unmaskedRenderer"), str) and len(stock_webgl.get("unmaskedRenderer")) > 0,
        f"unmaskedRenderer={stock_webgl.get('unmaskedRenderer')!r}",
    )
    check(
        "1c. Stock A leaks Linux UA and platform",
        "Linux" in str(stock_a.get("userAgent")) and stock_a.get("platform") == "Linux x86_64",
        f"ua={stock_a.get('userAgent')!r} platform={stock_a.get('platform')!r}",
    )
    for rec in patched_c:
        label = rec["label"]
        webgl = rec["navigator"]["webgl"]
        check(
            f"1d. Patched {label} does NOT expose WEBGL_debug_renderer_info",
            webgl.get("debugExtAvailable") is False
            and webgl.get("extensionStrictlyNull") is True
            and webgl.get("supportedExtensionsIncludeDebug") is False,
            f"debugExt={webgl.get('debugExtAvailable')} strictlyNull={webgl.get('extensionStrictlyNull')} supportedHas={webgl.get('supportedExtensionsIncludeDebug')} queryError={webgl.get('extensionQueryError')}",
        )
        check(
            f"1e. Patched {label} unmasked GPU params are null (INVALID_ENUM)",
            webgl.get("unmaskedVendor") is None
            and webgl.get("unmaskedRenderer") is None
            and isinstance(webgl.get("raw9245"), dict)
            and webgl["raw9245"].get("value") is None
            and isinstance(webgl.get("raw9246"), dict)
            and webgl["raw9246"].get("value") is None,
            f"unmasked=({webgl.get('unmaskedVendor')!r},{webgl.get('unmaskedRenderer')!r}) raw9245={webgl.get('raw9245')} raw9246={webgl.get('raw9246')}",
        )

    # --- Check 2: B1 vs B2 differ (OFF respects configured overrides) ---
    b1_bundle = tier_a_bundles["B1"]
    b2_bundle = tier_a_bundles["B2"]
    b_diff_fields = diff_bundles(b1_bundle, b2_bundle)
    b2_nav = by_label["B2"]["navigator"]
    check(
        "2a. B2 honours Firefox UA preset while OFF",
        str(b2_nav.get("userAgent", "")).startswith("Mozilla/5.0 (X11; Linux x86_64; rv:"),
        f"B2 ua={b2_nav.get('userAgent')!r}",
    )
    check(
        "2b. B2 honours configured fr-FR languages and Accept-Language while OFF",
        b2_nav.get("language") == "fr-FR"
        and b2_nav.get("languages") == ["fr-FR", "fr"]
        and by_label["B2"]["hdr"]["acceptLanguage"] == "fr-FR,fr",
        f"language={b2_nav.get('language')!r} languages={b2_nav.get('languages')!r} acceptLanguage={by_label['B2']['hdr']['acceptLanguage']!r}",
    )
    check(
        "2c. B1 and B2 differ from each other",
        bool(b_diff_fields),
        f"diff fields: {[key for key, _, _ in b_diff_fields]}",
    )

    # --- Check 3: C1 == C2 tier_a controlled bundle; A != C1 and A != C2 ---
    check(
        "3a. C1 and C2 have identical tier_a_controlled_hash",
        tier_a_hashes["C1"] == tier_a_hashes["C2"],
        f"C1={tier_a_hashes['C1']} C2={tier_a_hashes['C2']} diff={diff_bundles(tier_a_bundles['C1'], tier_a_bundles['C2'])}",
    )
    check(
        "3b. C1 and C2 have identical identity_hash (incl. unmasked null status)",
        identity_hashes["C1"] == identity_hashes["C2"],
        f"C1={identity_hashes['C1']} C2={identity_hashes['C2']} diff={diff_bundles(identity_bundles['C1'], identity_bundles['C2'])}",
    )
    c12_full_diff = diff_bundles(full_bundles["C1"], full_bundles["C2"])
    checks.append(
        (
            "3c. C1 and C2 full_bundle_hash (informational, includes layout/dpr/gpu caps)",
            full_hashes["C1"] == full_hashes["C2"],
            f"C1={full_hashes['C1']} C2={full_hashes['C2']} diff={[(k, v1, v2) for k, v1, v2 in c12_full_diff]}",
        )
    )
    check(
        "3d. Stock A differs from C1 on tier_a_controlled_hash",
        tier_a_hashes["A"] != tier_a_hashes["C1"],
        f"A={tier_a_hashes['A']} C1={tier_a_hashes['C1']}",
    )
    check(
        "3e. Stock A differs from C2 on tier_a_controlled_hash",
        tier_a_hashes["A"] != tier_a_hashes["C2"],
        f"A={tier_a_hashes['A']} C2={tier_a_hashes['C2']}",
    )
    check(
        "3f. C1 and C2 report the frozen Tier A identity",
        by_label["C1"]["navigator"]["userAgent"]
        == by_label["C2"]["navigator"]["userAgent"]
        == "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
        and by_label["C1"]["navigator"]["platform"] == "MacIntel"
        and by_label["C1"]["navigator"]["language"] == "en-US"
        and by_label["C1"]["navigator"]["languages"] == ["en-US", "en"]
        and by_label["C1"]["navigator"]["timeZone"] == "UTC"
        and by_label["C1"]["navigator"]["tzOffsets"] == [0, 0]
        and by_label["C1"]["hdr"]["acceptLanguage"] == "en-US,en",
        f"C1 ua={by_label['C1']['navigator']['userAgent']!r} platform={by_label['C1']['navigator']['platform']!r} lang={by_label['C1']['navigator']['language']!r} tz={by_label['C1']['navigator']['timeZone']!r} offsets={by_label['C1']['navigator']['tzOffsets']} acceptLanguage={by_label['C1']['hdr']['acceptLanguage']!r}",
    )

    # --- Check 4: Layout viewport unchanged by Tier A ---
    layout = lambda r: (r["navigator"]["innerWidth"], r["navigator"]["innerHeight"])  # noqa: E731
    check(
        "4a. innerWidth/innerHeight equal between B1 and C1",
        layout(by_label["B1"]) == layout(by_label["C1"]),
        f"B1={layout(by_label['B1'])} C1={layout(by_label['C1'])}",
    )
    check(
        "4b. innerWidth/innerHeight equal between B1 and C2",
        layout(by_label["B1"]) == layout(by_label["C2"]),
        f"B1={layout(by_label['B1'])} C2={layout(by_label['C2'])}",
    )

    # --- Check 5: Canvas 2D (informational, intentionally out of scope) ---
    canvas = lambda r: r["navigator"]["canvas2d"]  # noqa: E731
    canvas_c1_c2 = canvas(by_label["C1"]) == canvas(by_label["C2"])
    canvas_a_c1 = canvas(by_label["A"]) == canvas(by_label["C1"])
    checks.append(
        (
            "5a. Canvas 2D toDataURL equals C1 vs C2 (INFORMATIONAL, out of scope)",
            canvas_c1_c2,
            f"C1={canvas(by_label['C1'])} C2={canvas(by_label['C2'])}",
        )
    )
    checks.append(
        (
            "5b. Canvas 2D toDataURL equals A vs C1 (INFORMATIONAL, out of scope)",
            canvas_a_c1,
            f"A={canvas(by_label['A'])} C1={canvas(by_label['C1'])}",
        )
    )
    checks.append(
        (
            "5c. Canvas 2D toDataURL equals B1 vs C1 (INFORMATIONAL, out of scope)",
            canvas(by_label["B1"]) == canvas(by_label["C1"]),
            f"B1={canvas(by_label['B1'])} C1={canvas(by_label['C1'])}",
        )
    )

    # --- Check 6: iframe and worker coherence in C1 and C2 ---
    for label in ("C1", "C2"):
        nav = by_label[label]["navigator"]
        iframe = nav.get("iframe")
        worker = nav.get("worker")
        for realm, data in (("iframe", iframe), ("worker", worker)):
            if not isinstance(data, dict):
                check(f"6. {label} {realm} snapshot present", False, f"value={data!r} ready_state={by_label[label]['ready_state']}")
                continue
            good = (
                data.get("userAgent") == nav.get("userAgent")
                and data.get("platform") == nav.get("platform")
                and data.get("language") == nav.get("language")
                and data.get("languages") == nav.get("languages")
                and data.get("timeZone") == nav.get("timeZone")
                and data.get("tzOffsets") == nav.get("tzOffsets")
                and data.get("hardwareConcurrency") == nav.get("hardwareConcurrency")
            )
            check(f"6. {label} {realm} coherent with top-level page", good, mini_summary(data) or "")

    print("## Assertions\n")
    all_ok = True
    for name, ok, detail in checks:
        status = "PASS" if ok else "FAIL"
        if not ok and not "INFORMATIONAL" in name:
            all_ok = False
        print(f"- [{status}] {name}" + (f" — {detail}" if detail else ""))
    print()

    if c12_full_diff:
        print("## C1 vs C2 full-bundle diff fields\n")
        for key, v1, v2 in c12_full_diff:
            print(f"- {key}: C1={v1!r} C2={v2!r}")
        print()

    if b_diff_fields:
        print("## B1 vs B2 tier-a bundle diff fields\n")
        for key, v1, v2 in b_diff_fields:
            print(f"- {key}: B1={v1!r} B2={v2!r}")
        print()

    print("## A vs C1 tier-a bundle diff fields\n")
    for key, v1, v2 in diff_bundles(tier_a_bundles["A"], tier_a_bundles["C1"]):
        print(f"- {key}: A={v1!r} C1={v2!r}")
    print()

    # --- Hygiene ---
    hygiene_ok = True
    stock_after = {
        "link": os.path.islink(args.stock),
        "resolved": os.path.realpath(args.stock),
        "size": os.path.getsize(os.path.realpath(args.stock)),
        "mtime_ns": os.stat(os.path.realpath(args.stock)).st_mtime_ns,
    }
    patched_after = {
        "size": args.patched.stat().st_size,
        "mtime_ns": args.patched.stat().st_mtime_ns,
    }
    try:
        real_settings_after = REAL_SETTINGS.stat().st_mtime_ns if REAL_SETTINGS.exists() else None
    except OSError:
        real_settings_after = None

    print("## Hygiene\n")
    print(f"- real Settings.json ({REAL_SETTINGS}): before_mtime_ns={real_settings_before} after_mtime_ns={real_settings_after}")
    print(f"- stock binary before={stock_before}")
    print(f"- stock binary after ={stock_after}")
    print(f"- patched binary before={patched_before}")
    print(f"- patched binary after ={patched_after}")

    leftover = []
    ps = subprocess.run(["ps", "-eo", "pid,comm,args"], capture_output=True, text=True)
    for line in ps.stdout.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid_text, comm, command = parts
        try:
            if int(pid_text) == os.getpid():
                continue
        except ValueError:
            continue
        lowered = command.lower()
        if (
            comm.lower().startswith("ladybird")
            or "/usr/libexec/ladybird" in command
            or "/tmp/.mount_hello" in command
        ):
            leftover.append(line.strip())
        elif "ladybird" in lowered and ("--headless" in command or "AppImage" in command) and "grep" not in comm:
            leftover.append(line.strip())
    print(f"- leftover ladybird processes: {len(leftover)}")
    for line in leftover:
        print(f"    {line}")

    if real_settings_before != real_settings_after:
        hygiene_ok = False
    if stock_before != stock_after or patched_before != patched_after:
        hygiene_ok = False
    if leftover:
        hygiene_ok = False

    if not args.skip_hygiene:
        all_ok = all_ok and hygiene_ok
        print(f"- [{'PASS' if hygiene_ok else 'FAIL'}] hygiene (real Settings.json mtime, binaries untouched, 0 leftover processes)")
    print()

    elapsed = time.monotonic() - started
    print(f"Total runtime: {elapsed:.1f}s")
    print(f"OVERALL: {'PASS' if all_ok else 'FAIL'}")

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())