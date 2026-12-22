"""NVIDIA NIM client — integrate.api.nvidia.com/v1 (official OpenAI-compatible API).

Project 3 engine. stdlib-only. Handles the Nemotron 3.5 reasoning family:
  - dual stream: `reasoning_content` deltas (thinking) + `content` deltas (answer)
  - vision: image_url data-URIs for the -vl- models
  - retry armor on transient failures, graceful throttling backoff
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ForgeError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"[{code}] {msg}")
        self.code = code


class NVIDIAClient:
    def __init__(self, api_key=None, base_url=None, model=None, cfg_path=None):
        cfg_path = cfg_path or os.path.join(ROOT, "config.json")
        cfg = json.load(open(cfg_path))
        self.api_key = api_key or cfg["api_key"]
        self.base_url = (base_url or cfg["base_url"]).rstrip("/")
        self.model = model or cfg.get("model", "nvidia/nemotron-3.5-super-vl-120b-a12b")
        self.max_tokens = int(cfg.get("max_tokens", 8192))
        self.temperature = float(cfg.get("temperature", 0.5))

    # ---------- low level -----------------------------------------------------
    def _post(self, path, body, timeout=300, stream=False):
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json",
                     "Accept": "text/event-stream" if stream else "application/json"},
            method="POST")
        return urllib.request.urlopen(req, timeout=timeout)

    def list_models(self):
        req = urllib.request.Request(
            self.base_url + "/models",
            headers={"Authorization": f"Bearer {self.api_key}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return [m["id"] for m in json.load(r).get("data", [])]

    # ---------- high level ----------------------------------------------------
    def chat(self, messages, model=None, max_tokens=None, temperature=None,
             on_event=None, max_retries=2):
        """One completion. messages: [{role, content}] — content may be a list of
        parts for vision. Returns (content, reasoning, usage).

        on_event receives {"type":"thinking"|"content","text":...} deltas when
        streaming internally (used when callers pass on_event; we always stream
        so the agent loop can show live progress)."""
        body = {"model": model or self.model,
                "messages": messages,
                "max_tokens": max_tokens or self.max_tokens,
                "temperature": self.temperature if temperature is None else temperature,
                "stream": True}
        last_err = None
        for attempt in range(max_retries + 1):
            try:
                return self._consume(body, on_event)
            except ForgeError as e:
                last_err = e
                if e.code in (429, 500, 502, 503) and attempt < max_retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last_err = ForgeError(0, str(e))
                if attempt < max_retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise last_err
        raise last_err

    def _consume(self, body, on_event):
        content, reasoning = [], []
        usage = None
        with self._post("/chat/completions", body, stream=True) as resp:
            buf = b""
            while True:
                chunk = resp.read(1)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line.startswith(b"data: "):
                        continue
                    payload = line[6:].decode(errors="replace")
                    if payload == "[DONE]":
                        return "".join(content), "".join(reasoning), usage
                    try:
                        ev = json.loads(payload)
                    except Exception:
                        continue
                    if ev.get("usage"):
                        usage = ev["usage"]
                    ch = (ev.get("choices") or [{}])[0]
                    delta = ch.get("delta") or {}
                    r = delta.get("reasoning_content")
                    c = delta.get("content")
                    if r and on_event:
                        on_event({"type": "thinking", "text": r})
                        reasoning.append(r)
                    if c:
                        if on_event:
                            on_event({"type": "content", "text": c})
                        content.append(c)
                    if ch.get("finish_reason") == "stop" and not (c or r):
                        break
        return "".join(content), "".join(reasoning), usage

    # ---------- vision ----------------------------------------------------------
    def describe_image(self, image_path, prompt="Describe this image."):
        with open(image_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        ext = os.path.splitext(image_path)[1].lstrip(".").lower() or "png"
        mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp"}.get(ext, "png")
        return self.chat([{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/{mime};base64,{b64}"}}]}],
            max_tokens=600)
