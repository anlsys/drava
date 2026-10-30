# AGENTS.md — Drava

Instructions for AI coding agents working in this repo. Read this first.

Drava is a C++20 streaming runtime (built on the xkrt task runtime) for
detector/inference dataflow pipelines, with a SWIG Python binding and example
apps (ptychonn, tomogan, iris_knn, bare_runtime, dataflow). Frames enter over a
transport (Unix socket or NATS JetStream), are dispatched in batches to a
user callback, and predictions are published downstream.

---

## 1. Hard constraint: the C++ build is JLSE-only

The runtime depends on **xkrt** (INRIA GitLab), **yaml-cpp**, optionally **NATS
(nats.c)** and **NVML/CUDA**, and a **no-GIL Python 3.14** build — available only
on the JLSE cluster. **Do not attempt to build the C++ runtime or the SWIG
`drava` module on a normal machine; it will fail.**

Verify changes accordingly:
- **Locally (any machine):** `python -m py_compile` changed Python; extract and
  unit-test pure Python functions; `grep` audits; JSON round-trip tests. Do NOT
  claim runtime behavior is verified from a local machine.
- **JLSE only:** CMake build, `ctest`, running any `examples/*/app.py`, energy
  counters, transport connect paths. State clearly when something needs JLSE.

Never report a C++/runtime change as "verified" or "working" without a JLSE
build+run. Say "static-checked; needs JLSE build to verify."

---

## 2. Runtime conventions (do not regress these)

- **EOS is runtime-owned.** The runtime strips the `DRAVA_EOS:` marker before the
  app callback, tracks completion with atomics, and forwards/finalizes exactly
  once. App callbacks MUST NOT parse `DRAVA_EOS:` themselves — use the
  `on_end_of_stream` hook. Publishers still emit the marker (they are the source).
- **Callbacks are stateless.** `drava.run(func[, on_end_of_stream])` handles
  init/register/listen/deinit. `func` may be `func(frames)` or
  `func(frames, base_index)`; `base_index` is the runtime-assigned global index
  of the first frame in the batch. No app-side lock needed at any thread count.
- **Metrics go to files, not stdout.** The runtime appends one JSON object per
  snapshot to `DRAVA_METRICS_FILE` / `metrics.output_path`. Publishers write a
  single JSON object to `DRAVA_PUBLISHER_METRICS_FILE`. Consumers filter by
  `stage`/`reason` and **ignore unknown keys** (forward-compat). Do NOT
  reintroduce console/log scraping for metrics. Human-readable log lines
  (`[drava-metrics]`, `Done:`) are kept but must not be load-bearing.
- **Energy is optional.** GPU energy needs an NVML build (`DRAVA_HAS_NVML`, set
  `NVML_ROOT`/`CUDA_HOME`). Without it, CPU (RAPL) energy still works on Linux
  and GPU fields are simply omitted. Never hard-require NVML.
- **`pipeline.yaml` is authoritative for the runtime.** Optional deps
  (NATS/NVML) follow the CMake auto-detect pattern (`*_ROOT` → `DRAVA_HAS_*`).

Known wart (not yet fixed): the README documents env vars
(`DRAVA_TRANSPORT`, `DRAVA_THREADS`) that the runtime does **not** read; config
precedence is inconsistent (runtime→YAML wins, publishers→env wins). Don't trust
the README config section until this is fixed.

---

## 3. Code layout

- `src/*.cc` — runtime: `drava.cc` (lifecycle), `drava_internal.cc` (config,
  dispatch, EOS, metrics), `transport_socket.cc`, `transport_js.cc` (NATS),
  `energy.cc` (NVML+RAPL).
- `include/drava/drava.h`, `api/c/include/drava/drava_c.h` — C++/C API.
- `api/python/drava.i` (+ `drava_routine_wrap.c`) — SWIG binding; `drava.run` and
  helpers are here.
- `examples/<name>/` — `app.py` (stage callback), `publisher_*.py` (data source),
  `benchmark*.py` (orchestrator), `pipeline.yaml`, `config.py`.
- `tests/` — Check-based C tests + Bats integration; `experiments/` — paper runs.

Heavy Python duplication exists across `examples/*/benchmark*.py` and
`publisher_util.py` — prefer a shared module over copy-paste.

---

## 4. House rules

- Match surrounding style; a `.clang-format` exists at root (not yet CI-enforced).
- Keep changes minimal and focused; do not commit or push unless the user asks.
  If asked, branch first (current work branch: `feature/agentic`).
- Commit messages: one short line, `type(scope): what changed`, e.g.
  `feat(common): add pipeline lint`. No body unless it is really needed.
- Write like a person, not an AI:
  - Docs: short and direct. Say what it does and how to use it. No filler,
    no repeating the same point, no long intros.
  - Code comments: almost none. Comment only *why* something non-obvious is
    done. Docstrings are one line unless the API needs more.
- When adding a metric/config field, follow the existing optional-and-ignored
  convention so old readers keep working.
- Do not add plans, status/logbook files, roadmaps, or funding timelines to this
  repo. They are kept outside it.

## 5. Filesystem scope (hard rule)

- Work **only inside the project directory** (this repo). Do not read, write, or
  create files anywhere else — no `$HOME`, no system temp dirs like
  `/var/folders/...`, no sibling projects. `/tmp` is a last resort only, and
  only when something truly cannot live in the tree; clean it up immediately.
- Keep all scratch/test artifacts inside the repo: put throwaway virtualenvs,
  generated output, and fixtures under a git-ignored dir in the tree (e.g.
  `.venv/`, `build*/`, `.scratch/`), never outside it.
- Do not run interpreters, tools, or commands that read/write paths outside the
  repo. If a task seems to require it, ask first.
