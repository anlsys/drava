import os
import sys
from pathlib import Path

import drava
import h5py
import numpy as np
import tensorflow as tf

from config import (
    DATASET_PATH,
    DRAVA_INFER_BATCH,
    FRAME_HEIGHT,
    FRAME_WIDTH,
    MODEL_PATH,
    OUTPUT_PATH,
    PNG_DIR,
    SAVE_OUTPUT,
    TEST_INPUT_KEY,
    TEST_TARGET_KEY,
    save2img,
)

# Make the shared examples/common package importable without installation.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))

from drava_common.frame import publish_times, unpack_frames  # noqa: E402
from drava_common.latency import now  # noqa: E402
from drava_common.sink import Sink  # noqa: E402


def configure_gpu_memory_growth() -> None:
    gpus = tf.config.experimental.list_physical_devices("GPU")
    drava.log(drava.DRAVA_VERBOSE_INFO, f"Visible GPUs: {len(gpus)}, {gpus}")
    if gpus:
        try:
            for gpu in gpus:
                tf.config.experimental.set_memory_growth(gpu, True)
        except RuntimeError as exc:
            drava.log(drava.DRAVA_VERBOSE_ERROR, f"Error in configuring gpu: {exc}")


def load_model_or_raise():
    if not MODEL_PATH:
        raise RuntimeError(
            "Set DRAVA_TOMOGAN_MODEL_PATH (or TOMOGAN_MODEL_PATH) to a saved TomoGAN generator model."
        )
    model_path = Path(MODEL_PATH)
    if not model_path.exists():
        raise RuntimeError(f"TomoGAN model path does not exist: {model_path}")
    model = tf.keras.models.load_model(model_path, compile=False)
    drava.log(drava.DRAVA_VERBOSE_INFO, f"Loaded model: {model_path}")
    return model


def warmup_model(model, runs: int = 2, batch_size: int = DRAVA_INFER_BATCH) -> None:
    dummy = np.zeros((batch_size, FRAME_HEIGHT, FRAME_WIDTH, 1), dtype=np.float32)
    for _ in range(runs):
        model.predict(dummy, verbose=0)
    drava.log(
        drava.DRAVA_VERBOSE_INFO,
        f"Warmup done: runs={runs}, batch={batch_size}, frame=({FRAME_HEIGHT}, {FRAME_WIDTH})",
    )


def load_ground_truth(n_expected: int):
    if not DATASET_PATH.exists():
        drava.log(drava.DRAVA_VERBOSE_INFO, f"Dataset not found, skipping GT load: {DATASET_PATH}")
        return None
    with h5py.File(DATASET_PATH, "r") as h5fd:
        if TEST_TARGET_KEY not in h5fd:
            drava.log(
                drava.DRAVA_VERBOSE_INFO,
                f"Dataset key {TEST_TARGET_KEY!r} not found, skipping GT load",
            )
            return None
        gt = h5fd[TEST_TARGET_KEY][:]
    if gt.ndim != 3:
        drava.log(
            drava.DRAVA_VERBOSE_INFO,
            f"Ground-truth dataset has unexpected shape {gt.shape}, skipping GT metrics",
        )
        return None
    return gt[:n_expected].astype(np.float32)


def write_output(noisy, denoised) -> None:
    gt = load_ground_truth(noisy.shape[0])
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(OUTPUT_PATH, "w") as h5fd:
        h5fd.create_dataset("ns", data=noisy, dtype=np.float32)
        h5fd.create_dataset("dn", data=denoised, dtype=np.float32)
        if gt is not None:
            h5fd.create_dataset("gt", data=gt, dtype=np.float32)

    saved_paths = [str(OUTPUT_PATH)]
    if noisy.shape[0] > 0:
        save_idx = noisy.shape[0] - 1
        PNG_DIR.mkdir(parents=True, exist_ok=True)
        ns_png = PNG_DIR / "ns.png"
        dn_png = PNG_DIR / "it00500.png"
        save2img(noisy[save_idx], ns_png)
        save2img(denoised[save_idx], dn_png)
        saved_paths.extend([str(ns_png), str(dn_png)])
        if gt is not None and gt.shape[0] > 0:
            gt_png = PNG_DIR / "gt.png"
            err_png = PNG_DIR / "abs_err_dn_vs_gt.png"
            save2img(gt[save_idx], gt_png)
            save2img(np.abs(denoised[save_idx] - gt[save_idx]), err_png)
            saved_paths.extend([str(gt_png), str(err_png)])

    if gt is not None and gt.shape == denoised.shape:
        mse_noisy = float(np.mean((noisy - gt) ** 2))
        mse_denoised = float(np.mean((denoised - gt) ** 2))
        drava.log(
            drava.DRAVA_VERBOSE_INFO,
            f"Wrote {OUTPUT_PATH} with {denoised.shape[0]} frames; "
            f"MSE noisy={mse_noisy:.6f}, denoised={mse_denoised:.6f}; "
            f"saved_files={saved_paths}",
        )
    else:
        drava.log(
            drava.DRAVA_VERBOSE_INFO,
            f"Wrote {OUTPUT_PATH} with {denoised.shape[0]} frames; saved_files={saved_paths}",
        )


configure_gpu_memory_growth()
drava.log(drava.DRAVA_VERBOSE_INFO, f"Built with CUDA: {tf.test.is_built_with_cuda()}")
MODEL = load_model_or_raise()
warmup_model(MODEL)

SINK = Sink()


def func(frames, base_index) -> None:
    if not frames:
        return
    t_start = now()
    indices, tensor = unpack_frames(frames, (FRAME_HEIGHT, FRAME_WIDTH, 1))
    pred = MODEL.predict(tensor, verbose=0).astype(np.float32)
    if pred.ndim != 4 or pred.shape[-1] != 1:
        raise RuntimeError(f"unexpected model output shape: {pred.shape}")

    # Frames are 4 MB each: keep only what will be written. The sink counts
    # the indices either way.
    keep = {}
    if SAVE_OUTPUT or SINK.save_arrays:
        keep["dn"] = pred[..., 0]
    if SAVE_OUTPUT:
        keep["ns"] = tensor[..., 0]
    SINK.put_indexed(indices, keep)
    SINK.put_trace(indices, publish_times(frames), [["stage1", t_start, now()]])


def finalize(expected_frames) -> None:
    """Runtime end-of-stream hook: write output once the stream drains."""
    manifest = SINK.close(expected_frames)
    if not manifest["complete"]:
        raise RuntimeError(
            f"received {manifest['frames_received']} frames but EOS declared {expected_frames}"
        )
    if SAVE_OUTPUT:
        arrays = SINK.arrays(manifest["frames_expected"])
        write_output(arrays["ns"], arrays["dn"])
    else:
        drava.log(
            drava.DRAVA_VERBOSE_INFO,
            f"Benchmark finalize without output: processed_frames={manifest['frames_received']}",
        )


drava.run(func, on_end_of_stream=finalize)
