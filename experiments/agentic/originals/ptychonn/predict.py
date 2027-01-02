"""PtychoNN inference: predict amplitude and phase for a scan, then stitch the patches.

    python predict.py out.npz --num-frames 3600

Saves, for N frames:
    amp, phi                     (N, 64, 64)  one prediction per diffraction pattern
    stitched_amp, stitched_phi   (3*S, 3*S)   S = floor(sqrt(N)), the S x S scan stitched
"""
import argparse
import os

import numpy as np
import tensorflow as tf
from keras.models import load_model

DATA_DIR = os.path.expanduser(os.getenv("PTYCHONN_DATA_DIR", "~/drava_jobs/t5_data/ptychonn"))
POINT_SIZE = 3


def load_frames():
    """Diffraction patterns in scan order, (3600, 64, 64, 1)."""
    return np.load(f"{DATA_DIR}/X_test.npy").astype("float32")


def load_network():
    for gpu in tf.config.list_physical_devices("GPU"):
        tf.config.experimental.set_memory_growth(gpu, True)
    epoch = int(np.load(f"{DATA_DIR}/wts4/min_epoch.npy"))
    return load_model(f"{DATA_DIR}/wts4/weights.{epoch:02d}.hdf5")


def stitch(patches, side):
    """Overlap-average the centre of each patch on a side x side scan."""
    overlap = 4 * POINT_SIZE
    half = overlap // 2
    mid = patches.shape[1] // 2
    size = side * POINT_SIZE + overlap
    total, count = np.zeros((size, size)), np.zeros((size, size))
    for k in range(side * side):
        r, c = POINT_SIZE * (k // side), POINT_SIZE * (k % side)
        total[r:r + overlap, c:c + overlap] += patches[k, mid - half:mid + half, mid - half:mid + half]
        count[r:r + overlap, c:c + overlap] += 1
    return (total / np.maximum(count, 1))[half:-half, half:-half]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--num-frames", type=int, default=3600, help="past the end of the data, start over")
    args = p.parse_args()

    data = load_frames()
    frames = data[np.arange(args.num_frames) % len(data)]
    amp, phi = load_network().predict(frames, batch_size=32, verbose=0)
    amp, phi = amp[..., 0], phi[..., 0]

    side = int(np.sqrt(args.num_frames))
    np.savez(args.out, amp=amp, phi=phi, stitched_amp=stitch(amp, side), stitched_phi=stitch(phi, side))


if __name__ == "__main__":
    main()
