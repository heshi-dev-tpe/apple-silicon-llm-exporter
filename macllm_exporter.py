#!/usr/bin/env python3
"""Prometheus exporter for local LLM inference on Apple Silicon Macs.

Exports memory pressure, swap, GPU utilisation, power / temperature (via macmon),
the inference engines that are running and the models they have loaded, and the
resident memory of big processes.

Standard library only. Sampling runs in background threads, so a scrape only
formats cached values and returns in milliseconds.

    python3 macllm_exporter.py                    # http://127.0.0.1:9835/metrics
    MACLLM_LISTEN=100.64.0.3:9835 python3 macllm_exporter.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

__version__ = "0.1.0"

# ---------- configuration (environment variables) ----------
LISTEN = os.environ.get("MACLLM_LISTEN", "127.0.0.1:9835")
SCAN_INTERVAL = float(os.environ.get("MACLLM_SCAN_INTERVAL", "30"))      # engine / process scan, seconds
SAMPLE_INTERVAL = float(os.environ.get("MACLLM_SAMPLE_INTERVAL", "5"))   # memory / GPU sampling, seconds
BIG_PROC_GB = float(os.environ.get("MACLLM_BIG_PROCESS_GB", "4"))        # list unrecognised processes above this RSS
# By default only ports opened by recognised engine processes are probed over HTTP.
# MACLLM_PROBE_ALL_PORTS=1 probes every local listening TCP port (finds unknown OpenAI-compatible servers).
PROBE_ALL = os.environ.get("MACLLM_PROBE_ALL_PORTS", "") in ("1", "true", "yes")
EXTRA_PORTS = {int(p) for p in os.environ.get("MACLLM_EXTRA_PORTS", "").replace(",", " ").split() if p.isdigit()}
LMS_BIN = Path(os.environ.get("MACLLM_LMS_BIN", str(Path.home() / ".lmstudio" / "bin" / "lms")))
MACMON_BIN = os.environ.get("MACLLM_MACMON_BIN") or shutil.which("macmon") or "/opt/homebrew/bin/macmon"

# Engines recognised by their command line. LM Studio is read through `lms ps` instead of HTTP.
KNOWN_ENGINES = [
    ("LM Studio", re.compile(r"\.lmstudio/|LM Studio\.app/")),
    ("Ollama", re.compile(r"(^|/)ollama(\s|$)")),
    ("Splash", re.compile(r"/Cellar/splash/|Splash\.app/")),
    ("llama.cpp", re.compile(r"llama-(server|cli)\b")),
    ("MLX-LM", re.compile(r"mlx_lm")),
    ("mlx-serve", re.compile(r"mlx[-_]serve")),
    ("vLLM", re.compile(r"\bvllm\b")),
    ("mflux", re.compile(r"mflux")),
    ("ComfyUI", re.compile(r"ComfyUI")),
    ("Draw Things", re.compile(r"Draw Things\.app/Contents/MacOS/")),
    ("Jan", re.compile(r"Jan\.app/")),
    ("GPT4All", re.compile(r"gpt4all", re.I)),
]


def sh(args: list[str], timeout: float = 5) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


# ---------- system sampling ----------
SYS: dict = {}


def _vm_stat() -> tuple[dict, int]:
    vm = sh(["vm_stat"])
    page = int(m.group(1)) if (m := re.search(r"page size of (\d+)", vm)) else 16384
    vals = {k.strip().lower(): int(v) for k, v in re.findall(r"^([^:\n]+):\s+(\d+)\.?$", vm, re.M)}
    return vals, page


def _gpu() -> dict:
    out = sh(["ioreg", "-r", "-d", "1", "-c", "IOAccelerator"])
    util = re.search(r'"Device Utilization %"=(\d+)', out)
    mem = re.search(r'"In use system memory"=(\d+)', out)
    return {"util": int(util.group(1)) if util else None, "mem": int(mem.group(1)) if mem else None}


def _sampler():
    prev_swap, prev_t = None, None
    total = int(sh(["sysctl", "-n", "hw.memsize"]).strip() or 0)
    while True:
        r: dict = {"memory_total": total or None}
        vm, page = _vm_stat()
        used = sum(vm.get(k, 0) for k in ("pages active", "pages wired down", "pages occupied by compressor"))
        r["memory_used"] = used * page if vm else None
        r["compressed"] = vm.get("pages occupied by compressor", 0) * page if vm else None
        p = re.search(r"free percentage: (\d+)%", sh(["memory_pressure"]))
        r["free_pct"] = int(p.group(1)) if p else None
        sw = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", sh(["sysctl", "-n", "vm.swapusage"]))
        r["swap_total"] = float(sw.group(1)) * 2**20 if sw else None
        r["swap_used"] = float(sw.group(2)) * 2**20 if sw else None
        now, swc = time.time(), (vm.get("swapins", 0), vm.get("swapouts", 0))
        if prev_swap is not None:
            dt = max(now - prev_t, 0.1)
            r["swapins_ps"] = round(max(swc[0] - prev_swap[0], 0) / dt, 2)
            r["swapouts_ps"] = round(max(swc[1] - prev_swap[1], 0) / dt, 2)
        prev_swap, prev_t = swc, now
        r["gpu"] = _gpu()
        SYS.clear()
        SYS.update(r)
        time.sleep(SAMPLE_INTERVAL)


# ---------- macmon: power, temperature, GPU frequency (optional) ----------
MACMON: dict = {}


def _macmon_reader():
    while True:
        try:
            proc = subprocess.Popen([MACMON_BIN, "pipe", "-i", "2000"], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
            for line in proc.stdout:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                t = m.get("temp") or {}
                MACMON.clear()
                MACMON.update({
                    "power": {k.replace("_power", ""): m[k] for k in
                              ("sys_power", "chip_power", "cpu_power", "gpu_power", "ram_power", "ane_power")
                              if isinstance(m.get(k), (int, float))},
                    "temp": {"cpu": t.get("cpu_temp_avg"), "gpu": t.get("gpu_temp_avg")},
                    "gpu_freq": m.get("gpu_freq_mhz") or (m.get("gpu_usage") or [None])[0],
                    "fans": [(f.get("name", str(i)), f.get("rpm")) for i, f in enumerate(m.get("fans") or [])],
                    "t": time.time(),
                })
        except Exception:
            pass
        time.sleep(5)                       # macmon exited or is missing: retry


# ---------- engines and loaded models ----------
ENGINES: dict = {"engines": {}, "models": [], "proc_mem": {}, "big": [], "t": 0.0}


def _http_json(port: int, path: str, timeout: float = 0.7):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read(2_000_000))


def _probe(port: int) -> list | None:
    """Ollama /api/ps (loaded models only), then OpenAI-compatible /v1/models. None if neither answers."""
    try:
        d = _http_json(port, "/api/ps")
        if isinstance(d, dict) and isinstance(d.get("models"), list):
            return [{"id": m.get("name"), "size": m.get("size"), "context": m.get("context_length")}
                    for m in d["models"]]
    except Exception:
        pass
    try:
        d = _http_json(port, "/v1/models")
        if isinstance(d, dict) and isinstance(d.get("data"), list):
            return [{"id": m.get("id"), "size": None, "context": m.get("context_length") or m.get("max_model_len")}
                    for m in d["data"]][:10]
    except Exception:
        pass
    return None


def _lmstudio() -> tuple[bool, list]:
    if not LMS_BIN.exists():
        return False, []
    r = subprocess.run([str(LMS_BIN), "ps", "--json"], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        return False, []
    models = []
    for m in json.loads(r.stdout or "[]"):
        if m.get("type") not in (None, "llm", "vlm", "embedding"):
            continue
        models.append({"engine": "LM Studio", "id": m.get("identifier") or m.get("modelKey"),
                       "size": m.get("sizeBytes"), "context": m.get("contextLength"),
                       "status": m.get("status") or "loaded"})
    return True, models


def _engine_of(cmd: str) -> str | None:
    for name, rx in KNOWN_ENGINES:
        if rx.search(cmd):
            return name
    return None


def _proc_name(cmd: str) -> str:
    """Readable name: the .app bundle, `python -m <module>`, the script, or the executable."""
    exe = cmd.split(" -")[0].strip()
    if ".app/" in exe:
        return Path(exe.split(".app/")[0] + ".app").name
    name = Path(exe).name or "unknown"
    if re.match(r"python[\d.]*$|uv$|node$", name):
        m = re.search(r"\s-m\s+(\S+)", cmd) or re.search(r"\s(\S+\.(?:py|js|mjs))\b", cmd)
        if m:
            return f"{name} {Path(m.group(1)).name}"
    return name


def _scan():
    procs = {}
    for line in sh(["ps", "-axo", "pid=,rss=,command="]).splitlines():
        p = line.strip().split(None, 2)
        if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
            procs[int(p[0])] = (int(p[1]) * 1024, p[2])
    listen: dict = {}
    pid = None
    for ln in sh(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"], timeout=10).splitlines():
        if ln.startswith("p"):
            pid = int(ln[1:])
        elif ln.startswith("n") and pid:
            host, _, port = ln[1:].rpartition(":")
            if port.isdigit() and host in ("*", "127.0.0.1", "[::1]", "localhost", "[::]"):
                listen.setdefault(pid, set()).add(int(port))
    own_port = int(LISTEN.rpartition(":")[2])
    engines: dict = {}
    models: list = []
    proc_mem: dict = {}
    big: list = []
    try:
        up, lm_models = _lmstudio()
    except Exception:
        up, lm_models = False, []
    if up:
        engines["LM Studio"] = 1
        models += lm_models
    me = os.getpid()
    for pid, (rss, cmd) in procs.items():
        if pid == me:
            continue
        name = _engine_of(cmd)
        found = []
        if name != "LM Studio":
            ports = listen.get(pid, set())
            candidates = ports if (name or PROBE_ALL) else ports & EXTRA_PORTS
            for port in sorted(candidates - {own_port, 9100}):
                ms = _probe(port)
                if ms is not None:
                    found.append((port, ms))
            if found and not name:
                name = _proc_name(cmd)
        if name:
            proc_mem[name] = proc_mem.get(name, 0) + rss
            engines.setdefault(name, 0)
            if name != "LM Studio":
                engines[name] = 1
            for port, ms in found:
                for m in ms:
                    models.append({"engine": name, "id": m["id"], "size": m["size"], "context": m["context"],
                                   "status": f"api:{port}"})
        elif rss >= BIG_PROC_GB * 2**30:
            big.append((_proc_name(cmd), pid, rss))
    if LMS_BIN.exists():
        engines.setdefault("LM Studio", 0)
    ENGINES.update(engines=engines, models=models, proc_mem=proc_mem, big=big, t=time.time())


def _scanner():
    while True:
        try:
            _scan()
        except Exception:
            pass
        time.sleep(SCAN_INTERVAL)


# ---------- exposition ----------
def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class _Out:
    def __init__(self):
        self.lines: list[str] = []
        self.seen: set[str] = set()

    def g(self, name: str, help_: str, val, labels: dict | None = None):
        if val is None:
            return
        if name not in self.seen:
            self.seen.add(name)
            self.lines += [f"# HELP {name} {help_}", f"# TYPE {name} gauge"]
        lab = "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items()) + "}" if labels else ""
        self.lines.append(f"{name}{lab} {val}")


def render() -> str:
    o = _Out()
    s, mm, e = dict(SYS), dict(MACMON), dict(ENGINES)
    o.g("macllm_exporter_info", "Exporter version", 1, {"version": __version__})
    o.g("macllm_memory_total_bytes", "Physical memory", s.get("memory_total"))
    o.g("macllm_memory_used_bytes", "Active + wired + compressed memory", s.get("memory_used"))
    o.g("macllm_memory_compressed_bytes", "Memory held by the compressor", s.get("compressed"))
    o.g("macllm_memory_free_percent", "memory_pressure free percentage (lower is worse)", s.get("free_pct"))
    o.g("macllm_swap_total_bytes", "Swap size", s.get("swap_total"))
    o.g("macllm_swap_used_bytes", "Swap used", s.get("swap_used"))
    o.g("macllm_swapins_per_second", "Swap-ins per second", s.get("swapins_ps"))
    o.g("macllm_swapouts_per_second", "Swap-outs per second", s.get("swapouts_ps"))
    gpu = s.get("gpu") or {}
    o.g("macllm_gpu_utilization_percent", "GPU device utilisation (ioreg)", gpu.get("util"))
    o.g("macllm_gpu_memory_bytes", "GPU in-use system memory (ioreg)", gpu.get("mem"))
    fresh = mm and time.time() - mm.get("t", 0) < 30
    o.g("macllm_macmon_up", "1 if macmon is delivering samples", 1 if fresh else 0)
    if fresh:
        for comp, w in mm.get("power", {}).items():
            o.g("macllm_power_watts", "Power draw from macmon (sys = whole machine, chip = SoC)",
                round(w, 2), {"component": comp})
        for sensor, t in (mm.get("temp") or {}).items():
            if isinstance(t, (int, float)) and t > 0:
                o.g("macllm_temperature_celsius", "Average temperature from macmon", round(t, 1), {"sensor": sensor})
        o.g("macllm_gpu_frequency_mhz", "GPU frequency from macmon", mm.get("gpu_freq"))
        for fan, rpm in mm.get("fans", []):
            o.g("macllm_fan_rpm", "Fan speed from macmon", rpm, {"fan": fan})
    for name, up in sorted(e["engines"].items()):
        o.g("macllm_engine_up", "Inference engine running (LM Studio: model loaded state via lms; others: API answering)",
            up, {"engine": name})
    o.g("macllm_models_loaded", "Number of loaded models across engines", len(e["models"]) if e["t"] else None)
    for m in e["models"]:
        o.g("macllm_model_loaded", "Loaded model (value 1); size and context in labels and companion metrics", 1,
            {"engine": m["engine"], "model": m["id"] or "", "status": m["status"] or ""})
        if m.get("size"):
            o.g("macllm_model_size_bytes", "Loaded model size as reported by the engine", int(m["size"]),
                {"engine": m["engine"], "model": m["id"] or ""})
        if m.get("context"):
            o.g("macllm_model_context_length", "Loaded model context length", int(m["context"]),
                {"engine": m["engine"], "model": m["id"] or ""})
    for name, rss in sorted(e["proc_mem"].items()):
        o.g("macllm_process_resident_bytes", "Resident memory of inference engines and unrecognised big processes",
            rss, {"kind": "engine", "process": name})
    for name, pid, rss in e["big"]:
        o.g("macllm_process_resident_bytes", "Resident memory of inference engines and unrecognised big processes",
            rss, {"kind": "other", "process": f"{name} (pid {pid})"})
    o.g("macllm_scan_timestamp_seconds", "Unix time of the last engine scan", round(e["t"], 3) if e["t"] else None)
    return "\n".join(o.lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] == "/metrics":
            body, ctype, code = render().encode(), "text/plain; version=0.0.4; charset=utf-8", 200
        elif self.path == "/":
            body, ctype, code = b'<a href="/metrics">/metrics</a>\n', "text/html", 200
        else:
            body, ctype, code = b"not found\n", "text/plain", 404
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    host, _, port = LISTEN.rpartition(":")
    threading.Thread(target=_sampler, daemon=True).start()
    threading.Thread(target=_scanner, daemon=True).start()
    if Path(MACMON_BIN).exists():
        threading.Thread(target=_macmon_reader, daemon=True).start()
    while True:                             # the address (e.g. a Tailscale IP) may not exist yet at login
        try:
            srv = ThreadingHTTPServer((host or "127.0.0.1", int(port)), Handler)
            break
        except OSError as err:
            print(f"cannot bind {LISTEN}: {err}; retrying in 30 s", flush=True)
            time.sleep(30)
    print(f"macllm-exporter {__version__} listening on http://{LISTEN}/metrics", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
