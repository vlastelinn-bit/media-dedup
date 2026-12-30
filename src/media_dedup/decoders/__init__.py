from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from media_dedup.models import FrameSample, MediaType


@dataclass(slots=True)
class DecodeMetadata:
    media_type: MediaType
    width: int = 0
    height: int = 0
    duration_sec: float = 0.0
    error_msg: str = ""


class BaseDecoder(ABC):
    """Abstract media decoder yielding VFR-safe `FrameSample` items."""

    @abstractmethod
    def iter_frames(self, path: str | Path) -> Iterator[FrameSample]:
        raise NotImplementedError

    @abstractmethod
    def decode_all(self, path: str | Path) -> tuple[DecodeMetadata, list[FrameSample]]:
        raise NotImplementedError
