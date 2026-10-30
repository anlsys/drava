# Developer utilities

## `drava-pipeline`

`drava-pipeline` is an optional convenience CLI (implemented in
[examples/common](../examples/common)) for working with pipelines during
development. It is **not** required to run apps or reproduce the paper
experiments — those use the manual flow (see
[docs/examples.md](examples.md)) and the example benchmark drivers.

It can:

- **validate** a `pipeline.yaml` against `schema/pipeline.schema.json` and
  check stage wiring (`--json` for a machine-readable report; `schema` prints
  the schema);
- **lint** an app and compare its output to a reference with **oracle**
  (see [Checking an app](checking-apps.md));
- **scaffold** a new app (`pipeline.yaml` + `app.py`, plus `app_stageN.py` for
  extra stages);
- **run** a pipeline: launch every stage with the correct `DRAVA_STAGE_NAME`
  wired automatically (downstream stages first), optionally starting NATS and
  the publisher.

Run the `drava-pipeline` script at the repo root; it self-bootstraps, so no
`pip install` and no `PYTHONPATH` are needed:

```shell
# Validate stage wiring (egress of stage N must match ingress of stage N+1):
./drava-pipeline validate examples/ptychonn/pipeline.yaml

# Scaffold a new app + pipeline.yaml:
./drava-pipeline new-app myapp --stages 2

# Launch all stages plus the publisher, managing NATS automatically:
./drava-pipeline run examples/ptychonn/pipeline.yaml \
    --start-nats \
    --publisher "python publisher_jetstream.py"
```

It can also run as a module without installing (note the `PYTHONPATH`):

```shell
PYTHONPATH=examples/common python -m drava_common.cli validate examples/ptychonn/pipeline.yaml
```

### `run` behavior

- Sets `DRAVA_STAGE_CONFIG` and `DRAVA_STAGE_NAME` per stage — the only two env
  vars the runtime reads for stage identity — so they are never hand-exported.
- Refuses to launch if the config fails validation (e.g. stage1's egress
  stream/subject doesn't match stage2's ingress).
- For the NATS transport, verifies a server is reachable before launching stages
  (they abort on connect failure) and prints a clear message if not.
  `--start-nats` starts `nats-server -js` and stops it on exit; customize with
  `--nats-command` / `--nats-config`.
- If any stage exits abnormally, the whole pipeline is torn down and the
  non-zero exit code is returned.

### Flags

| Flag | Applies to | Purpose |
|---|---|---|
| `--publisher "CMD"` | `run` | Launch a data-source command after stages are up |
| `--start-nats` | `run` | Start/stop a local `nats-server -js` for the NATS transport |
| `--nats-command` | `run` | nats-server executable (default `nats-server`) |
| `--nats-config` | `run` | nats-server config file (else `-js -p PORT`) |
| `--app-cmd STAGE=CMD` | `run` | Override the command used to launch a stage |
| `--workdir DIR` | `run` | Directory to launch stage commands in (default: config's dir) |
| `--dir DIR` | `new-app` | Target directory (default `examples/NAME`) |
| `--stages N` | `new-app` | Number of stages to scaffold |

## `bench`

Runs a pipeline once and writes `result.json` (status, frames, loss-free,
end-to-end time, per-stage metrics, output manifest). NATS transport only for
now.

```shell
./drava-pipeline bench examples/ptychonn
./drava-pipeline bench examples/ptychonn --set stages.stage1.runtime.callback_batch=512
```

It starts its own `nats-server` (store under the run dir), starts the stages
downstream first, waits for `JetStream ready`, then runs the publisher. The run
ends when every stage has written its EOS metrics record. Output goes to
`APP/drava_runs/<stamp>/`: logs, metrics, `outputs/` (if the app uses `Sink`),
and `result.json`. Exit code is 0 only if the run finished and lost no frames.

To run on another machine, give an ssh host from your ssh config:

```shell
./drava-pipeline bench examples/ptychonn --executor ssh:jlse \
    --remote-repo ~/drava --remote-setup ~/drava_env.sh
```

This copies the app and `examples/common` into the remote checkout, runs
`bench` there, and copies the run dir back. The remote checkout must already be
built. C++ changes are not copied, so rebuild there yourself.
`--remote-setup` is sourced first and should load modules and the venv.
`--no-sync` skips the copy if you keep the remote checkout up to date with git.

## `tune`

Searches pipeline settings, one `bench` run per configuration. `ytopt`
(Bayesian optimization, as in the paper) is the default; `random` and `grid`
are baselines at the same budget.

```shell
./drava-pipeline tune examples/ptychonn --space examples/ptychonn/tune_space.yaml --budget 64
./drava-pipeline tune examples/ptychonn --space examples/ptychonn/tune_space.yaml --budget 64 --policy random
```

The space file lists what to search and what to optimize:

```yaml
objective: e2e_s            # any field in result.json, e.g. metrics.stage2.stage_total_fps
goal: min
params:
  stages.stage1.runtime.threads: [4, 8, 12, 16]
  env.DRAVA_INFER_BATCH: [128, 256, 512, 1024]     # app env var
  fetch_timeout_ms:                                # one knob, several keys
    set: [stages.stage1.ingress.fetch_timeout_ms, stages.stage2.ingress.fetch_timeout_ms]
    values: [100, 200, 500]
```

`examples/ptychonn/tune_space.yaml` is the paper's 7-knob space. Results go to
`APP/drava_tune/<stamp>_<policy>/`: `evals.csv` (every run, with best-so-far),
`summary.json` (best config, search wall time), and one `drava_runs/` dir per
run. All `bench` flags work here too, including `--executor ssh:HOST`. ytopt
needs `ytopt` and `ConfigSpace` installed; `random` and `grid` need nothing.

## Tests

Pure-Python tests for the shared library and this CLI run anywhere (no runtime
build needed):

```shell
python examples/common/tests/run_tests.py
```

See [examples/common/tests/README.md](../examples/common/tests/README.md) for
what each module covers.
