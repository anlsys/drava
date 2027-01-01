"""PtychoNN without Drava: predict the publisher's frames in order, then stitch.

    python reference.py drava_refs/real3600 --num-frames 3600
    python reference.py drava_refs/synth10000 --num-frames 10000 --synthetic

Writes outputs.npz for `drava-pipeline bench --oracle`.
"""
import argparse
import os

# Same kernels as graded runs, see task.yaml. Must be set before keras loads.
os.environ.setdefault("XLA_FLAGS", "--xla_gpu_autotune_level=0")

import numpy as np
from keras.models import load_model

from config import WT_DIR
from publisher_util import load_frames
from drava_common.sink import Sink


def stitch(patches, side, point_size=3):
    """Overlap-average the centre of each patch, as in the PtychoNN notebook."""
    overlap = 4 * point_size
    half = overlap // 2
    mid = patches.shape[1] // 2
    size = side * point_size + overlap
    total, count = np.zeros((size, size)), np.zeros((size, size))
    for k in range(side * side):
        r, c = (point_size * v for v in divmod(k, side))
        total[r:r + overlap, c:c + overlap] += patches[k, mid - half:mid + half, mid - half:mid + half]
        count[r:r + overlap, c:c + overlap] += 1
    return (total / np.maximum(count, 1))[half:-half, half:-half]


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("out_dir")
    p.add_argument("--num-frames", type=int, default=3600)
    p.add_argument("--synthetic", action="store_true")
    p.add_argument("--batch-size", type=int, default=32)
    args = p.parse_args()

    pool = load_frames(args.synthetic)
    frames = pool[np.arange(args.num_frames) % len(pool)]
    epoch = int(np.load(f"{WT_DIR}/min_epoch.npy"))
    model = load_model(f"{WT_DIR}/weights.{epoch:02d}.hdf5")
    amp, phi = (a[..., 0] for a in model.predict(frames, batch_size=args.batch_size, verbose=0))

    side = int(np.sqrt(args.num_frames))
    sink = Sink(args.out_dir)
    sink.put(0, {"amp": amp, "phi": phi})
    sink.put_result("stitched_amp", stitch(amp, side))
    sink.put_result("stitched_phi", stitch(phi, side))
    sink.close(args.num_frames)
    print(f"wrote {args.out_dir}: {args.num_frames} frames, {side}x{side} stitched")


if __name__ == "__main__":
    main()
