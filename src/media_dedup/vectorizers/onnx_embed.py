from __future__ import annotations

import os
from pathlib import Path
import sys
import av
import cv2
import numpy as np
from numpy.typing import NDArray
import onnxruntime as ort

from media_dedup.decoders.image_pil import ImagePILDecoder
from media_dedup.preprocess import auto_crop_borders
from media_dedup.vectorizers.base import BaseVectorizer

_AV_ERROR_CLS: type[BaseException] = getattr(
    av, "FFmpegError", getattr(av, "AVError", Exception)
)

def _resolve_default_model_path() -> Path:
    env_p = os.environ.get("MEDIADEDUP_MODEL_PATH")
    if env_p and Path(env_p).is_file():
        return Path(env_p).resolve()
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "models" / "mobilenetv2-12.onnx",
        here.parents[2] / "models" / "mobilenetv2-12.onnx",
        Path(sys.executable).resolve().parents[1] / "app" / "models" / "mobilenetv2-12.onnx",
        Path.cwd() / "models" / "mobilenetv2-12.onnx",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


_DEFAULT_MODEL_PATH = _resolve_default_model_path()
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic", ".heif"}


def _get_video_duration_and_frames(
    path: Path, target_times: NDArray[np.float64]
) -> list[NDArray[np.uint8]]:
    """Extract RGB frames closest to sorted `target_times` (seconds relative to stream start)."""
    if len(target_times) == 0:
        return []
    container = None
    extracted: list[NDArray[np.uint8]] = []
    try:
        container = av.open(str(path), mode="r")
        if not container.streams.video:
            return []
        stream = container.streams.video[0]
        stream.codec_context.thread_count = 2
        stream.codec_context.skip_frame = "NONREF"
        time_base = float(stream.time_base) if stream.time_base is not None else 0.0
        avg_rate = float(stream.average_rate) if stream.average_rate else 25.0
        fallback_dt = 1.0 / max(avg_rate, 1.0)

        first_pts_sec: float | None = None
        target_idx = 0
        frame_idx = 0
        last_frame: av.VideoFrame | None = None
        sought_targets: set[int] = set()

        decode_iter = iter(container.decode(stream))
        while target_idx < len(target_times):
            try:
                frame = next(decode_iter)
            except StopIteration:
                break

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
            last_frame = frame
            frame_idx += 1

            while (
                target_idx < len(target_times)
                and rel_sec + 0.08 >= target_times[target_idx]
            ):
                extracted.append(frame.to_ndarray(format="rgb24"))
                target_idx += 1

            if target_idx >= len(target_times):
                break

            # Attempt keyframe seek AT MOST ONCE per target_idx so long-GOP (>8s) streams
            # snapping back to an earlier keyframe never enter a backward-seek loop!
            gap = float(target_times[target_idx]) - rel_sec
            if (
                gap > 8.0
                and time_base > 0
                and target_idx not in sought_targets
            ):
                sought_targets.add(target_idx)
                seek_sec = first_pts_sec + float(target_times[target_idx]) - 1.0
                seek_pts = max(0, int(seek_sec / time_base))
                container.seek(seek_pts, stream=stream, backward=True, any_frame=False)
                decode_iter = iter(container.decode(stream))

        while target_idx < len(target_times) and last_frame is not None:
            extracted.append(last_frame.to_ndarray(format="rgb24"))
            target_idx += 1

    except (_AV_ERROR_CLS, OSError, ValueError, EOFError):
        return extracted
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass
    return extracted


def _probe_duration_sec(path: Path) -> float:
    container = None
    try:
        container = av.open(str(path), mode="r")
        if not container.streams.video:
            return 0.0
        stream = container.streams.video[0]
        tb = float(stream.time_base) if stream.time_base is not None else 0.0
        if stream.duration is not None and tb > 0:
            return float(stream.duration * tb)
        if container.duration is not None:
            return float(container.duration) / float(av.time_base)
    except (_AV_ERROR_CLS, OSError, ValueError):
        return 0.0
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass
    return 0.0


class ONNXEmbedder(BaseVectorizer):
    """Stage 2 visual neural verifier running MobileNetV2 ONNX on DirectML GPU / CPU."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        prefer_dml: bool = True,
    ) -> None:
        resolved = Path(model_path) if model_path is not None else _DEFAULT_MODEL_PATH
        if not resolved.exists():
            raise FileNotFoundError(f"ONNX model not found at '{resolved}'")
        self.model_path = resolved

        avail = ort.get_available_providers()
        providers: list[str] = []
        if prefer_dml and "DmlExecutionProvider" in avail:
            providers.append("DmlExecutionProvider")
        providers.append("CPUExecutionProvider")

        sess_opts = ort.SessionOptions()
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            str(self.model_path),
            sess_options=sess_opts,
            providers=providers,
        )
        self.active_providers = self.session.get_providers()
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name
        self._img_decoder = ImagePILDecoder()

    @staticmethod
    def _prepare_tensor(frames_rgb: list[NDArray[np.uint8]]) -> NDArray[np.float32]:
        batch = np.empty((len(frames_rgb), 3, 224, 224), dtype=np.float32)
        for idx, rgb in enumerate(frames_rgb):
            cropped = auto_crop_borders(rgb)
            if cropped.size == 0:
                cropped = rgb
            resized = cv2.resize(cropped, (224, 224), interpolation=cv2.INTER_AREA)
            chw = resized.transpose(2, 0, 1).astype(np.float32) / 255.0
            batch[idx] = chw
        return (batch - _IMAGENET_MEAN) / _IMAGENET_STD

    def embed_batch(self, frames_rgb: list[NDArray[np.uint8]]) -> NDArray[np.float32]:
        """Return mean-centered, L2-normalized semantic embeddings `[N, D]`."""
        if not frames_rgb:
            return np.empty((0, 1000), dtype=np.float32)
        tensor = self._prepare_tensor(frames_rgb)
        # DirectML occasionally requires static batch=1 on older opsets; try batched first, fallback per-item
        try:
            raw = np.asarray(
                self.session.run([self.output_name], {self.input_name: tensor})[0],
                dtype=np.float32,
            )
        except Exception:
            rows = [
                np.asarray(
                    self.session.run(
                        [self.output_name], {self.input_name: tensor[i : i + 1]}
                    )[0],
                    dtype=np.float32,
                )[0]
                for i in range(len(tensor))
            ]
            raw = np.stack(rows, axis=0)

        centered = raw - raw.mean(axis=1, keepdims=True)
        norms = np.linalg.norm(centered, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-8)
        return centered / norms

    def compute(self, frame: NDArray[np.uint8]) -> NDArray[np.float32]:
        return self.embed_batch([frame])[0]

    def verify_pair(
        self,
        path_a: str | Path,
        path_b: str | Path,
        offset_sec: float = 0.0,
        num_frames: int = 4,
        dur_a: float | None = None,
        dur_b: float | None = None,
    ) -> float:
        """
        Verify candidate pair using synchronized frames under `t_a = t_b + offset_sec`.
        Returns mean cosine similarity in [-1.0, 1.0] (or 0.0 if unreadable).
        """
        pa = Path(path_a)
        pb = Path(path_b)

        if pa.suffix.lower() in _IMAGE_EXTS and pb.suffix.lower() in _IMAGE_EXTS:
            _, sa = self._img_decoder.decode_all(pa)
            _, sb = self._img_decoder.decode_all(pb)
            if not sa or not sb:
                return 0.0
            emb = self.embed_batch([sa[0].rgb, sb[0].rgb])
            return float(np.dot(emb[0], emb[1]))

        da = dur_a if (dur_a is not None and dur_a > 0) else _probe_duration_sec(pa)
        db = dur_b if (dur_b is not None and dur_b > 0) else _probe_duration_sec(pb)
        if da <= 0.0 or db <= 0.0:
            return 0.0

        ov_b_start = max(0.0, -offset_sec)
        ov_b_end = min(db, da - offset_sec)
        span = ov_b_end - ov_b_start
        if span <= 0.05:
            return 0.0

        margin = min(0.25, 0.15 * span)
        k = max(1, min(int(num_frames), max(1, int(round(span * 2.0)))))
        if k == 1:
            t_b = np.array([ov_b_start + 0.5 * span], dtype=np.float64)
        else:
            t_b = np.linspace(ov_b_start + margin, ov_b_end - margin, k, dtype=np.float64)
        t_a = np.clip(t_b + offset_sec, 0.0, max(0.0, da - 0.05))

        frames_a = _get_video_duration_and_frames(pa, t_a)
        frames_b = _get_video_duration_and_frames(pb, t_b)
        n = min(len(frames_a), len(frames_b))
        if n == 0:
            return 0.0

        all_embs = self.embed_batch(frames_a[:n] + frames_b[:n])
        embs_a = all_embs[:n]
        embs_b = all_embs[n : 2 * n]
        cosines = np.sum(embs_a * embs_b, axis=1)
        return float(np.mean(cosines))
