from __future__ import annotations

from abc import ABC, abstractmethod
import numpy as np
from numpy.typing import NDArray


class BaseVectorizer(ABC):
    """Abstract frame vectorizer producing compact hashes or dense float embeddings."""

    @abstractmethod
    def compute(self, frame: NDArray[np.uint8]) -> bytes | NDArray[np.float32]:
        raise NotImplementedError
