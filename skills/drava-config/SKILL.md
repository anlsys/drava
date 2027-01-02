---
name: drava-config
description: What the settings in a Drava pipeline.yaml do and how to change them for one run. Use before choosing or changing pipeline settings.
---

# Drava settings

A pipeline is a publisher and a chain of stages. Each stage fetches messages from
a NATS stream, groups them into batches, and calls the app's callback on each batch.

## Change a setting for one run

Do not edit `pipeline.yaml` to try something. Pass it to `bench`:

- `--set KEY=VALUE` for anything in `pipeline.yaml`, e.g.
  `--set stages.stage1.runtime.threads=8`
- `--env NAME=VALUE` for the app's environment variables

## What the settings do

| Setting | Effect |
|---|---|
| `publisher.rate_hz` | Frames sent per second. 0 means as fast as possible |
| `stages.S.runtime.threads` | Threads of the stage. One runs the fetch loop, so use 2 or more; 1 hangs with `callback_serialize: false` |
| `stages.S.runtime.callback_batch` | Messages per callback. A batch is dispatched when it is full or at the end of the stream |
| `stages.S.ingress.fetch_batch` | Messages asked for per fetch. Keep `fetch_batch` x message size under 64 MB or messages are lost |
| `stages.S.ingress.fetch_timeout_ms` | How long one fetch waits for messages |
| `stages.S.node` | Where the stage runs: a host name or an index into `--nodes` |

Stages can count different things: one message into the last stage may hold many
frames. Read the app's code to see what a batch means and which environment
variables it reads (`config.py`).

## Check

`./drava-pipeline validate APP/pipeline.yaml` checks the file. `bench` checks the
settings again and fails the run if frames are lost.
