"""Run an original script and save its output as a bench --oracle reference. On a compute node.

    python make_refs.py ptychonn 3600 ~/drava_jobs/t5_refs/ptychonn

Needs drava_common on PYTHONPATH. Sets the env from the app's task.yaml, like graded runs.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from drava_common.config import load_yaml
from drava_common.sink import Sink

HERE = Path(__file__).resolve().parent
SCRIPTS = {"ptychonn": "predict.py", "tomogan": "denoise.py", "iris_knn": "classify.py"}
WHOLE_STREAM = {"stitched_amp", "stitched_phi", "counts"}

app, frames, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
task = Path(sys.argv[4]) if len(sys.argv) > 4 else HERE / app / "task.yaml"
env = {k: str(v) for k, v in (load_yaml(task).get("oracle") or {}).get("env", {}).items()}
with tempfile.TemporaryDirectory() as tmp:
    npz = f"{tmp}/out.npz"
    subprocess.run([sys.executable, str(HERE / app / SCRIPTS[app]), npz, "--num-frames", str(frames)],
                   env={**os.environ, **env}, check=True)
    saved = dict(np.load(npz))
sink = Sink(out)
sink.put(0, {k: v for k, v in saved.items() if k not in WHOLE_STREAM})
for k in WHOLE_STREAM & saved.keys():
    sink.put_result(k, saved[k])
sink.close(frames)
print(f"wrote {out}: {frames} frames, {sorted(saved)}")
