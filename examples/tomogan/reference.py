"""TomoGAN without Drava: denoise the publisher's frames in order.

    python reference.py drava_refs/real64 --num-frames 64

Writes outputs.npz for `drava-pipeline bench --oracle`.
"""
import argparse

import numpy as np
import tensorflow as tf

from config import MODEL_PATH
from publisher_util import load_frames
from drava_common.sink import Sink


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("out_dir")
    p.add_argument("--num-frames", type=int, default=16)
    p.add_argument("--batch-size", type=int, default=1)
    args = p.parse_args()

    pool = load_frames()
    model = tf.keras.models.load_model(MODEL_PATH, compile=False)
    dn = model.predict(pool[..., None], batch_size=args.batch_size, verbose=0)[..., 0]

    sink = Sink(args.out_dir)
    sink.put(0, {"dn": dn[np.arange(args.num_frames) % len(pool)].astype(np.float32)})
    sink.close(args.num_frames)
    print(f"wrote {args.out_dir}: {args.num_frames} frames")


if __name__ == "__main__":
    main()
