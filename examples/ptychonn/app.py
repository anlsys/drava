import os
import sys

import drava
import numpy as np
import tensorflow as tf
from keras.models import load_model

from config import (
    DATA_DIR,
    DRAVA_INFER_BATCH,
    PATCH_SIDE,
    STAGE1_JOB_ID,
    WT_DIR,
)
from pipeline_schema import encode_stage1_prediction

# Make the shared examples/common package importable without installation.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))

from drava_common.config import load_pipeline_config  # noqa: E402
from drava_common.frame import publish_times, unpack_frames  # noqa: E402
from drava_common.latency import now  # noqa: E402


def configure_gpu_memory_growth() -> None:
    gpus = tf.config.experimental.list_physical_devices("GPU")
    drava.log(drava.DRAVA_VERBOSE_INFO, f"Visible GPUs: {len(gpus)}, {gpus}")
    if gpus:
        try:
            for gpu in gpus:
                tf.config.experimental.set_memory_growth(gpu, True)
        except RuntimeError as exc:
            drava.log(drava.DRAVA_VERBOSE_ERROR, f"Error in configuring gpu: {exc}")


configure_gpu_memory_growth()
drava.log(drava.DRAVA_VERBOSE_INFO, f"Built with CUDA: {tf.test.is_built_with_cuda()}")

min_epoch = int(np.load(f"{WT_DIR}/min_epoch.npy"))
MODEL_PATH = f"{WT_DIR}/weights.{min_epoch:02d}.hdf5"
model = load_model(MODEL_PATH)
drava.log(drava.DRAVA_VERBOSE_INFO, f"Loaded model: {MODEL_PATH}")
drava.log(drava.DRAVA_VERBOSE_INFO, f"Using model assets dir: {DATA_DIR}")

FRAME_DTYPE = np.float32
FRAME_SHAPE = (PATCH_SIDE, PATCH_SIDE, 1)
PUBLISH_CHUNK = 16
MODEL_BATCH = DRAVA_INFER_BATCH or load_pipeline_config().stage("stage1").callback_batch or 256


def warmup_model(runs: int = 2, batch_size: int = MODEL_BATCH) -> None:
    dummy = np.zeros((batch_size, PATCH_SIDE, PATCH_SIDE, 1), dtype=FRAME_DTYPE)
    for _ in range(runs):
        model.predict(dummy, batch_size=batch_size, verbose=0)
    drava.log(drava.DRAVA_VERBOSE_INFO, f"Warmup done: runs={runs}, batch={batch_size}")


def func(frames, base_index) -> None:
    """Infer on a batch of raw diffraction patches and publish predictions.

    The runtime strips the EOS marker and forwards it downstream automatically
    (egress.forward_eos in pipeline.yaml). Each payload carries its frame index.
    """
    t_start = now()
    n = len(frames)
    published = publish_times(frames).tolist()
    indices, tensor = unpack_frames(frames, FRAME_SHAPE, FRAME_DTYPE)
    # A new batch shape makes the model compile during the stream.
    if n % MODEL_BATCH:
        pad = np.zeros((-n % MODEL_BATCH, *FRAME_SHAPE), dtype=FRAME_DTYPE)
        tensor = np.concatenate([tensor, pad])
    pred_amp, pred_phi = model.predict(tensor, batch_size=MODEL_BATCH, verbose=0)
    pred_amp_3d = pred_amp[:n, ..., 0]
    pred_phi_3d = pred_phi[:n, ..., 0]

    for off in range(0, n, PUBLISH_CHUNK):
        end = min(off + PUBLISH_CHUNK, n)
        payload = encode_stage1_prediction(
            job_id=STAGE1_JOB_ID,
            start=int(indices[off:end].min()),
            end=int(indices[off:end].max()) + 1,
            n_total=0,
            pred_amp=pred_amp_3d[off:end],
            pred_phi=pred_phi_3d[off:end],
            indices=indices[off:end],
            trace={"pub": published[off:end], "hops": [["stage1", t_start, now()]]},
        )
        rc = drava.publish_py(payload)
        if rc != drava.DRAVA_SUCCESS:
            raise RuntimeError(f"drava.publish_py() failed with rc={rc}")


warmup_model()
drava.run(func)
