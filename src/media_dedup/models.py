from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import numpy as np
from numpy.typing import NDArray


class MediaType(StrEnum):
    VIDEO = "video"
    IMAGE = "image"


class MediaStatus(StrEnum):
    OK = "ok"
    EMPTY_FRAMES = "empty_frames"
    CORRUPT = "corrupt"


@dataclass(slots=True)
class FrameSample:
    """Single decoded frame with its real presentation timestamp in seconds."""

    timestamp: float
    rgb: NDArray[np.uint8]
    width: int
    height: int


@dataclass(slots=True)
class MediaItem:
    """Unified media item abstraction covering both videos (multi-frame) and images (1-frame)."""

    path: str
    media_type: MediaType
    size: int
    mtime_ns: int
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    status: MediaStatus = MediaStatus.OK
    error_msg: str = ""
    timestamps: NDArray[np.float32] = field(
        default_factory=lambda: np.empty(0, dtype=np.float32)
    )
    hashes: NDArray[np.uint64] = field(
        default_factory=lambda: np.empty(0, dtype=np.uint64)
    )
    item_id: int | None = None

    @property
    def num_frames(self) -> int:
        return int(len(self.hashes))


@dataclass(slots=True)
class MatchResult:
    """Pairwise match outcome from Stage 1 (pHash alignment) and optional Stage 2 (ONNX cosine)."""

    item_a_id: int
    item_b_id: int
    path_a: str
    path_b: str
    offset_sec: float
    stage1_score: float
    matched_frames: int
    overlap_frames: int
    mean_hamming: float
    stage2_cosine: float | None = None
    final_confidence: float = 0.0
    is_subclip: bool = False


@dataclass(slots=True)
class Cluster:
    """Group of duplicate / near-duplicate / subclip media items."""

    cluster_id: int
    canonical_id: int
    canonical_path: str
    member_ids: list[int]
    member_paths: list[str]
    matches: list[MatchResult] = field(default_factory=list)
