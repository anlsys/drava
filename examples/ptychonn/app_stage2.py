import os
import sys
import traceback

import drava
import numpy as np

from pipeline_schema import decode_stage1_prediction

# Make the shared examples/common package importable without installation.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))

from drava_common.latency import now  # noqa: E402
from drava_common.sink import Sink  # noqa: E402


def stitch_component(
        pred_patches_2d: np.ndarray,
        tst_side: int = 60,
        patch_size: int = 64,
        point_size: int = 3,
) -> np.ndarray:
    overlap = 4 * point_size
    composite = np.zeros((tst_side * point_size + overlap, tst_side * point_size + overlap), float)
    ctr = np.zeros_like(composite)

    data_reshaped = pred_patches_2d.reshape(tst_side, tst_side, patch_size, patch_size)[
        :,
        :,
        patch_size // 2 - overlap // 2: patch_size // 2 + overlap // 2,
        patch_size // 2 - overlap // 2: patch_size // 2 + overlap // 2,
    ]

    for i in range(tst_side):
        for j in range(tst_side):
            r0 = point_size * i
            c0 = point_size * j
            composite[r0: r0 + overlap, c0: c0 + overlap] += data_reshaped[i, j]
            ctr[r0: r0 + overlap, c0: c0 + overlap] += 1

    stitched = (
            composite[overlap // 2: -overlap // 2, overlap // 2: -overlap // 2]
            / ctr[overlap // 2: -overlap // 2, overlap // 2: -overlap // 2]
    )
    return stitched


def reconstruct(sink: Sink, expected_frames: int) -> None:
    """Stitch what the sink holds; a non-square frame count uses the largest square."""
    n = int(expected_frames) or sink.manifest()["frames_expected"]
    side = int(np.sqrt(n))
    used = side * side
    if used == 0 or sink.frames_received == 0:
        drava.log(drava.DRAVA_VERBOSE_ERROR, "[stage2-final] no frames to stitch")
        return
    if used != n:
        drava.log(
            drava.DRAVA_VERBOSE_WARN,
            f"[stage2-final] expected_frames={n} is not a perfect square; "
            f"using first {used} frames ({side}x{side}), dropped={n - used}",
        )
    arrays = sink.arrays(used)
    amp = stitch_component(arrays["amp"], tst_side=side)
    phi = stitch_component(arrays["phi"], tst_side=side)
    sink.put_result("stitched_amp", amp)
    sink.put_result("stitched_phi", phi)
    stitched = sink.manifest(used)["frames_received"]
    drava.log(
        drava.DRAVA_VERBOSE_INFO,
        f"[stage2-final] frames={n} stitched_frames={stitched} "
        f"stitch_side={side} "
        f"amp_shape={amp.shape} phi_shape={phi.shape}",
    )


_sink = Sink()


def func(frames, base_index) -> None:
    t_start = now()
    try:
        for payload in frames:
            item = decode_stage1_prediction(payload)
            _sink.put_indexed(item["indices"], {"amp": item["pred_amp"], "phi": item["pred_phi"]})
            trace = item["trace"]
            if trace:
                _sink.put_trace(item["indices"], trace["pub"], [*trace["hops"], ["stage2", t_start, now()]])
    except Exception as exc:
        drava.log(drava.DRAVA_VERBOSE_ERROR, f"[stage2] callback exception: {exc}")
        drava.log(drava.DRAVA_VERBOSE_ERROR, traceback.format_exc())
        raise


def finalize(expected_frames) -> None:
    reconstruct(_sink, expected_frames)
    _sink.close(expected_frames)


drava.run(func, on_end_of_stream=finalize)
