from __future__ import annotations

from functools import lru_cache
import hashlib
from io import BytesIO
from pathlib import Path
import threading
import av
import cv2
import numpy as np
from PIL import Image, ImageOps

from media_dedup.models import MediaType
from media_dedup.pipeline import IMAGE_EXTENSIONS
from media_dedup.preprocess import find_crop_box
from media_dedup.storage import StoredStreamMeta

_AV_ERROR_CLS: type[BaseException] = getattr(
    av, "FFmpegError", getattr(av, "AVError", Exception)
)
_THUMB_SEMAPHORE = threading.BoundedSemaphore(2)


def compute_fast_blake2b(path: Path, size: int | None = None) -> str:
    """
    Fast deterministic 128-bit BLAKE2b fingerprint (32 hex chars):
    - Full file when `size <= 192 KB`
    - Otherwise `size (8B LE)` + three 64 KB windows at `0`, `size//2 - 32KB`, `size - 64KB`.
    """
    st_size = size if size is not None else path.stat().st_size
    h = hashlib.blake2b(digest_size=16)
    h.update(int(st_size).to_bytes(8, "little", signed=False))
    if st_size == 0:
        return h.hexdigest()

    chunk = 65536
    with open(path, "rb") as f:
        if st_size <= 3 * chunk:
            h.update(f.read())
        else:
            h.update(f.read(chunk))
            f.seek(max(0, (st_size // 2) - (chunk // 2)))
            h.update(f.read(chunk))
            f.seek(max(0, st_size - chunk))
            h.update(f.read(chunk))
    return h.hexdigest()


def compute_full_blake2b(path: Path) -> str:
    """Full-stream 256-bit BLAKE2b digest for cross-volume copy integrity verification."""
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while buf := f.read(1024 * 1024):
            h.update(buf)
    return h.hexdigest()


def probe_media_file(path: str | Path) -> StoredStreamMeta:
    """
    Probe stream audio presence, codecs, bitrate, hardlink count, fast_hash,
    and active non-letterbox content dimensions (`active_width`, `active_height`).
    """
    p = Path(path).resolve()
    st = p.stat()
    size = int(st.st_size)
    mtime_ns = int(st.st_mtime_ns)
    nlink = int(getattr(st, "st_nlink", 1) or 1)
    fast_hash = compute_fast_blake2b(p, size)

    if p.suffix.lower() in IMAGE_EXTENSIONS:
        w, h = 0, 0
        aw, ah = 0, 0
        codec = p.suffix.lstrip(".").lower()
        try:
            with Image.open(p) as im:
                im = ImageOps.exif_transpose(im)
                gray = np.asarray(im.convert("L"), dtype=np.uint8)
                h, w = gray.shape[:2]
                y0, y1, x0, x1 = find_crop_box(gray)
                aw, ah = max(1, x1 - x0), max(1, y1 - y0)
        except Exception:
            pass
        return StoredStreamMeta(
            path=str(p),
            size=size,
            mtime_ns=mtime_ns,
            has_audio=False,
            audio_codec="",
            video_codec=codec,
            fps=0.0,
            bitrate_kbps=0,
            active_width=aw or w,
            active_height=ah or h,
            nlink=nlink,
            fast_hash=fast_hash,
        )

    has_audio = False
    audio_codec = ""
    video_codec = ""
    fps = 0.0
    bitrate_kbps = 0
    width, height = 0, 0
    active_w, active_h = 0, 0

    container = None
    try:
        container = av.open(str(p), mode="r")
        if container.bit_rate:
            bitrate_kbps = int(round(container.bit_rate / 1000.0))

        if container.streams.audio:
            for a_stream in container.streams.audio:
                has_audio = True
                audio_codec = str(a_stream.codec_context.name or "audio")
                break

        if container.streams.video:
            v_stream = container.streams.video[0]
            v_stream.codec_context.thread_count = 1
            v_stream.codec_context.skip_frame = "NONREF"
            video_codec = str(v_stream.codec_context.name or "video")
            width = int(v_stream.codec_context.width or 0)
            height = int(v_stream.codec_context.height or 0)
            if v_stream.average_rate:
                fps = round(float(v_stream.average_rate), 2)

            tb = float(v_stream.time_base) if v_stream.time_base is not None else 0.0
            dur = (
                float(v_stream.duration * tb)
                if (v_stream.duration is not None and tb > 0)
                else (
                    float(container.duration) / float(av.time_base)
                    if container.duration is not None
                    else 0.0
                )
            )
            if bitrate_kbps == 0 and dur > 0.1:
                bitrate_kbps = int(round((size * 8.0) / (dur * 1000.0)))

            # Seek ~30% into video (past black fade-in) and decode 1 grayscale frame to measure active crop area
            if dur > 2.5 and tb > 0:
                seek_pts = max(0, int((0.3 * dur) / tb))
                try:
                    container.seek(seek_pts, stream=v_stream, backward=True, any_frame=False)
                except Exception:
                    pass

            for idx, frame in enumerate(container.decode(v_stream)):
                gray = frame.to_ndarray(format="gray")
                _, stddev = cv2.meanStdDev(gray)
                if float(stddev[0, 0]) >= 8.0 or idx >= 4:
                    h_f, w_f = gray.shape[:2]
                    width = width or w_f
                    height = height or h_f
                    y0, y1, x0, x1 = find_crop_box(gray)
                    active_w = max(1, x1 - x0)
                    active_h = max(1, y1 - y0)
                    break
    except (_AV_ERROR_CLS, OSError, ValueError, ZeroDivisionError):
        pass
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass

    return StoredStreamMeta(
        path=str(p),
        size=size,
        mtime_ns=mtime_ns,
        has_audio=has_audio,
        audio_codec=audio_codec,
        video_codec=video_codec,
        fps=fps,
        bitrate_kbps=bitrate_kbps,
        active_width=active_w or width,
        active_height=active_h or height,
        nlink=nlink,
        fast_hash=fast_hash,
    )


@lru_cache(maxsize=1024)
def _cached_thumbnail_bytes(
    path_str: str,
    mtime_ns: int,
    media_type_str: str,
    quantized_t_ms: int,
    max_side: int,
) -> bytes:
    p = Path(path_str)
    with _THUMB_SEMAPHORE:
        rgb: np.ndarray | None = None
        if media_type_str == str(MediaType.IMAGE) or p.suffix.lower() in IMAGE_EXTENSIONS:
            with Image.open(p) as im:
                im = ImageOps.exif_transpose(im)
                rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
        else:
            container = None
            try:
                container = av.open(str(p), mode="r")
                if container.streams.video:
                    stream = container.streams.video[0]
                    stream.codec_context.thread_count = 1
                    stream.codec_context.skip_frame = "NONREF"
                    tb = float(stream.time_base) if stream.time_base is not None else 0.0
                    target_sec = max(0.0, quantized_t_ms / 1000.0)
                    if target_sec > 1.2 and tb > 0:
                        try:
                            seek_pts = max(0, int((target_sec - 0.5) / tb))
                            container.seek(
                                seek_pts, stream=stream, backward=True, any_frame=False
                            )
                        except Exception:
                            pass

                    first_pts: float | None = None
                    last_f: av.VideoFrame | None = None
                    for frame in container.decode(stream):
                        last_f = frame
                        if frame.pts is not None and tb > 0:
                            abs_s = float(frame.pts) * tb
                        elif frame.time is not None:
                            abs_s = float(frame.time)
                        else:
                            abs_s = target_sec
                        if first_pts is None:
                            first_pts = abs_s if target_sec <= 1.2 else 0.0
                        if (abs_s - first_pts) + 0.08 >= target_sec:
                            rgb = frame.to_ndarray(format="rgb24")
                            break
                    if rgb is None and last_f is not None:
                        rgb = last_f.to_ndarray(format="rgb24")
            finally:
                if container is not None:
                    try:
                        container.close()
                    except Exception:
                        pass

        if rgb is None or rgb.size == 0:
            rgb = np.zeros((180, 320, 3), dtype=np.uint8)

        h, w = rgb.shape[:2]
        scale = min(1.0, float(max_side) / float(max(1, max(h, w))))
        if scale < 1.0:
            nw = max(16, int(round(w * scale)))
            nh = max(16, int(round(h * scale)))
            rgb = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)

        buf = BytesIO()
        Image.fromarray(rgb).save(buf, format="JPEG", quality=80)
        return buf.getvalue()


def extract_thumbnail_jpeg(
    path: str | Path,
    media_type: MediaType = MediaType.VIDEO,
    t_ms: int = 1000,
    max_side: int = 360,
) -> bytes:
    """Return in-RAM cached JPEG thumbnail (quantized to 250 ms steps, 0 bytes SSD TBW)."""
    p = Path(path).resolve()
    st = p.stat()
    q_ms = max(0, (int(t_ms) // 250) * 250)
    return _cached_thumbnail_bytes(
        str(p), int(st.st_mtime_ns), str(media_type), q_ms, int(max_side)
    )
