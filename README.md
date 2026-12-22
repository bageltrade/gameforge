# GAME FORGE — Project 3

> ▲▲ An AI agent that **builds high-end 3D games** — single-file, self-contained,
> playable anywhere — powered by **NVIDIA Nemotron 3.5 Super VL 120B-A12B**
> (`integrate.api.nvidia.com/v1`, official API).

Give it a mission in plain language. It plans, writes the full game, **inlines every
library so the HTML runs offline**, renders it headlessly, **looks at the result and
fixes what it sees** — until the report is clean.

## What the agent does

1. **Plans** the game (visible reasoning — Nemotron thinks out loud).
2. **Writes** the complete game to `games/<slug>/index.html` (Three.js r160, ACES tone
   mapping, soft shadows, fog, emissive bloom feel, particles, synth audio, touch +
   keyboard, game-over/restart, **DLSS-style internal-resolution upscaling** with a
   OFF/Quality/Balanced/Performance HUD toggle).
3. **`self_contain`** — downloads the CDN libraries and inlines them (importmap entries
   become runtime blob URLs), so the single file works offline, in sandboxed iframes,
   on phones.
4. **`render_check`** — headless-renders the game, captures console errors, WebGL
   backend, FPS, and a screenshot. The agent reads the report and **fixes its own bugs**.
5. Repeats until clean, then reports: name, controls, graphics features, path.

## Run

```bash
git clone https://github.com/bageltrade/gameforge && cd gameforge
cp config.example.json config.json   # paste your NVIDIA API key
python3 -m gameforge.cli "Build a high-end 3D endless canyon flyer called DUNE SKIMMER"
```

REPL: `python3 -m gameforge.cli` → type missions; `/models`, `/model <id>`,
`/games`, `/play <slug>` (serves `games/` at `http://0.0.0.0:8091`), `/quit`.

Any of the 33 NIM models works: `/model nvidia/nemotron-3-ultra-550b-a55b` for the
550B beast, `nvidia/nemotron-3.5-lightning-30b-a3b` for speed.

## Architecture

```
mission ─→ ForgeSession (ReAct loop, <<<TOOL>>> protocol)
             ├─ write_file / read_file / list_files   (games/ sandbox)
             ├─ self_contain                          (CDN → inline + blob importmap)
             └─ render_check                          (headless Chromium: errors, fps, shot)
          ↳ NVIDIAClient — dual-stream (reasoning_content + content), vision, retry armor
```

- stdlib-only engine client; `render_check` needs Playwright when available and
  degrades gracefully where it isn't (Termux ships anyway).
- Games are **one HTML file each** — the library payloads are inside, so a game is
  typically 0.7–2 MB, runs offline at 60fps, phone or desktop.

## Graphics bar (baked into the system prompt)

ACES filmic tone mapping · sRGB · PCFSoft shadows · exponential fog · emissive
bloom · particles · synthwave/gradient skies · DLSS-style render-scale upscaling
(OFF 1× / Quality 0.85× / Balanced 0.66× / Performance 0.5×) · WebAudio synth SFX ·
FPS counter · start/game-over overlays · mobile touch controls.

## Status

v0.1.1-forge — NEON DRIFT shipped and **playable-verified end-to-end** (Playwright:
START → steer → boost → score increases, zero page errors).

Engine fixes this release:
- `self_contain` wildcard importmap: a trailing-slash key (`three/addons/`) mapped to a
  single blob URL is invalid per spec (and blobs can't resolve the addons' relative
  imports) — the whole module graph silently died while the static overlay still
  rendered. Now crawls every wildcard-prefixed import (transitive closure), fetches each
  addon, rewrites relative `./`/`../` imports to bare specifiers, and emits one
  template + blob entry per file.
- New `fix_addons` tool repairs already-self-contained files that still carry the
  broken wildcard entry.
- `render_check` no longer fabricates false positives: it reads canvas size **before**
  creating any WebGL context, treats the default 300×150 canvas as FAIL (the game
  script never initialized), and emits a PASS / WEAK / FAIL verdict with page errors
  attached.

## Status (v0.1.0-forge)

client verified live (reasoning + answer streaming, vision endpoints,
33 models listed); toolbelt unit-tested (self-contain blob importmap renders three.js
r160 offline at 61fps with zero console errors); first full mission: NEON DRIFT.
