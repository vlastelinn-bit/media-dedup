from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    pass

from media_dedup.decoders.base import BaseDecoder, DecodeMetadata
from media_dedup.models import FrameSample, MediaType


class ImagePILDecoder(BaseDecoder):
    """Pillow image decoder supporting JPEG, PNG, WEBP, BMP, GIF (1st frame), and HEIC/HEIF."""

    def iter_frames(self, path: str | Path) -> Iterator[FrameSample]:
        _, samples = self.decode_all(path)
        yield from samples

    def decode_all(self, path: str | Path) -> tuple[DecodeMetadata, list[FrameSample]]:
        p = Path(path)
        meta = DecodeMetadata(media_type=MediaType.IMAGE, duration_sec=0.0)
        try:
            st = p.stat()
        except OSError as exc:
            meta.error_msg = f"stat error: {exc}"
            return meta, []

        if st.st_size == 0:
            meta.error_msg = "Empty file (0 bytes)"
            return meta, []

        try:
            with Image.open(p) as im:
                im = ImageOps.exif_transpose(im)
                rgb_im = im.convert("RGB")
                rgb = np.asarray(rgb_im, dtype=np.uint8)
                h, w = rgb.shape[:2]
                meta.width = w
                meta.height = h
                return meta, [FrameSample(timestamp=0.0, rgb=rgb, width=w, height=h)]
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            meta.error_msg = f"Image decode error: {exc}"
            return meta, []
