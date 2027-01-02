---
name: drava-convert
description: Port an existing batch script (load data, run a model, save results) to a Drava streaming pipeline. Use when asked to convert or port an app to Drava.
---

# Port an app to Drava

Load `drava-config` for the settings and `drava-verify` for the checks. Read the
original code completely before writing anything.

## 1. Plan

Write down, in a few lines:

- **Frame**: the smallest independent input, e.g. one image. Its shape and dtype as
  the model sees them, after the original's preprocessing.
- **Per-frame outputs**: arrays with one entry per frame.
- **Whole-stream results**: anything computed from all frames together.
- **Stages**: the model goes in stage 1. Add a second stage only if there is real
  work after the model, such as combining all frames. Otherwise use one stage.

## 2. Files in `examples/APP/`

| File | What |
|---|---|
| `pipeline.yaml` | stages, wiring, settings |
| `app.py` | stage 1 |
| `app_stage2.py` | stage 2, if there is one |
| `publisher_jetstream.py` | sends the frames |
| `nats.conf` | one line, `max_payload: 8MB`. The default is 1 MB and larger messages are refused |

Stage names must be `stage1`, `stage2`. Scripts run with `examples/APP/` as the working
directory. Each file that uses `drava_common` needs this first:

```python
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))
```

## 3. Publisher

```python
import asyncio
from drava_common import connect_jetstream, load_publish_config, load_transport_config, publish_stream
from drava_common.frame import pack_frame

async def main():
    url, stream, subject = load_transport_config()
    rate_hz, synthetic, num_frames = load_publish_config()   # publisher: block of pipeline.yaml
    payloads = [f.tobytes() for f in load_frames()]          # C order, the dtype the model gets
    js = await connect_jetstream(url, stream, subject)
    await publish_stream(js, subject, lambda i: pack_frame(i, payloads[i % len(payloads)]),
                         num_frames, rate_hz=rate_hz)

asyncio.run(main())
```

Load and convert all frames before publishing. `publish_stream` sends the end-of-stream
marker; never send or parse it yourself. Take the number of frames from the config only.

## 4. Stages

```python
import drava                       # first import of the file, before numpy and the model's library
from drava_common.frame import unpack_frames

def func(frames, base_index):
    indices, x = unpack_frames(frames, FRAME_SHAPE, np.float32)   # x: (len(frames), *FRAME_SHAPE)
    y = predict(x)                                                # see below
    ...

drava.run(func)
```

- `import drava` comes before every import except `os` and `sys`. Other packages can load an
  older C++ library that Drava does not work with.
- Load the model at import time. With TensorFlow, turn on GPU memory growth first.
- Warm up before `drava.run`: run the model once on zeros **of the batch shape `func` will
  use**. Every new batch shape is compiled again, which can take 10 s for large images. The
  last batch is usually smaller, so pad it with zeros to the full size and cut the result.
- Choose the model's batch size, do not copy the original's. Keras `predict` splits its input
  into pieces of `batch_size` (32 by default), each a separate trip to the GPU. Small frames
  want large batches (hundreds), megapixel images small ones (1 to 16).
- `func` runs on several threads at once and may see a frame twice. Keep no state in it
  except a `Sink`.
- Place results by `indices`. `base_index` is not a position.
- Raise on errors. Do not catch and continue.

**To the next stage**: send several frames per message (16 is a good start), each message
well under 8 MB, with the frame indices inside:

```python
CHUNK = 16
for s in range(0, len(indices), CHUNK):
    idx, part = indices[s:s + CHUNK], y[s:s + CHUNK]
    msg = np.int64(len(idx)).tobytes() + idx.astype(np.int64).tobytes() + part.astype(np.float32).tobytes()
    rc = drava.publish_py(msg)
    if rc != drava.DRAVA_SUCCESS:
        raise RuntimeError(f"publish failed: {rc}")
```

The next stage gets these messages as its `frames` and decodes them with
`np.frombuffer`. They do not have the `pack_frame` header, so do not use
`unpack_frames` there.

**Last stage**: a `Sink` collects the outputs. Use the output names, shapes and dtypes
the original saves.

```python
from drava_common.sink import Sink
sink = Sink()                                  # $DRAVA_OUTPUT_DIR, set by bench

def func(frames, base_index):
    ...
    sink.put_indexed(indices, {"out": y})      # per-frame outputs

def finalize(expected_frames):                 # runs once, after the last frame
    arrays = sink.arrays(expected_frames)      # {"out": (expected_frames, ...)}, in frame order
    sink.put_result("total", combine(arrays["out"]))   # whole-stream results, if any
    sink.close(expected_frames)

drava.run(func, on_end_of_stream=finalize)
```

Results must work for any number of frames: derive sizes from `expected_frames`.

## 5. `pipeline.yaml`

```yaml
pipeline:
  name: APP
transport:
  type: nats
  nats_url: nats://127.0.0.1:4222
publisher:
  synthetic: false
  num_frames: 1000
  rate_hz: 0
stages:
  - name: stage1
    runtime: {threads: 4, callback_batch: 256, callback_serialize: false}
    ingress: {stream: FRAMES, subject: frames.raw, durable: app_stage1, fetch_batch: 256, fetch_timeout_ms: 200}
    egress: {stream: PREDICTIONS, subject: frames.stage1}
  - name: stage2
    runtime: {threads: 4, callback_batch: 64, callback_serialize: false}
    ingress: {stream: PREDICTIONS, subject: frames.stage1, durable: app_stage2, fetch_batch: 64, fetch_timeout_ms: 200}
    egress: {forward_eos: false}
```

- The last stage has `forward_eos: false`. Every other stage's `egress` equals the next
  stage's `ingress`.
- `fetch_batch` x message size must stay under 64 MB, or messages are lost. For 4 MB frames that is at most 15.
- Large frames need a small `callback_batch`: the whole batch goes to the model at once.

Then check the port with `drava-verify`.
