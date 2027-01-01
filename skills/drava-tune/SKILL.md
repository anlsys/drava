---
name: drava-tune
description: Search for the best settings of a Drava pipeline within a fixed number of runs, either by picking every configuration yourself or by steering ytopt. Use when asked to tune or optimize a pipeline.
---

# Tune a pipeline

Load `drava-config` first. The task gives you the app, the space file, the budget,
the mode and the exact flags for `bench` and `tune`.

## Rules

- Every `bench` run and every run inside `tune` uses one unit of the budget,
  failed runs too. The tools refuse to go past it (exit code 3).
- Use the whole budget. Do not stop early because a result looks good.
- Only use values listed in the space file. Do not change the app, the tools or
  any other setting.
- A run counts only if its status is OK. Lost frames or a timeout make it a fail.
- Start one command at a time and wait for it. Give the shell a long timeout: a
  `bench` takes up to 3 minutes, a `tune` takes its number of runs times 30 s.
- Results repeat to within a few percent. Do not chase differences smaller than that.
- Say in one line why you chose each configuration before you run it.

Each run is one line in the file `$DRAVA_LEDGER`: `status`, `e2e_s`, `sets`, `env`,
`error`. Read it when you lose track. `./drava-pipeline status APP` shows how much
budget is left.

## Mode `llm`: you pick every configuration

1. Read the space file and the app's stages.
2. Run `bench` once per configuration. A knob with several keys under `set:` needs
   one `--set` for each key, all with the same value.
3. Use early runs to find out which knobs matter, later ones to refine the best
   region. Do not repeat a configuration unless you need to know the noise.

## Mode `llm-ytopt`: you steer, ytopt searches

1. Read the space file and the app's stages.
2. Spend at most a quarter of the budget on `bench` runs that test what you are
   unsure about.
3. Write a smaller space file in the same format. Drop values you have evidence or
   good reason against, and keep a value when unsure. Add a few configurations you
   expect to do well under `start:`; ytopt runs them first. Each one sets every knob:

   ```yaml
   start:
     - {KNOB_A: 8, KNOB_B: 512}
   ```

4. Run `tune --policy ytopt --space YOUR_FILE --budget N`, with N the runs left. You
   may split this into two searches and narrow the space again in between.

## End

End with the best configuration, its result and how many runs you used, then one
last line:

- `DONE` when the budget is used up
- `NEED HUMAN: <reason>` when something outside your control blocks you, such as a
  node that does not answer
