"""Media-Dedup: Modular local near-duplicate video and image detection."""

from __future__ import annotations

# Pre-load FAISS native DLL first on Windows so its OpenMP/TLS slots initialize cleanly
# before FFmpeg (PyAV), libheif, OpenCV, and DirectML DLLs are loaded into the process.
try:
    import faiss as _faiss  # noqa: F401
except Exception:
    pass

__version__ = "1.0.0"
