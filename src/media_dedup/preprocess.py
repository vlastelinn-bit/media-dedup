from __future__ import annotations

import cv2
import numpy as np
from numpy.typing import NDArray


def find_crop_box(
    gray: NDArray[np.uint8],
    black_threshold: float = 24.0,
    quantile: float = 0.95,
    min_axis_ratio: float = 0.15,
    min_area_ratio: float = 0.08,
    proxy_max_side: int = 256,
) -> tuple[int, int, int, int]:
    """Return `(y0, y1, x0, x1)` removing dark letterbox/pillarbox borders safely."""
    h, w = gray.shape[:2]
    if h < 16 or w < 16:
        return 0, h, 0, w

    scale = min(1.0, proxy_max_side / float(max(h, w)))
    if scale < 1.0:
        pw = max(16, int(round(w * scale)))
        ph = max(16, int(round(h * scale)))
        proxy = cv2.resize(gray, (pw, ph), interpolation=cv2.INTER_AREA)
    else:
        pw, ph = w, h
        proxy = gray

    row_q = np.quantile(proxy, quantile, axis=1)
    col_q = np.quantile(proxy, quantile, axis=0)

    active_rows = np.flatnonzero(row_q > black_threshold)
    active_cols = np.flatnonzero(col_q > black_threshold)
    if active_rows.size == 0 or active_cols.size == 0:
        return 0, h, 0, w

    r0, r1 = int(active_rows[0]), int(active_rows[-1]) + 1
    c0, c1 = int(active_cols[0]), int(active_cols[-1]) + 1

    y0 = max(0, int(round(r0 * h / ph)))
    y1 = min(h, int(round(r1 * h / ph)))
    x0 = max(0, int(round(c0 * w / pw)))
    x1 = min(w, int(round(c1 * w / pw)))

    ch = y1 - y0
    cw = x1 - x0
    h_ratio = ch / float(h)
    w_ratio = cw / float(w)
    if (
        h_ratio < min_axis_ratio
        or w_ratio < min_axis_ratio
        or (h_ratio * w_ratio) < min_area_ratio
    ):
        return 0, h, 0, w

    return y0, y1, x0, x1


def auto_crop_borders(
    frame: NDArray[np.uint8],
    black_threshold: float = 24.0,
    quantile: float = 0.95,
    min_axis_ratio: float = 0.15,
    min_area_ratio: float = 0.12,
) -> NDArray[np.uint8]:
    """Crop black letterbox/pillarbox bars from RGB or grayscale uint8 array."""
    if frame.ndim == 3:
        gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
    else:
        gray = frame
    y0, y1, x0, x1 = find_crop_box(
        gray,
        black_threshold=black_threshold,
        quantile=quantile,
        min_axis_ratio=min_axis_ratio,
        min_area_ratio=min_area_ratio,
    )
    return frame[y0:y1, x0:x1]


def preprocess_frame(
    rgb_or_gray: NDArray[np.uint8],
    min_std: float = 8.0,
    target_size: tuple[int, int] | None = (32, 32),
    black_threshold: float = 24.0,
) -> NDArray[np.uint8] | None:
    """Auto-crop borders, filter out low-entropy/blank frames, and area-downsample."""
    if rgb_or_gray.ndim == 3:
        gray = cv2.cvtColor(rgb_or_gray, cv2.COLOR_RGB2GRAY)
    else:
        gray = rgb_or_gray

    y0, y1, x0, x1 = find_crop_box(gray, black_threshold=black_threshold)
    cropped = gray[y0:y1, x0:x1]
    if cropped.size == 0:
        return None

    _, stddev = cv2.meanStdDev(cropped)
    if float(stddev[0, 0]) < min_std:
        return None

    if target_size is not None:
        tw, th = target_size
        if cropped.shape[1] != tw or cropped.shape[0] != th:
            cropped = cv2.resize(cropped, (tw, th), interpolation=cv2.INTER_AREA)

    return cropped
