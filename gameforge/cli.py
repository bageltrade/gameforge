"""GAME FORGE CLI — Project 3. Banner + REPL + live missions."""
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gameforge.client import NVIDIAClient, ForgeError
from gameforge.agent import ForgeSession

VERSION = "0.1.0-forge"

# palette — NVIDIA green family
def _c(rgb, s, bold=False):
    return f"\x1b[38;2;{rgb}m" + ("\x1b[1m" if bold else "") + s + "\x1b[0m"
G = lambda s, **k: _c("118;185;0", s, **k)
W = lambda s, **k: _c("240;240;240", s, **k)
D = lambda s, **k: _c("120;120;120", s, **k)
O = lambda s, **k: _c("104;104;110", s, **k)


def banner(cfg):
    print()
    print(O("─" * 30) + W(" GAME FORGE ", bold=True) + O(f"{VERSION} · project 3 ") + O("─" * 30))
    print(G("  ▲▲") + W(" nvidia nemotron engine") + D("  ·  game-building agent"))
    print(D(f"  model: {cfg['model']}"))
    print(D("  missions build self-contained 3D games into games/<slug>/index.html"))
    print(D("  commands: /models /model <id> /games /play <slug> /quit"))
    print(O("─" * 86))


def serve_games(port=8091):
    games = os.path.join(ROOT, "games")
    handler = lambda *a, **k: SimpleHTTPRequestHandler(*a, directory=games, **k)
    srv = ThreadingHTTPServer(("0.0.0.0", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def repl():
    cfgp = os.path.join(ROOT, "config.json")
    cfg = json.load(open(cfgp))
    client = NVIDIAClient()
    banner(cfg)
    play_srv = None
    while True:
        try:
            line = input(G("forge>") + W(" ")).strip()
        except (EOFError, KeyboardInterrupt):
            print(); break
        if not line:
            continue
        if line.startswith("/"):
            cmd, *rest = line[1:].split(" ", 1)
            arg = rest[0].strip() if rest else ""
            if cmd in ("quit", "exit"):
                print(D("forge cold — bye")); break
            elif cmd == "models":
                try:
                    ids = client.list_models()
                    print(W(f"{len(ids)} models"))
                    for i in ids:
                        print("  " + (G("● ") if i == cfg["model"] else O("○ ")) + D(i))
                except Exception as e:
                    print(D(f"list failed: {e}"))
            elif cmd == "model":
                if arg:
                    cfg["model"] = arg
                    json.dump(cfg, open(cfgp, "w"), indent=1)
                    client.model = arg
                print(D("model → " + cfg["model"]))
            elif cmd == "games":
                gdir = os.path.join(ROOT, "games")
                for d in sorted(os.listdir(gdir)):
                    fp = os.path.join(gdir, d, "index.html")
                    if os.path.isfile(fp):
                        print(G("  ■ ") + W(d) + D(f"  {os.path.getsize(fp)//1024} KB · /play {d}"))
            elif cmd == "play":
                if play_srv is None:
                    play_srv = serve_games()
                slug = arg or ""
                print(G(f"▶ serving games/ on http://0.0.0.0:8091/{slug}/index.html"))
            else:
                print(D(f"unknown /{cmd}"))
            continue
        # mission
        print(D("▌ forge hot — building… (thinking · tool calls stream live)"))
        ses = ForgeSession(client)
        t0 = time.time()
        try:
            final = ses.run(line, on_event=lambda ev: _render_event(ev))
        except KeyboardInterrupt:
            print(D("\n✂ mission interrupted"))
            continue
        print()
        print(G("■ MISSION COMPLETE") + D(f"  {time.time()-t0:.0f}s"))
        if final:
            print(W(final))


def _render_event(ev):
    t = ev["type"]
    if t == "thinking":
        sys.stdout.write(D("·"))
        sys.stdout.flush()
    elif t == "content":
        pass  # tool-protocol prose; keep quiet
    elif t == "step":
        print(D(f"\n── step {ev['step']}/{ev['of']} ")+ O("─" * 60))
    elif t == "note":
        print(D(f"  ℹ {ev['text']}"))
    elif t == "tool":
        args = ", ".join(f"{k}={v}" for k, v in ev.get("args", {}).items())
        print("  " + G("⚒ ") + W(ev["name"]) + D(f"({args[:120]})"))
    elif t == "tool_result":
        print(D("    → " + ev["head"].replace("\n", " ⏎ ")[:180]))
    elif t == "error":
        print("  " + D("✗ " + ev["text"]))


def main():
    mission = " ".join(sys.argv[1:]).strip()
    if mission:
        cfg = json.load(open(os.path.join(ROOT, "config.json")))
        print(D(f"mission: {mission}"))
        ses = ForgeSession(NVIDIAClient())
        t0 = time.time()
        final = ses.run(mission, on_event=_render_event)
        print()
        print(G("■ MISSION COMPLETE") + D(f"  {time.time()-t0:.0f}s"))
        if final:
            print(W(final))
    else:
        repl()


if __name__ == "__main__":
    main()
