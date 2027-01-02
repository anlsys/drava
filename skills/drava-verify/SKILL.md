---
name: drava-verify
description: Check a Drava app in order (validate, lint, bench, oracle) and fix what fails. Use after writing or changing a Drava app, and before calling a port done.
---

# Check a Drava app

Every `bench` needs the FLAGS the task gives you; the pipeline does not run on this machine.
Run the checks in this order and do not go on while one fails:

1. `./drava-pipeline validate APP/pipeline.yaml`: the config and the wiring. Warnings
   about unknown keys are usually typos, fix them.
2. `python3 -m py_compile` on each file, then `./drava-pipeline lint APP`. Fix errors and
   warnings. Do not silence them.
3. `./drava-pipeline bench APP FLAGS --set publisher.num_frames=N`: runs the pipeline.
   Status must be OK and `loss_free` True.
4. The same with `--oracle REF`: compares the output with the original code's output. Use
   the number of frames REF was made with.
5. Speed: `bench` again without `--oracle`, with more frames and `publisher.rate_hz=0`.
   Compare `e2e_s`. See below.

`./drava-pipeline status APP` shows which checks pass and whether they are out of date.
After any change to the app, run `bench --oracle` again.

## Speed

Correct is not done when the task asks for speed. Change one thing per run and keep what helps:

1. `runtime.threads`: 4, then 8. With 2, only one callback runs at a time.
2. `callback_batch`: half and double. Keep `fetch_batch` x message size under 64 MB.
3. The model's batch size, in the code.
4. The rest of the code: new batch shapes that get compiled during the run, how the model is called, copies, work after the last frame. `stage_s` in the
   output is the time the stage was busy. If it is close to `e2e_s`, the stage is the limit,
   not the publisher.

Stop when two changes in a row gain less than 5%. Write the best settings into
`pipeline.yaml`, then run `bench --oracle` again.

## The reference

REF is a folder with `outputs.npz`, made by the original code on the same frames. If the
task gives you one, use it. If not, write `APP/reference.py`: call the original code
without Drava, save with `Sink(out_dir)` using the same names as the app, and have it run
where the data is. The tolerances are in `APP/task.yaml`; set them from how much the
original differs from itself when only its batch size changes.

Never change `task.yaml`, the reference or the tools to make a check pass, and never read
the reference in the app.

## When a check fails

Read the whole error, then the logs in the run dir that `bench` prints: `stage1.log`,
`stage2.log`, `publisher.log`, `nats.log`, `result.json`. Name the cause before you change
anything, and change one thing at a time.

| Symptom | Usual cause |
|---|---|
| `GLIBCXX_... not found` on `import drava` | another package was imported before `drava` |
| `maximum payload exceeded` | no `max_payload: 8MB` in `nats.conf` |
| `frames lost`, messages sent != received | `fetch_batch` x message size over 64 MB |
| `frames lost`, and a traceback in a stage log | the callback raised, that batch is gone |
| no EOS, timeout | a callback is stuck, `threads: 1`, or too much work after the last frame |
| a name is missing from the outputs | the app saves it under another name, or as the wrong kind: per-frame with `put_indexed`, whole-stream (`result:NAME`) with `put_result` |
| shape differs | an extra axis, or the wrong number of frames |
| first batches take seconds, `slow_operation_alarm` in the log | the warm-up used another batch shape than the stream |
| large error in every frame | preprocessing or dtype differs from the original |
| large error in some frames | results placed in the wrong order |

## End

Done means: validate, lint, bench and oracle pass for the current version of the app. Say
what you built and the last results, then end with one last line:

- `DONE` when all checks pass
- `NEED HUMAN: <reason>` when something outside your control blocks you
