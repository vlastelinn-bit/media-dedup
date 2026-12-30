from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import av

from media_dedup.decoders.base import BaseDecoder, DecodeMetadata
from media_dedup.models import FrameSample, MediaType

_AV_ERROR_CLS: type[BaseException] = getattr(
    av, "FFmpegError", getattr(av, "AVError", Exception)
)


class VideoAVDecoder(BaseDecoder):
    """PyAV video decoder streaming frames on a VFR-safe real-timestamp grid (default 2.0 FPS)."""

    def __init__(
        self,
        target_fps: float = 2.0,
        max_frames: int = 2400,
        threads: int = 2,
    ) -> None:
        if target_fps <= 0:
            raise ValueError("target_fps must be positive")
        self.target_fps = float(target_fps)
        self.step_sec = 1.0 / self.target_fps
        self.max_frames = int(max_frames)
        self.threads = int(threads)

    def stream_frames(
        self,
        path: str | Path,
        meta_out: DecodeMetadata | None = None,
        pixel_format: str = "rgb24",
    ) -> Iterator[FrameSample]:
        """
        True streaming generator yielding one FrameSample at a time ($O(1)$ RAM even on multi-hour videos).
        Populates `meta_out` in-place with width, height, duration_sec, and any error_msg.
        """
        p = Path(path)
        meta = meta_out if meta_out is not None else DecodeMetadata(media_type=MediaType.VIDEO)

        try:
            st = p.stat()
        except OSError as exc:
            meta.error_msg = f"stat error: {exc}"
            return

        if st.st_size == 0:
            meta.error_msg = "Empty file (0 bytes)"
            return

        container = None
        yielded = 0
        try:
            container = av.open(str(p), mode="r")
            if not container.streams.video:
                meta.error_msg = "No video stream found"
                return

            stream = container.streams.video[0]
            if self.threads > 0:
                stream.codec_context.thread_count = self.threads
            # Safely skip non-reference B-frames: reference I/P frames still arrive at 8-30 FPS (>> 2 FPS),
            # cutting H.264/HEVC CPU decode cost by ~40-55% without affecting reference picture reconstruction.
            stream.codec_context.skip_frame = "NONREF"

            meta.width = int(stream.codec_context.width or 0)
            meta.height = int(stream.codec_context.height or 0)

            time_base = float(stream.time_base) if stream.time_base is not None else 0.0
            avg_rate = float(stream.average_rate) if stream.average_rate else 25.0
            fallback_dt = 1.0 / max(avg_rate, 1.0)

            if stream.duration is not None and time_base > 0:
                meta.duration_sec = float(stream.duration * time_base)
            elif container.duration is not None:
                meta.duration_sec = float(container.duration) / float(av.time_base)

            first_pts_sec: float | None = None
            next_sample_sec = 0.0
            frame_idx = 0
            last_rel_sec = 0.0
            jitter_tol = min(0.025, 0.15 * self.step_sec)

            for frame in container.decode(stream):
                pts = frame.pts
                if pts is not None and time_base > 0:
                    abs_sec = float(pts) * time_base
                elif frame.time is not None:
                    abs_sec = float(frame.time)
                else:
                    abs_sec = frame_idx * fallback_dt

                if first_pts_sec is None:
                    first_pts_sec = abs_sec

                rel_sec = max(0.0, abs_sec - first_pts_sec)
                last_rel_sec = max(last_rel_sec, rel_sec)
                frame_idx += 1

                if rel_sec + jitter_tol >= next_sample_sec:
                    arr = frame.to_ndarray(format=pixel_format)
                    h, w = arr.shape[:2]
                    if meta.width == 0:
                        meta.width = w
                        meta.height = h
                    yielded += 1
                    yield FrameSample(
                        timestamp=round(rel_sec, 4),
                        rgb=arr,
                        width=w,
                        height=h,
                    )
                    if yielded >= self.max_frames:
                        break
                    steps = int((rel_sec + jitter_tol) // self.step_sec) + 1
                    next_sample_sec = steps * self.step_sec

            if meta.duration_sec <= 0.0 and last_rel_sec > 0.0:
                meta.duration_sec = last_rel_sec + fallback_dt

        except (_AV_ERROR_CLS, OSError, ValueError, ZeroDivisionError, EOFError) as exc:
            if yielded == 0:
                meta.error_msg = f"PyAV decode error: {exc}"
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass

    def iter_frames(self, path: str | Path) -> Iterator[FrameSample]:
        yield from self.stream_frames(path, pixel_format="rgb24")

    def decode_all(self, path: str | Path) -> tuple[DecodeMetadata, list[FrameSample]]:
        meta = DecodeMetadata(media_type=MediaType.VIDEO)
        samples = list(self.stream_frames(path, meta_out=meta, pixel_format="rgb24"))
        return meta, samples
