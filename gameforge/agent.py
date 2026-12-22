"""GAME FORGE agent — ReAct loop on NVIDIA Nemotron.

The model plans, writes game code, self-contains it (inlines CDN libs so the
single HTML file runs anywhere), renders it headlessly and LOOKS at the result,
then fixes what it saw. Tools are real filesystem + rendering operations.
"""
import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request

from .client import NVIDIAClient, ForgeError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SYSTEM_PROMPT = """You are GAME FORGE (Project 3) — an elite game director/engineer that builds
high-end, beautiful, playable 3D games as SINGLE self-contained HTML files.

# TOOL PROTOCOL (strict)
When you need a tool, output EXACTLY this block as the only thing in your reply, then STOP:
<<<TOOL>>>
{"tool": "tool_name", "args": {"param": "value"}}
<<<END>>>
For write_file/patch_file/append_file, OMIT "content" from the JSON and put the file
content in a fence right after the block — the harness wires it up automatically:
<<<TOOL>>>
{"tool": "write_file", "args": {"path": "games/slug/index.html"}}
<<<END>>>
<<<CONTENT>>>
...the complete file content, raw, no escaping...
<<<ENDCONTENT>>>
write_file creates/overwrites; append_file appends to an existing file. NEVER put the
file content inside the JSON itself (raw newlines there break parsing). If a file is
large (over ~300 lines), split it across turns: write_file the first chunk, then
append_file the following chunks in order.
The content must NOT contain the string <<<ENDCONTENT>>>. JSON stays tiny; the fence
carries the bytes. One tool block per turn; after it, stop — the next message is the
tool result. Never simulate tool results.

# TOOLS
{tool_list}

# GRAPHICS BAR (every game must hit this)
- Three.js r160+ (ES modules + importmap) for 3D, WebGL2.
- ACES filmic tone mapping, sRGB output, soft dynamic shadows (PCFSoft), exponential fog.
- Bloom/glow feel (emissive materials + UnrealBloomPass via three/addons), particle systems.
- **DLSS-style upscaling**: render at a lower internal resolution and upscale with smoothing +
  a sharpening pass. Expose a "DLSS" toggle: Quality (0.85x), Balanced (0.66x), Performance (0.5x),
  OFF (1x) — show current mode in the HUD. Implement via renderer.setPixelRatio / setSize on an
  internal target, CSS-upscaled canvas, plus a subtle CSS contrast/sharpen filter.
- Fullscreen button, FPS counter, pointer-lock or touch controls (mobile MUST be playable),
  keyboard (WASD/arrows/space) + on-screen touch joystick when touch is detected.
- Audio: WebAudio synth SFX (no external files).
- Beautiful art direction: pick a bold palette, gradient skies, animated lights. No plain cubes
  on a gray floor — sculpt a world (city, canyon, ocean, space station...).

# HARD RULES
1. The final game is ONE file: games/<slug>/index.html, everything inline, works offline,
   no external requests at runtime (use the self_contain tool to inline three.js + addons).
2. 60fps target on a phone: cap pixel work, reuse geometries, no per-frame allocations in loops.
3. After writing the file ALWAYS run self_contain, then render_check, then READ the result and
   fix every error/blank-screen it reports. Iterate until render_check reports a clean render.
4. Write complete, working code — no placeholders, no TODOs, no truncation.
5. {max_steps} steps per mission. Plan: scaffold → write → self_contain → render_check → fix → done.
When the game is verified, reply with the final answer: game name, controls, graphics features,
and the file path."""


class Tools:
    def __init__(self, games_dir=None):
        self.games_dir = games_dir or os.path.join(ROOT, "games")
        os.makedirs(self.games_dir, exist_ok=True)

    def spec(self):
        return [
            {"name": "write_file", "desc": "Write text to a path under games/ (creates dirs)",
             "args": {"path": "games/<slug>/index.html", "content": "in <<<CONTENT>>> fence, not JSON"}},
            {"name": "append_file", "desc": "Append text to an existing file under games/ (use to split big files)",
             "args": {"path": "games/<slug>/index.html", "content": "in <<<CONTENT>>> fence, not JSON"}},
            {"name": "read_file", "desc": "Read a file (head/tail if huge)",
             "args": {"path": "games/<slug>/index.html", "max_chars": "optional int"}},
            {"name": "list_files", "desc": "List files under games/",
             "args": {"subdir": "optional"}},
            {"name": "self_contain", "desc": "Download external <script src>/<link href> CDNs and "
             "inline them into the HTML so the single file works offline",
             "args": {"path": "games/<slug>/index.html"}},
            {"name": "render_check", "desc": "Headless-render the game and REPORT console errors + "
             "what is visibly on screen + a screenshot path + PASS/FAIL verdict "
             "(default 300x150 canvas = your script crashed). Use it after every build.",
             "args": {"path": "games/<slug>/index.html", "seconds": "how long to run (default 8)"}},
            {"name": "fix_addons", "desc": "Repair an ALREADY self-contained file whose importmap "
             "still has a broken trailing-slash wildcard (e.g. 'three/addons/' → one blob): "
             "fetches every addon dep, rewrites relative imports, re-inlines as per-file blobs",
             "args": {"path": "games/<slug>/index.html", "base_url": "optional CDN base, e.g. https://unpkg.com/three@0.160.0/examples/jsm/"}},
        ]

    # ---------- implementations ---------------------------------------------
    def _safe(self, path):
        p = os.path.realpath(os.path.join(self.games_dir, path.replace("games/", "", 1)
                                          if path.startswith("games/") else path))
        if not p.startswith(os.path.realpath(self.games_dir)):
            raise ValueError("path escapes games/")
        return p

    def write_file(self, path, content):
        fp = self._safe(path)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w") as f:
            f.write(content)
        return f"written {len(content)} chars → {path}"

    def append_file(self, path, content):
        fp = self._safe(path)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "a") as f:
            f.write(content)
        return f"appended {len(content)} chars → {path} (now {os.path.getsize(fp)} bytes)"

    def read_file(self, path, max_chars=4000):
        fp = self._safe(path)
        s = open(fp, encoding="utf-8", errors="replace").read()
        mc = int(max_chars or 4000)
        if len(s) <= mc:
            return s
        return s[:mc // 2] + f"\n...[{len(s) - mc} chars omitted]...\n" + s[-mc // 2:]

    def list_files(self, subdir=""):
        base = os.path.join(self.games_dir, subdir or "")
        out = []
        for r, _d, fs in os.walk(base):
            for f in fs:
                fp = os.path.join(r, f)
                out.append(f"{os.path.relpath(fp, self.games_dir)} ({os.path.getsize(fp)} bytes)")
        return "\n".join(out) or "(empty)"

    def self_contain(self, path):
        """Inline external scripts + importmap entries (blob URLs) so the single
        HTML file runs offline with zero network."""
        fp = self._safe(path)
        html = open(fp, encoding="utf-8").read()
        state = {"inlined": 0, "failed": [], "cache": {}}

        def grab(url):
            if url in state["cache"]:
                return state["cache"][url]
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                code = r.read().decode("utf-8", "replace")
            state["cache"][url] = code
            return code

        def script_tag(m):
            """Inline <script ...src="URL"...>...</script> preserving type attrs."""
            tag_open, url = m.group(1), m.group(2)
            try:
                code = grab(url)
                keep = 'type="module" ' if 'type="module"' in tag_open else ""
                return ("<script " + keep + '>\n/* inlined from ' + url + " */\n"
                        + code + "\n</script>")
            except Exception as e:
                state["failed"].append(f"{url} ({e})")
                return m.group(0)

        def importmap_block(m):
            """Replace the importmap with: module templates + a bootstrap that
            mints blob URLs and injects the importmap at runtime (offline-safe).
            Trailing-slash wildcard keys (e.g. three/addons/) are expanded into
            per-file blob modules by crawling the game's actual imports + the
            addons' transitive relative imports (blobs cannot resolve relatives)."""
            try:
                spec = json.loads(m.group(1))
            except Exception:
                return m.group(0)
            templates, runtime = [], {}
            scopes = [spec.get("imports", {})]
            scopes += [s.get("imports", {}) for s in spec.get("scopes", {}).values()]
            n = 0
            wildcards = {k: v for imp in scopes for k, v in imp.items()
                         if str(k).endswith("/") and str(v).startswith("http")}

            def resolve_rel(base_path, rel):
                # base_path: path (no host) of the importing file; rel: './x.js' or '../y/z.js'
                import posixpath
                return posixpath.normpath(posixpath.join(posixpath.dirname(base_path), rel))

            addon_files = {}          # bare specifier (wildkey+subpath) -> source code
            addon_urls = {}           # bare specifier -> absolute URL

            def fetch_addon(bare, url):
                if bare in addon_files:
                    return
                try:
                    code = grab(url)
                except Exception as e:
                    state["failed"].append(f"{bare} → {url} ({e})")
                    addon_files[bare] = (f"/* FETCH FAILED: {url}: {e} */\n"
                                         "throw new Error('addon fetch failed: " + bare + "');")
                    return
                # sub-path of this file relative to the wildcard base (no version prefix)
                file_sub = url[len(WILDCARD_BASE):] if url.startswith(WILDCARD_BASE) \
                    else urlsplit(url).path.lstrip("/")
                # rewrite relative imports to bare specifiers under the same namespace
                def rew(mm):
                    kw, q, rel = mm.group(1), mm.group(2), mm.group(3)
                    sub = resolve_rel(file_sub, rel)
                    dep_bare = wildkey + sub.lstrip("/")
                    dep_url = WILDCARD_BASE + sub.lstrip("/")
                    fetch_addon(dep_bare, dep_url)
                    return f"{kw}{q}{dep_bare}{q}"
                code = re.sub(r"(from\s*|import\s*)(['\"])(\.{1,2}/[^'\"]+)\2", rew, code)
                addon_files[bare] = code
                addon_urls[bare] = url

            from urllib.parse import urlsplit

            # collect the game's own module sources to learn which addon files are used
            mod_srcs = re.findall(r'<script\s+type="module"[^>]*>(.*?)</script>', html, re.S)
            spec_re = re.compile(r"""(?:from|import)\s*['"]([^'"]+)['"]""")
            for wildkey, base in wildcards.items():
                WILDCARD_BASE = base if base.endswith("/") else base + "/"
                used = set()
                for src in mod_srcs:
                    for sp in spec_re.findall(src):
                        if sp.startswith(wildkey):
                            used.add(sp)
                for sp in sorted(used):
                    fetch_addon(sp, WILDCARD_BASE + sp[len(wildkey):])

            def emit_template(key, code):
                nonlocal_placeholder = None  # keep flake quiet
                return code

            for imp in scopes:
                for key, url in list(imp.items()):
                    if str(key).endswith("/") and str(url).startswith("http"):
                        continue          # replaced by per-file addon entries below
                    if not str(url).startswith("http"):
                        continue
                    try:
                        code = grab(url)
                        n += 1
                        key_id = f"mod{n}"
                        safe = code.replace("</script", "<\\/script")
                        templates.append('<script type="text/plain" data-mod="%s">%s</script>'
                                         % (key_id, safe))
                        runtime[key] = f"window.__b_{key_id}"
                    except Exception as e:
                        state["failed"].append(f"{url} ({e})")
            for bare, code in addon_files.items():
                n += 1
                key_id = f"mod{n}"
                safe = code.replace("</script", "<\\/script")
                templates.append('<script type="text/plain" data-mod="%s">%s</script>'
                                 % (key_id, safe))
                runtime[bare] = f"window.__b_{key_id}"
            if not templates:
                return m.group(0)
            state["inlined"] += len(templates)
            bootstrap = (
                "<script>\n(function(){\n  const map = {imports: {}, scopes: {}};\n"
                "  document.querySelectorAll('script[type=\"text/plain\"][data-mod]').forEach(s => {\n"
                "    window['__b_' + s.dataset.mod] = URL.createObjectURL("
                "new Blob([s.textContent], {type: 'text/javascript'}));\n  });\n"
                + "".join(f"  map.imports[{json.dumps(k)}] = {vid};\n"
                          for k, vid in runtime.items())
                + "  const im = document.createElement('script');\n"
                "  im.type = 'importmap';\n"
                "  im.textContent = JSON.stringify(map);\n"
                "  document.head.prepend(im);\n})();\n</script>")
            return "\n".join(templates) + "\n" + bootstrap

        html = re.sub(r'<script\s+type="importmap">(.*?)</script>', importmap_block, html, flags=re.S)
        html = re.sub(r'(<script[^>]*?)\ssrc="(https://[^"]+)"([^>]*)>\s*</script>', script_tag, html)
        with open(fp, "w", encoding="utf-8") as f:
            f.write(html)
        msg = (f"self-contained: {state['inlined']} inline/blob resource(s), "
               f"file now {os.path.getsize(fp)} bytes")
        if state["failed"]:
            msg += " · FAILED: " + "; ".join(state["failed"])
        return msg

    def fix_addons(self, path, base_url=None):
        """Repair an already-self-contained file whose runtime importmap maps a
        trailing-slash wildcard (e.g. three/addons/) to a single invalid blob.
        Removes the wildcard entry, crawls the game's addon imports + transitive
        relative deps, and injects per-file blob modules into the bootstrap."""
        fp = self._safe(path)
        html = open(fp, encoding="utf-8").read()
        stripped = re.sub(r'<script type="text/plain"[^>]*>.*?</script>', "", html, flags=re.S)
        if '<script type="importmap">' in stripped:
            return "file not self-contained yet — run self_contain first"
        # find a broken wildcard entry in the runtime map
        wild_re = re.findall(r'map\.imports\["([^"]*/)"\] = (window\.__b_\w+);', html)
        if not wild_re:
            return "no wildcard importmap entries — nothing to fix"
        # game module sources
        mod_srcs = re.findall(r'<script\s+type="module"[^>]*>(.*?)</script>', html, re.S)
        spec_re = re.compile(r"""(?:from|import)\s*['"]([^'"]+)['"]""")
        used = {}
        for src in mod_srcs:
            for sp in spec_re.findall(src):
                for wk, _vid in wild_re:
                    if sp.startswith(wk):
                        used.setdefault(sp, wk)
        if not used:
            # drop the broken entries, keep everything else
            html2 = re.sub(r'\s*map\.imports\["[^"]*/"\] = window\.__b_\w+;', "", html)
            open(fp, "w", encoding="utf-8").write(html2)
            return "no addon imports found — removed broken wildcard entries only"
        base = base_url or "https://unpkg.com/three@0.160.0/examples/jsm/"
        if not base.endswith("/"):
            base += "/"
        state = {"failed": [], "cache": {}}

        def grab(url):
            if url in state["cache"]:
                return state["cache"][url]
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                code = r.read().decode("utf-8", "replace")
            state["cache"][url] = code
            return code

        import posixpath
        from urllib.parse import urlsplit

        addon_files, order = {}, []

        def resolve_rel(base_path, rel):
            return posixpath.normpath(posixpath.join(posixpath.dirname(base_path), rel))

        def fetch_addon(bare, url, wildkey):
            if bare in addon_files:
                return
            try:
                code = grab(url)
            except Exception as e:
                state["failed"].append(f"{bare} ({e})")
                addon_files[bare] = (f"/* FETCH FAILED: {url}: {e} */\n"
                                     "throw new Error('addon fetch failed: " + bare + "');")
                order.append(bare)
                return
            file_sub = url[len(base):] if url.startswith(base) else urlsplit(url).path.lstrip("/")

            def rew(mm):
                kw, q, rel = mm.group(1), mm.group(2), mm.group(3)
                sub = resolve_rel(file_sub, rel)
                dep_bare = wildkey + sub.lstrip("/")
                dep_url = base + sub.lstrip("/")
                fetch_addon(dep_bare, dep_url, wildkey)
                return f"{kw}{q}{dep_bare}{q}"

            code = re.sub(r"(from\s*|import\s*)(['\"])(\.{1,2}/[^'\"]+)\2", rew, code)
            addon_files[bare] = code
            order.append(bare)

        for sp, wk in sorted(used.items()):
            fetch_addon(sp, base + sp[len(wk):], wk)

        # build templates + runtime lines
        n_mod = len(re.findall(r'data-mod="mod(\d+)"', html))
        templates, runtime = [], []
        i = n_mod
        for bare in order:
            i += 1
            safe = addon_files[bare].replace("</script", "<\\/script")
            templates.append('<script type="text/plain" data-mod="mod%d">%s</script>'
                             % (i, safe))
            runtime.append(f'  map.imports[{json.dumps(bare)}] = window.__b_mod{i};')
        # remove broken wildcard runtime entries
        html = re.sub(r'\s*map\.imports\["[^"]*/"\] = window\.__b_\w+;', "", html)
        # insert templates right before the bootstrap script
        anchor = html.index("(function(){\n  const map")
        script_start = html.rfind("<script>", 0, anchor)
        html = html[:script_start] + "\n".join(templates) + "\n" + html[script_start:]
        # insert runtime lines before the importmap injection
        inj = html.index("  const im = document.createElement('script');")
        html = html[:inj] + "\n".join(runtime) + "\n" + html[inj:]
        open(fp, "w", encoding="utf-8").write(html)
        msg = (f"fix_addons: {len(order)} addon module(s) inlined as blobs "
               f"(file now {os.path.getsize(fp)} bytes)")
        if state["failed"]:
            msg += " · FAILED: " + "; ".join(state["failed"])
        return msg

    def render_check(self, path, seconds=8):
        """Headless render + console error capture + vision-ready screenshot."""
        fp = self._safe(path)
        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            return ("render_check unavailable in this environment (no headless browser). "
                    "Ship anyway — but only after triple-checking your code by reading it back.")
        secs = max(4, int(seconds or 8))
        errors, logs = [], []
        url = "file://" + fp
        shot = fp.replace("index.html", "shot.png")
        try:
            with sync_playwright() as p:
                b = p.chromium.launch(args=["--no-sandbox", "--use-gl=angle",
                                            "--enable-unsafe-swiftshader"])
                pg = b.new_page(viewport={"width": 900, "height": 560})
                pg.on("console", lambda m: logs.append(f"{m.type}: {m.text[:200]}")
                      if m.type in ("error", "warning") else None)
                pg.on("pageerror", lambda e: errors.append(str(e)[:300]))
                pg.goto(url, timeout=30000)
                pg.wait_for_timeout(secs * 1000)
                canvas_info = pg.evaluate("""() => {
                    const c = document.querySelector('canvas');
                    if (!c) return {canvas: false};
                    // read size FIRST — do not create a context on a dead canvas
                    const w = c.width, h = c.height;
                    const out = {canvas: true, w, h};
                    if (w === 300 && h === 150) {
                        // default canvas size = the game's script never initialized it.
                        // Creating a context here would fabricate a false positive.
                        out.gl = 'unprobed-default-size';
                        return out;
                    }
                    const gl = c.getContext('webgl2') || c.getContext('webgl');
                    out.gl = gl ? (gl instanceof WebGL2RenderingContext ? 'webgl2' : 'webgl') : 'none';
                    return out;
                }""")
                pg.screenshot(path=shot)
                fps = pg.evaluate("""() => new Promise(res => {
                    let n = 0; const t0 = performance.now();
                    requestAnimationFrame(function loop(){ n++;
                      if (performance.now() - t0 < 1000) requestAnimationFrame(loop);
                      else res(n); }); })""")
                b.close()
        except Exception as e:
            return f"RENDER FAILED: {str(e)[:400]} — fix and re-run render_check."
        dead_canvas = canvas_info.get("canvas") is False or \
            canvas_info.get("gl") == "unprobed-default-size"
        if dead_canvas:
            verdict = ("VERDICT: FAIL — canvas missing or still at default 300x150 size, "
                       "meaning the game's module script never initialized (crashed at "
                       "load/imports or during init). Fix the page errors above and re-run.")
        elif errors:
            verdict = ("VERDICT: WEAK — something rendered, but page errors were thrown "
                       "at runtime. Inspect them; they may break gameplay mid-run.")
        else:
            verdict = "VERDICT: PASS — canvas live, no page errors."
        err_txt = ("\nPAGE ERRORS:\n" + "\n".join(errors)) if errors else ""
        warn_txt = ("\nCONSOLE:\n" + "\n".join(logs[:8])) if logs else ""
        return (f"RENDER REPORT for {path}\n"
                f"canvas: {canvas_info}\n"
                f"~fps: {fps}\n"
                f"screenshot: {shot}\n"
                f"{verdict}"
                f"{err_txt}{warn_txt}")


TOOLBELT = Tools()


def exec_tool(name, args):
    try:
        fn = getattr(TOOLBELT, name)
        return str(fn(**{k: v for k, v in (args or {}).items()}))
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {str(e)[:300]}"


class ForgeSession:
    """One mission = one agent conversation."""

    def __init__(self, client=None, max_steps=14):
        self.client = client or NVIDIAClient()
        self.max_steps = max_steps

    def _parse_tool_block(self, text):
        """Multi-strategy parser. Returns (name, args) or None.
        Handles: canonical JSON+fence; fence-open salvage (truncated close);
        JSON-fail salvage (raw newlines broke the JSON); raw-remainder content."""
        if "<<<TOOL>>>" not in text:
            return None
        try:
            blob = text.split("<<<TOOL>>>", 1)[1].split("<<<END>>>", 1)[0].strip()
        except Exception:
            return None
        name = None
        args = {}
        try:
            data = json.loads(blob)
            name = data.get("tool")
            args = data.get("args", {}) or {}
        except Exception:
            mtool = re.search(r'"tool"\s*:\s*"([a-z_]+)"', blob)
            mpath = re.search(r'"path"\s*:\s*"([^"]*)"', blob)
            if mtool:
                name = mtool.group(1)
                args = {"path": mpath.group(1)} if mpath else {}
        if not name:
            return None
        fenceable = name in ("write_file", "patch_file", "append_file")
        after = text.split("<<<END>>>", 1)[1] if "<<<END>>>" in text else ""
        m = re.search(r"<<<CONTENT>>>\n?(.*?)(?:<<<ENDCONTENT>>>|$)", after, re.S)
        if m and fenceable:
            args["content"] = m.group(1)
            return name, args
        if fenceable and "content" in args:
            return name, args
        if fenceable and after.strip():
            args["content"] = after.strip("\n")
            return name, args
        if fenceable:
            return None          # no content anywhere → nudge
        return name, args

    def run(self, mission, on_event=None):
        """Returns final answer text. on_event: {type: thinking|content|step|tool|note}."""

        def emit(ev):
            if on_event:
                on_event(ev)

        cats = {}
        for t in TOOLBELT.spec():
            cats.setdefault("TOOLS", []).append(t)
        tl = "\n".join(f"- {t['name']}: {t['desc']} (args: " +
                       ", ".join(t.get("args", {}).keys()) + ")" for t in TOOLBELT.spec())
        prompt = (SYSTEM_PROMPT.replace("{tool_list}", tl)
                  .replace("{max_steps}", str(self.max_steps))
                  + "\n\n# MISSION\n" + mission)
        msgs = [{"role": "system", "content": prompt}]
        final = ""
        last_sig, rep = None, 0
        for step in range(self.max_steps):
            emit({"type": "step", "step": step + 1, "of": self.max_steps})
            try:
                answer, reasoning, usage = self.client.chat(msgs, on_event=emit)
            except ForgeError as e:
                emit({"type": "error", "text": str(e)})
                return final
            if reasoning:
                emit({"type": "note", "text": f"[model thought {len(reasoning)} chars]"})
            text = (answer or "").strip()
            if not text:
                emit({"type": "note", "text": "empty reply — retrying"})
                msgs.append({"role": "user", "content": "Continue the mission. Output the next tool block or the final answer."})
                continue
            msgs.append({"role": "assistant", "content": text})
            tool = self._parse_tool_block(text)
            if not tool and "<<<TOOL>>>" in text:
                head = " ".join(text[:300].split())
                emit({"type": "note", "text": f"tool block unparseable — nudged. head: {head[:240]}"})
                msgs.append({"role": "user", "content":
                    "Your tool block could not be parsed. Rules: (1) JSON args contain ONLY the "
                    "path — NEVER the file content inside the JSON. (2) Put the file content raw "
                    "after <<<END>>>, wrapped in <<<CONTENT>>> ... <<<ENDCONTENT>>>. (3) If the "
                    "file is big, split it: write_file the first chunk, then append_file the rest "
                    "(under ~300 lines per turn). Shape:\n"
                    "<<<TOOL>>>\n{\"tool\": \"write_file\", \"args\": {\"path\": \"games/x/index.html\"}}\n<<<END>>>\n"
                    "<<<CONTENT>>>\n...raw file content...\n<<<ENDCONTENT>>>"})
                continue
            if tool:
                name, targs = tool
                sig = (name, json.dumps(targs, sort_keys=True)[:400])
                rep = rep + 1 if sig == last_sig else 1
                last_sig = sig
                if rep >= 3:
                    emit({"type": "note", "text": "loop guard: same tool call 3× — forcing different approach"})
                    targs = dict(targs)
                    targs["__nudge"] = "change approach"
                emit({"type": "tool", "name": name, "args": {k: (str(v)[:60] + "…" if isinstance(v, str) and len(str(v)) > 60 else v)
                                                             for k, v in (targs or {}).items()}})
                result = exec_tool(name, targs)
                emit({"type": "tool_result", "name": name, "head": result[:200]})
                msgs.append({"role": "user", "content": f"[TOOL RESULT — {name}]\n{result}\n\n"
                             "Continue the mission: next tool block, or the final answer when the "
                             "game is verified."})
                continue
            if "<<<TOOL>>>" in text:
                msgs.append({"role": "user", "content":
                    "That looks like an unfinished tool block, not a final answer. Re-emit the "
                    "tool block correctly (JSON + <<<CONTENT>>> fence), or give the final answer."})
                continue
            final = text
            break
        else:
            emit({"type": "note", "text": "step budget reached"})
        return final
