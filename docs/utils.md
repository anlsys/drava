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
ends when every stage has written its EOS metrics record; `--timeout` (default
`benchmark.app_timeout_s`) counts from the publisher's exit. Output goes to
`APP/drava_runs/<stamp>/`: logs, metrics, `outputs/` (if the app uses `Sink`),
and `result.json`. Exit code is 0 only if the run finished and lost no frames:
the first stage got every published frame, and each stage got every message
the stage before it sent (`links` in `result.json`).

If a stage dies during startup (xkrt sometimes aborts with
`free(): invalid size`), bench retries up to 3 times. The crashed attempts are
kept in `startup_crash_N/` and counted in `startup_retries`.

To run on another machine, give an ssh host from your ssh config. On a cluster,
hold a compute node with a batch job and add `--remote-node`; the command then
hops from the login node to that node:

```shell
./drava-pipeline bench examples/ptychonn --executor ssh:jlse --remote-node gpu06 \
    --remote-setup '~/drava_env.sh'
```

This copies the app and `examples/common` into the remote checkout (through the
login node, so the home directory must be shared), runs `bench` there, and
copies the run dir back. The remote checkout must already be built. C++ changes
are not copied, so rebuild there yourself. `--remote-setup` is sourced first
and should load modules and the venv and put `nats-server` on `PATH`.
`--no-sync` skips the copy if you keep the remote checkout up to date with git.

With `DRAVA_REMOTE_ONLY=1`, bench and tune refuse to run on this machine. Agent
sessions set it, so a forgotten `--executor` can't start a pipeline here.

bench never runs on a login node (a host with `login` in its name). With plain
`ssh:HOST` it checks the host first and refuses if it is one.

### Stages on several nodes

Give a stage a `node:`, in `pipeline.yaml` or with `--set`. It is a host name or
an index into `--nodes`:

```shell
./drava-pipeline bench examples/ptychonn --executor ssh:jlse --remote-node gpu06 \
    --remote-setup '~/drava_env.sh' --nodes gpu06,gpu07 --set stages.stage2.node=1
```

bench, `nats-server` and the publisher run on one node (the `--remote-node`, so
list it first). Stages without a `node` run there too; the others are started
over ssh from it and stopped with it. That needs passwordless ssh between the
nodes, a shared home directory, and port 4222 open between them. A loopback
`nats_url` is replaced with the bench node's host name; to use another network
interface, set `transport.nats_url` yourself. `nodes` in `result.json` says
where each stage ran.

### Latency

If the app records a trace (PtychoNN and TomoGAN do), `latency` in
`result.json` splits each frame's latency, from publish to the last stage being
done with it:

- `compute_ms`: inside the stages' callbacks, including waiting for the GPU there
- `transport_ms`: what the hops take on an idle link. Right after the run, bench
  times NATS round trips of the run's message sizes from each node
- `queuing_ms`: the rest, e.g. waiting in the stream or for a batch to fill

The means add up to the mean of `total_ms`. Each node stamps with its own clock.
bench measures the offsets before and after the run (`clock`: offset, largest
possible error, drift) and removes them. `backwards` counts hops that still end
before they start; it should be 0. Time spent in the end-of-stream hook is not
part of any frame's latency.

To record a trace, stamp each frame with `pack_frame` right before publishing,
pass `publish_times(frames)` and the stage's start and end times along with the
results, and call `Sink.put_trace` in the last stage. See
`examples/ptychonn/app.py` and `app_stage2.py`.

### Checking the output

`--oracle REF` compares the run's outputs with a reference made by the app's
`reference.py` (see [checking-apps.md](checking-apps.md#oracle)), using the
`oracle:` block in the app's `task.yaml`. The report goes into `result.json`
and pass/fail into the ledger. A mismatch fails the run. `REF` is relative to
the app dir on the machine that runs the pipeline.

Writing the per-frame outputs is part of the last stage's finish, so it counts
in `e2e_s` (`outputs.write_s` says how long it took). Without `--oracle` only
whole-stream results and the manifest are written, so time runs without it.
With `ssh:HOST`, `outputs.npz` stays on the remote machine.

### Ledger and budget

Every run, including each `tune` run, adds one line to the ledger,
`APP/drava_runs/ledger.jsonl` (or `--ledger PATH`, or `$DRAVA_LEDGER`): status,
`loss_free`, `e2e_s`, settings, host, run dir. With `--budget N` (or
`$DRAVA_BUDGET`), bench refuses to run once the ledger holds N runs and exits
with code 3. Failed runs count. This holds an agent's search to the same number
of runs as ytopt; use a fresh ledger per search. Runs that share a ledger wait for
each other, so parallel calls do not overlap on the node.

## `status`

```shell
./drava-pipeline status examples/ptychonn
```

Shows the checks in order: `validate` and `lint` (run now), `bench` and
`oracle` (the app's last run in the ledger). It warns when a later check ran
while an earlier one failed, and when the app changed since the last run.
`--json` gives the same as JSON. Exit code is 0 only when all four pass.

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

`grid` spreads its runs evenly over the space, so each value of a knob is used
about equally often; `--seed` moves its starting point. ytopt can begin from
configurations you choose, which count toward `--initial-points`:

```yaml
start:
  - {stages.stage1.runtime.threads: 8, env.DRAVA_INFER_BATCH: 512, fetch_timeout_ms: 200}
```

`examples/ptychonn/tune_space.yaml` is the paper's 7-knob space;
`tune_space_nodes.yaml` adds the node of each stage (pass `--nodes`). Results go to
`APP/drava_tune/<stamp>_<policy>/` (or `--out-dir`): `evals.csv` (every run,
with best-so-far), `summary.json` (best config, search wall time), and one run
dir per run under `runs/`. All `bench` flags work here too. With
`--executor ssh:HOST [--remote-node NODE]` the whole search runs on the remote
node, its out dir is copied back, and its runs are added to the local ledger.
`--budget` never goes past `$DRAVA_BUDGET` runs in the ledger. ytopt needs
`ytopt` and `ConfigSpace` where the search runs; `random` and `grid` need
nothing.

## Agent sessions

`skills/drava-config` and `skills/drava-tune` tell a coding agent how the
settings work and how to run a search. `experiments/agentic/run_task.py` runs
one headless [opencode](https://opencode.ai) session on a clean copy of an app
and saves the transcript, tokens, cost, wall time and ledger:

```shell
python experiments/agentic/run_task.py --model anthropic/claude-opus-5-5 \
    --mode llm --budget 64 --out OUT --bench-args "--executor ssh:jlse ..."
```

`experiments/agentic/compare_policies.py DIR` plots the best result so far per
policy and writes a table. `DIR` holds one folder per search, named like
`ytopt_s1` or `llm_s1`.

`skills/drava-convert` and `skills/drava-verify` tell an agent how to port a plain
inference script and how to check the port. `experiments/agentic/convert_task.py`
runs one such session from a script in `experiments/agentic/originals/`, with our
port and the git history left out of the copy. It then grades the port: validate,
lint, the oracle on two frame counts, and three timed runs next to our port. A
port that fails gets the grader's message once as a hint. `convert_task.py --help`
lists the flags.

`experiments/agentic/compare_ports.py DIR --out OUT` writes the table, the figure
and a list of tool calls that name something outside the session folder.

## Tests

Pure-Python tests for the shared library and this CLI run anywhere (no runtime
build needed):

```shell
python examples/common/tests/run_tests.py
```

See [examples/common/tests/README.md](../examples/common/tests/README.md) for
what each module covers.
