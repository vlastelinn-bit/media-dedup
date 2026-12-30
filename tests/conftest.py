from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import imageio_ffmpeg
import pytest


@pytest.fixture(scope="session")
def ffmpeg_exe() -> str:
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    if not exe or not Path(exe).exists():
        exe = shutil.which("ffmpeg") or ""
    assert exe, "FFmpeg binary not available"
    return exe


def run_ffmpeg(ffmpeg_exe: str, args: list[str]) -> None:
    cmd = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y", *args]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg failed ({res.returncode}): {res.stderr}")


@pytest.fixture(scope="session")
def golden_dataset_dir(tmp_path_factory: pytest.TempPathFactory, ffmpeg_exe: str) -> Path:
    """Generate the Golden synthetic video dataset specified in ARCHITECTURE.md Section 6."""
    out = tmp_path_factory.mktemp("golden_videos")

    ref = out / "00_reference.mp4"
    # Rich dynamic moving pattern (`testsrc2`) so every 0.5s frame has distinct non-trivial structure
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=24:duration=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "20",
            "-preset",
            "ultrafast",
            str(ref),
        ],
    )

    # Variation 1: Re-encoded CRF 35 + resized 360p (640x360 same aspect 16:9)
    var_crf = out / "01_var_crf35_360p.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-i",
            str(ref),
            "-vf",
            "scale=640:360",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "35",
            "-preset",
            "ultrafast",
            str(var_crf),
        ],
    )

    # Variation 2: Start shifted by 1.5s (-ss 1.5, re-encoded cleanly)
    var_shift = out / "02_var_shift_1_5s.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-ss",
            "1.5",
            "-i",
            str(ref),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "23",
            "-preset",
            "ultrafast",
            str(var_shift),
        ],
    )

    # Variation 3: Trimmed end (first 4.0 seconds)
    var_trim = out / "03_var_trim_4s.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-i",
            str(ref),
            "-t",
            "4.0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "23",
            "-preset",
            "ultrafast",
            str(var_trim),
        ],
    )

    # Variation 4: Letterboxed (black bars top/bottom converting 480x270 -> 480x430)
    var_letterbox = out / "04_var_letterbox.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-i",
            str(ref),
            "-vf",
            "pad=480:430:0:80:black",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "23",
            "-preset",
            "ultrafast",
            str(var_letterbox),
        ],
    )

    # Distinct video A: Mandelbrot zoom (completely different spatial frequencies & motion)
    diff_a = out / "10_distinct_mandelbrot.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "mandelbrot=size=480x270:rate=24:end_pts=400",
            "-t",
            "10.0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "22",
            "-preset",
            "ultrafast",
            str(diff_a),
        ],
    )

    # Distinct video B: Scrolling color bars with rotating hue
    diff_b = out / "11_distinct_rgbtest.mp4"
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "smptebars=size=480x270:rate=24:duration=10",
            "-vf",
            "scroll=horizontal=0.12:vertical=0.07,hue=H=2*PI*t/3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "22",
            "-preset",
            "ultrafast",
            str(diff_b),
        ],
    )

    return out
