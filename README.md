# apple-silicon-llm-exporter

A Prometheus exporter for running local LLMs on Apple Silicon Macs (Mac Studio, Mac mini, MacBook Pro).

`node_exporter` tells you CPU and disk usage. It does not tell you what matters when a 35B model sits in unified memory: how close macOS is to swapping, what the GPU is doing, how many watts the machine draws, and which engines have which models loaded. This exporter covers that part.

- Single Python file, **standard library only** (Python 3.9+), no `sudo`
- Sampling runs in background threads, so a scrape returns in milliseconds
- Optional [macmon](https://github.com/vladkens/macmon) for power, temperature, GPU frequency and fans
- A ready-made Grafana dashboard ships in [heshi-dev-tpe/infra-monitoring](https://github.com/heshi-dev-tpe/infra-monitoring) (`Apple Silicon 本機 LLM`)

## Metrics

| Metric | Labels | Source |
|---|---|---|
| `macllm_memory_total_bytes`, `macllm_memory_used_bytes`, `macllm_memory_compressed_bytes` | | `sysctl`, `vm_stat` (used = active + wired + compressed) |
| `macllm_memory_free_percent` | | `memory_pressure`. Lower is worse; a better warning sign than "used" |
| `macllm_swap_total_bytes`, `macllm_swap_used_bytes`, `macllm_swapins_per_second`, `macllm_swapouts_per_second` | | `sysctl vm.swapusage`, `vm_stat` |
| `macllm_gpu_utilization_percent`, `macllm_gpu_memory_bytes` | | `ioreg` (IOAccelerator) |
| `macllm_power_watts` | `component` = sys, chip, cpu, gpu, ram, ane | macmon |
| `macllm_temperature_celsius` | `sensor` = cpu, gpu | macmon |
| `macllm_gpu_frequency_mhz`, `macllm_fan_rpm{fan}` | | macmon |
| `macllm_macmon_up` | | 1 if macmon is delivering samples |
| `macllm_engine_up` | `engine` | 1 if the engine is running and its API answers |
| `macllm_models_loaded` | | number of loaded models across engines |
| `macllm_model_loaded` | `engine`, `model`, `status` | one series per loaded model (value 1) |
| `macllm_model_size_bytes`, `macllm_model_context_length` | `engine`, `model` | when the engine reports them |
| `macllm_process_resident_bytes` | `kind` = engine / other, `process` | resident memory of engine processes, and of other processes above `MACLLM_BIG_PROCESS_GB` |
| `macllm_exporter_info{version}`, `macllm_scan_timestamp_seconds` | | exporter itself |

### How engines are detected

1. **LM Studio**: `~/.lmstudio/bin/lms ps --json`. This works whether or not the LM Studio API server is on, and reports size and context length.
2. **Known engine processes** (Ollama, Splash, llama.cpp, MLX-LM, mlx-serve, vLLM, mflux, ComfyUI, Draw Things, Jan, GPT4All) are recognised by their command line. The local TCP ports they listen on are probed with Ollama's `GET /api/ps` (loaded models only) and the OpenAI-compatible `GET /v1/models`.
3. With `MACLLM_PROBE_ALL_PORTS=1`, **every** local listening port is probed the same way. This finds unknown OpenAI-compatible servers; their name comes from the process (`python3 -m <module>`, the script, or the `.app`). Ports in `MACLLM_EXTRA_PORTS` are probed even when this is off.

Only `GET` requests to `127.0.0.1` are made, with a 0.7 s timeout. The scan runs every 30 seconds by default.

Limitations:

- Engines that `mmap` model weights (llama.cpp and friends) may show far less resident memory than the model size; watch `macllm_memory_used_bytes` and `macllm_gpu_memory_bytes` instead.
- A process with no API, an unknown name and less than `MACLLM_BIG_PROCESS_GB` of memory is not seen.
- OpenAI-compatible `/v1/models` lists the models a server *can* serve, which is not always the models it has *loaded*. At most 10 are reported per port.

## Install

```bash
brew install macmon          # optional: power, temperature, GPU frequency, fans
git clone https://github.com/heshi-dev-tpe/apple-silicon-llm-exporter.git
cd apple-silicon-llm-exporter
python3 macllm_exporter.py   # http://127.0.0.1:9835/metrics
```

### Run at login (launchd)

```bash
sed "s#/Users/YOU/apple-silicon-llm-exporter#$PWD#" launchd/dev.heshi.macllm-exporter.plist \
  > ~/Library/LaunchAgents/dev.heshi.macllm-exporter.plist
# edit MACLLM_LISTEN in that file if Prometheus runs on another machine
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.heshi.macllm-exporter.plist
```

Stop it with `launchctl bootout gui/$(id -u)/dev.heshi.macllm-exporter`.

If the listen address is not available yet (for example a Tailscale IP right after login), the exporter retries every 30 seconds.

### Configuration

| Variable | Default | |
|---|---|---|
| `MACLLM_LISTEN` | `127.0.0.1:9835` | address to serve `/metrics` on. Use a VPN IP rather than `0.0.0.0`: model names and process names are exposed |
| `MACLLM_SCAN_INTERVAL` | `30` | seconds between engine / process scans |
| `MACLLM_SAMPLE_INTERVAL` | `5` | seconds between memory / GPU samples |
| `MACLLM_BIG_PROCESS_GB` | `4` | report unrecognised processes using more than this |
| `MACLLM_PROBE_ALL_PORTS` | off | `1` to probe every local listening port |
| `MACLLM_EXTRA_PORTS` | | comma-separated ports to always probe |
| `MACLLM_LMS_BIN` | `~/.lmstudio/bin/lms` | LM Studio CLI |
| `MACLLM_MACMON_BIN` | `macmon` on `PATH` | |

### Prometheus

```yaml
scrape_configs:
  - job_name: macllm
    static_configs:
      - targets: ["100.64.0.3:9835"]
        labels: {host: mac-studio}
```

Give it the same `host` label as the Mac's node_exporter target, so dashboards can join them.

## License

MIT
