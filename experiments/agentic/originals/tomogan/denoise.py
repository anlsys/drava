"""TomoGAN inference: denoise tomography slices.

    python denoise.py out.npz --num-frames 32

Saves dn, (N, H, W) float32: the denoised slices. Slices are 1024 x 1024.
"""
import argparse
import os

import h5py
import numpy as np
import tensorflow as tf

DATA_DIR = os.path.expanduser(os.getenv("TOMOGAN_DATA_DIR", "~/drava_jobs/t5_data/tomogan"))


def load_frames():
    """Noisy slices, (N, 1024, 1024)."""
    with h5py.File(f"{DATA_DIR}/demo-dataset-real.h5", "r") as f:
        return f["test_ns"][:].astype(np.float32)


def load_network():
    for gpu in tf.config.list_physical_devices("GPU"):
        tf.config.experimental.set_memory_growth(gpu, True)
    return tf.keras.models.load_model(f"{DATA_DIR}/testjob-it00500.h5", compile=False)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--num-frames", type=int, default=32, help="past the end of the data, start over")
    args = p.parse_args()

    data = load_frames()
    frames = data[np.arange(args.num_frames) % len(data)]
    dn = load_network().predict(frames[..., None], batch_size=1, verbose=0)[..., 0]
    np.savez(args.out, dn=dn.astype(np.float32))


if __name__ == "__main__":
    main()
