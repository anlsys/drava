"""Classify iris flowers with a trained 3-NN model.

    python classify.py out.npz --num-frames 600

Saves label (N,) int64, proba (N, 3) float64 and counts (3,) int64, the flowers per class.
"""
import argparse
import os

import joblib
import numpy as np
from sklearn.datasets import load_iris

DATA_DIR = os.path.expanduser(os.getenv("IRIS_DATA_DIR", "~/drava_jobs/t5_data/iris_knn"))


def load_frames():
    """Flower measurements, (150, 4)."""
    return load_iris().data.astype(np.float32)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--num-frames", type=int, default=600, help="past the end of the data, start over")
    args = p.parse_args()

    data = load_frames()
    x = data[np.arange(args.num_frames) % len(data)]
    model = joblib.load(f"{DATA_DIR}/iris_knn_model.pkl")
    label, proba = model.predict(x).astype(np.int64), model.predict_proba(x)
    np.savez(args.out, label=label, proba=proba, counts=np.bincount(label, minlength=3))


if __name__ == "__main__":
    main()
