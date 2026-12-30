from __future__ import annotations

import cv2
import numpy as np
from numpy.typing import NDArray

from media_dedup.vectorizers.base import BaseVectorizer


def _build_dct_matrix(rows: int, size: int = 32) -> NDArray[np.float32]:
    n = np.arange(size, dtype=np.float64)[None, :]
    k = np.arange(rows, dtype=np.float64)[:, None]
    mat = np.cos(np.pi * (2.0 * n + 1.0) * k / (2.0 * size))
    mat[0, :] *= np.sqrt(1.0 / size)
    mat[1:, :] *= np.sqrt(2.0 / size)
    return mat.astype(np.float32)


_DCT_8X32 = _build_dct_matrix(8, 32)
_DCT_9X32 = _build_dct_matrix(9, 32)
_BIT_WEIGHTS_U64 = (np.uint64(1) << np.arange(64, dtype=np.uint64))
_POPCNT_U8 = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)


def hamming_distance(a: int | np.uint64, b: int | np.uint64) -> int:
    """Exact bit count between two 64-bit hashes using CPU popcnt."""
    return (int(a) ^ int(b)).bit_count()


def hamming_distances_array(
    query_hash: np.uint64, candidates: NDArray[np.uint64]
) -> NDArray[np.uint8]:
    """Vectorized Hamming distance between one uint64 hash and an array of uint64 hashes."""
    if candidates.size == 0:
        return np.empty(0, dtype=np.uint8)
    xor_arr = np.bitwise_xor(candidates, np.uint64(query_hash))
    raw_bytes = xor_arr.view(np.uint8).reshape(-1, 8)
    return _POPCNT_U8[raw_bytes].sum(axis=1, dtype=np.uint8)


class PerceptualHasher(BaseVectorizer):
    """64-bit DCT perceptual hasher (pHash) with area-anti-aliased 32x32 input."""

    def compute_uint64(self, frame: NDArray[np.uint8]) -> np.uint64:
        if frame.ndim == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        else:
            gray = frame
        if gray.shape != (32, 32):
            gray = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)

        f32 = gray.astype(np.float32)
        # Compute 8x9 low-frequency 2D DCT block so we have 64 pure AC terms (skipping [0,0] DC)
        dct_8x9 = _DCT_8X32 @ f32 @ _DCT_9X32.T
        ac64 = np.empty(64, dtype=np.float32)
        ac64[:63] = dct_8x9[:, :8].reshape(-1)[1:]
        ac64[63] = dct_8x9[0, 8]

        med = float(np.median(ac64))
        bits = (ac64 > med).astype(np.uint64)
        return np.uint64(np.bitwise_or.reduce(bits * _BIT_WEIGHTS_U64))

    def compute(self, frame: NDArray[np.uint8]) -> bytes:
        h = self.compute_uint64(frame)
        return int(h).to_bytes(8, byteorder="little", signed=False)
