from pathlib import Path
import cv2
import numpy as np

from media_dedup.decoders.video_av import VideoAVDecoder
from media_dedup.preprocess import preprocess_frame
from media_dedup.vectorizers.onnx_embed import ONNXEmbedder, _get_video_duration_and_frames
from media_dedup.vectorizers.phash import PerceptualHasher, hamming_distance
from tests.conftest import run_ffmpeg


def test_phash_invariant_to_resize_compression_and_letterbox(golden_dataset_dir: Path) -> None:
    dec = VideoAVDecoder(target_fps=2.0)
    hasher = PerceptualHasher()

    _, ref_frames = dec.decode_all(golden_dataset_dir / "00_reference.mp4")
    _, crf_frames = dec.decode_all(golden_dataset_dir / "01_var_crf35_360p.mp4")
    _, lb_frames = dec.decode_all(golden_dataset_dir / "04_var_letterbox.mp4")
    _, diff_frames = dec.decode_all(golden_dataset_dir / "10_distinct_mandelbrot.mp4")

    g_ref = preprocess_frame(ref_frames[4].rgb)
    g_crf = preprocess_frame(crf_frames[4].rgb)
    g_lb = preprocess_frame(lb_frames[4].rgb)
    g_diff = preprocess_frame(diff_frames[4].rgb)

    assert g_ref is not None and g_crf is not None and g_lb is not None and g_diff is not None

    h_ref = hasher.compute_uint64(g_ref)
    h_crf = hasher.compute_uint64(g_crf)
    h_lb = hasher.compute_uint64(g_lb)
    h_diff = hasher.compute_uint64(g_diff)

    # Also verify 8-byte serialization contract
    b_ref = hasher.compute(g_ref)
    assert isinstance(b_ref, bytes) and len(b_ref) == 8

    assert hamming_distance(h_ref, h_crf) <= 8
    assert hamming_distance(h_ref, h_lb) <= 8
    assert hamming_distance(h_ref, h_diff) >= 18


def test_onnx_embedder_separates_shifted_duplicates_from_unrelated_videos(
    golden_dataset_dir: Path,
) -> None:
    embedder = ONNXEmbedder()
    ref_path = golden_dataset_dir / "00_reference.mp4"
    shift_path = golden_dataset_dir / "02_var_shift_1_5s.mp4"
    lb_path = golden_dataset_dir / "04_var_letterbox.mp4"
    diff_path = golden_dataset_dir / "10_distinct_mandelbrot.mp4"

    # Reference t = t_shift + 1.5s -> offset_sec = +1.5
    sim_shift = embedder.verify_pair(ref_path, shift_path, offset_sec=1.5, num_frames=4)
    sim_lb = embedder.verify_pair(ref_path, lb_path, offset_sec=0.0, num_frames=4)
    sim_diff = embedder.verify_pair(ref_path, diff_path, offset_sec=0.0, num_frames=4)

    assert sim_shift >= 0.85
    assert sim_lb >= 0.85
    assert sim_diff < 0.70
    assert (sim_shift - sim_diff) >= 0.20


def test_onnx_frame_extractor_terminates_on_long_15s_keyframe_gop(
    tmp_path: Path, ffmpeg_exe: str
) -> None:
    """Regression test: single keyframe at t=0s (-g 360) with target at t=10.5s (>8s gap) must never seek-loop."""
    long_gop = tmp_path / "long_gop.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=24:duration=13",
            "-c:v",
            "libx264",
            "-g",
            "360",
            "-keyint_min",
            "360",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            str(long_gop),
        ],
    )
    frames = _get_video_duration_and_frames(
        long_gop, np.array([1.0, 10.5], dtype=np.float64)
    )
    assert len(frames) == 2
    assert frames[0].shape == (180, 320, 3)
    assert frames[1].shape == (180, 320, 3)

