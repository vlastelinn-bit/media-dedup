from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from media_dedup.models import MediaItem


class BaseCandidateIndex(ABC):
    """Abstract index mapping N media items into sub-quadratic candidate pairs `(id_a, id_b, hits)`."""

    @abstractmethod
    def query_candidates(
        self, items: Sequence[MediaItem]
    ) -> list[tuple[int, int, int]]:
        raise NotImplementedError
