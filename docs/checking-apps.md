# Checking an app

Three checks you can run on your laptop, without building or running Drava:

```shell
./drava-pipeline validate examples/ptychonn/pipeline.yaml   # is the config right?
./drava-pipeline lint examples/ptychonn                     # known bug patterns
./drava-pipeline oracle out/ ref/ --mode allclose --rtol 1e-4  # same result as the original code?
```

Each one exits non-zero on failure and takes `--json` for scripts.

## validate

Checks `pipeline.yaml` against `schema/pipeline.schema.json` and checks that
each stage's egress matches the next stage's ingress. Errors point at the
exact key:

```
INVALID: error: /stages/0/runtime/threads: expected integer, got string (hint: e.g. 4)
    warning: /stages/0/runtime/callbak_batch: unknown key (hint: did you mean 'callback_batch'?)
```

`./drava-pipeline schema` prints the schema.

## lint

Reads the stage files (`app.py`, `app_stageN.py`, and local modules they
import) and flags mistakes we have already made in real ports:

| Rule | Catches |
|---|---|
| D001 | app code touching the `DRAVA_EOS` marker (the runtime owns EOS) |
| D002 | `base_index` used as a position, e.g. `start=base_index + i` |
| D003 | `+=` or `.append` on shared state with no seen-mask (double counts on redelivery) |
| D004 | `publish_py` return code ignored |
| D005 | last stage has no `on_end_of_stream` hook (warning) |
| D006 | runtime knobs set in code instead of `pipeline.yaml` |
| D007 | parsing `[drava-metrics]` log lines instead of the metrics file |

To silence a line, add `# drava-lint: ignore D003`.

## oracle

Compares the pipeline's output with output from the original (non-Drava)
code. For that, the last stage has to save its result. `Sink` does this. It
stores results by frame index, so frame order and duplicate deliveries don't
matter:

```python
import drava
from drava_common.frame import unpack_frames
from drava_common.sink import Sink

sink = Sink()   # writes to $DRAVA_OUTPUT_DIR on close

def func(frames, base_index):
    indices, x = unpack_frames(frames, (64, 64, 1))   # frame index comes from the payload
    sink.put_indexed(indices, {"amp": model.predict(x)})

def finalize(expected_frames):
    sink.put_result("stitched", stitch(sink.arrays(expected_frames)["amp"]))
    sink.close(expected_frames)            # outputs.npz + manifest.json

drava.run(func, on_end_of_stream=finalize)
```

The publisher puts the index there with `pack_frame(i, raw)`, a 16-byte
header (index and publish time) in front of the raw bytes.

`manifest.json` records frames expected, received, missing, and duplicated.

Save the reference the same way: run the original code on the same frames
and write it with a `Sink` (or `np.savez`). Then:

```shell
./drava-pipeline oracle $DRAVA_OUTPUT_DIR ref/ --mode allclose --rtol 1e-4 --atol 1e-5
```

Modes: `exact`, `allclose`, `psnr` (`--threshold` in dB), `accuracy`
(`--threshold` as a fraction). Settings can also come from a `task.yaml`
with an `oracle:` block (`--task task.yaml`).

To check a run as part of `bench`, keep the script that makes the reference in
the app (`reference.py`) and the settings in the app's `task.yaml`:

```shell
cd examples/ptychonn && python reference.py drava_refs/real3600 --num-frames 3600 && cd ../..
./drava-pipeline bench examples/ptychonn --oracle drava_refs/real3600 \
    --set publisher.synthetic=false --set publisher.num_frames=3600
```

`env:` in the `oracle:` block is set for graded runs only. PtychoNN uses it to
turn off XLA's kernel autotuning, which otherwise changes the output a little
from run to run; its `reference.py` does the same.

The reference and the run must use the same frames. See [utils.md](utils.md#bench).

## status

`./drava-pipeline status examples/ptychonn` shows which checks pass, in the
order to run them: validate, lint, bench, oracle. See [utils.md](utils.md#status).
