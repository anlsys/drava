# drava_common tests

Pure-Python unit tests for the shared example library and the `drava-pipeline`
CLI. They do **not** require the built `drava` runtime, NATS, or JLSE — they run
on any machine with Python (PyYAML optional; a fallback parser is used without
it). This makes them the fast first check before a JLSE build/run. Run them on
your machine or a compute node, not a login node (`bench` refuses login nodes).

## Run

```shell
# All modules at once (no pytest needed):
python examples/common/tests/run_tests.py

# Or a single module standalone:
python examples/common/tests/test_config.py
python examples/common/tests/test_publisher.py
python examples/common/tests/test_cli.py

# Or under pytest, if installed:
python -m pytest examples/common/tests -q
```

## What each module covers

| Module | Covers |
|---|---|
| `test_config.py` | `pipeline.yaml` reader + wiring validator: field parsing, broken-wiring rejection, duplicate/missing stages, terminal `forward_eos` warning, missing file. |
| `test_schema.py` | `validate` against `schema/pipeline.schema.json`: errors point at the key, typo suggestions, repo configs pass, and every key the C++ runtime reads is in the schema. |
| `test_lint.py` | `lint` rules D001–D007 on small generated apps, no false positives on guarded code, no new errors in the repo examples. |
| `test_sink_oracle.py` | `Sink` gives the same result in order, shuffled, duplicated, and from several threads; `oracle` modes and CLI. |
| `test_bench.py` | `bench` helpers: `--set` paths, run-config YAML, nats.conf rewrite, EOS record parsing, `result.json` fields and per-link loss check, ssh plans (node hop, remote tune), login-node refusal, teardown. One test runs a fake pipeline (plain Python scripts, no nats-server) through `run_bench`, including a retried startup crash. |
| `test_ledger.py` | Run ledger and budget (`bench --budget`, `$DRAVA_BUDGET` in `bench` and `tune`), and `status` (check order, skipped and stale warnings). Uses a fake `run_bench`. |
| `test_tune.py` | `tune` space file, grid/random policies, search loop with a fake runner (best config, failures, best-so-far trace, output files, run dirs under the out dir). ytopt itself is only checked where it is installed. |
| `test_nodes.py` | Stages on other nodes, with ssh replaced by a local shell: placement, NATS url, clock offset, metrics streaming, teardown, a fake two-node `run_bench`. Latency: the split adds up, clock offsets are removed, `Sink` trace. |
| `test_publisher.py` | Shared publish loop: frame count + EOS marker, metrics-file output, retry on a real NATS `APIError` (skipped if `nats-py` absent), socket wire format `[len][bytes]`. |
| `test_cli.py` | Launcher logic: per-stage command resolution (stage2 → `app_stage2.py`, resolved against the stage workdir), `new-app` scaffolder (single/multi-stage, refuses non-empty dir), `validate` accept/reject. |
| `test_examples_import.py` | Smoke-imports the example publishers with heavy deps stubbed; asserts each example's `load_publish_config` return arity matches how the publishers unpack it (guards against integration drift like the TomoGAN 2-tuple bug). |
| `test_reconstruction_accuracy.py` | Confirms reconstruction correctness under the refactored multi-threaded runtime: PtychoNN wire round-trip, and PtychoNN/TomoGAN output is identical whether batches arrive in order, shuffled, or concurrently from 8 threads (order independence via runtime-assigned `base_index`). Needs numpy. |

## Notes

- `run_tests.py` isolates modules: stub modules a test installs into
  `sys.modules` (e.g. the fake `numpy` in `test_examples_import.py`) are
  removed or restored before the next module runs.

- Scratch files are written under the repo's git-ignored `.scratch/` directory,
  never system temp (see the repo `AGENTS.md` filesystem rule).
- The retry test needs `nats-py` to exercise the real `APIError` branch; without
  it, that single test prints a skip line and still passes.
- These tests exercise everything except behavior that requires the C++ runtime
  (`drava.run`, transport connect, energy counters) — verify those on JLSE.
