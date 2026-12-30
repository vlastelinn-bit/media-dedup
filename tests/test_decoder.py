from pathlib import Path
import numpy as np
from PIL import Image

from media_dedup.decoders.image_pil import ImagePILDecoder
from media_dedup.decoders.video_av import VideoAVDecoder
from tests.conftest import run_ffmpeg


def test_video_av_decoder_samples_at_2fps_grid(golden_dataset_dir: Path) -> None:
    ref = golden_dataset_dir / "00_reference.mp4"
    decoder = VideoAVDecoder(target_fps=2.0)
    meta, samples = decoder.decode_all(ref)

    assert meta.error_msg == ""
    assert meta.width == 480
    assert meta.height == 270
    assert 9.5 <= meta.duration_sec <= 10.5
    # 10s at 2 FPS -> ~20 frames (timestamps 0.0, 0.5, 1.0, ...)
    assert 19 <= len(samples) <= 21
    deltas = np.diff([s.timestamp for s in samples])
    assert np.all((deltas >= 0.45) & (deltas <= 0.60))


def test_video_av_decoder_handles_vfr_timestamps(tmp_path: Path, ffmpeg_exe: str) -> None:
    vfr_video = tmp_path / "vfr_clip.mp4"
    # Drop frames nonuniformly to create Variable Frame Rate stream
    run_ffmpeg(
        ffmpeg_exe,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30:duration=5",
            "-vf",
            "select='not(mod(n,2))+lt(t,2)'",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            str(vfr_video),
        ],
    )
    decoder = VideoAVDecoder(target_fps=2.0)
    meta, samples = decoder.decode_all(vfr_video)
    assert meta.error_msg == ""
    assert 9 <= len(samples) <= 11
    assert samples[-1].timestamp >= 4.3


def test_video_av_decoder_gracefully_handles_zero_byte_and_corrupt_files(tmp_path: Path) -> None:
    zero_file = tmp_path / "empty.mp4"
    zero_file.write_bytes(b"")

    corrupt_file = tmp_path / "garbage.mp4"
    corrupt_file.write_bytes(b"not-an-mp4-header-at-all-1234567890")

    decoder = VideoAVDecoder(target_fps=2.0)
    meta_zero, samples_zero = decoder.decode_all(zero_file)
    assert samples_zero == []
    assert meta_zero.error_msg != ""

    meta_bad, samples_bad = decoder.decode_all(corrupt_file)
    assert samples_bad == []
    assert meta_bad.error_msg != ""


def test_image_pil_decoder_reads_jpeg_and_webp(tmp_path: Path) -> None:
    arr = np.zeros((120, 160, 3), dtype=np.uint8)
    arr[:, :, 0] = 180
    arr[20:100, 30:130, 1] = 220

    jpg_path = tmp_path / "sample.jpeg"
    webp_path = tmp_path / "sample.webp"
    Image.fromarray(arr).save(jpg_path, format="JPEG")
    Image.fromarray(arr).save(webp_path, format="WEBP")

    dec = ImagePILDecoder()
    for p in (jpg_path, webp_path):
        meta, samples = dec.decode_all(p)
        assert meta.error_msg == ""
        assert len(samples) == 1
        assert samples[0].width == 160
        assert samples[0].height == 120
        assert samples[0].timestamp == 0.0
