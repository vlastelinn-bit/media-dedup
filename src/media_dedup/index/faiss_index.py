from __future__ import annotations

from collections.abc import Sequence
import os

os.environ.setdefault("OMP_NUM_THREADS", "4")

import faiss
import numpy as np

from media_dedup.index.base import BaseCandidateIndex
from media_dedup.models import MediaItem


class FaissCandidateIndex(BaseCandidateIndex):
    """
    Sub-quadratic binary Hamming candidate generator backed by FAISS `IndexBinaryFlat` / `IndexBinaryMultiHash`.
    Suppresses $O(N^2)$ explosions from common intros/outros/logos via exact & hub-frame IDF Bucket Caps.
    """

    def __init__(
        self,
        max_hamming: int = 12,
        min_shared_frames: int = 3,
        max_bucket_ratio: float = 0.05,
        min_bucket_abs: int = 50,
        multihash_threshold: int = 120_000,
    ) -> None:
        if not (0 <= max_hamming <= 32):
            raise ValueError("max_hamming must be between 0 and 32")
        self.max_hamming = int(max_hamming)
        self.min_shared_frames = int(min_shared_frames)
        self.max_bucket_ratio = float(max_bucket_ratio)
        self.min_bucket_abs = int(min_bucket_abs)
        self.multihash_threshold = int(multihash_threshold)

    def query_candidates(
        self, items: Sequence[MediaItem]
    ) -> list[tuple[int, int, int]]:
        valid_items = [it for it in items if it.num_frames > 0 and it.item_id is not None]
        num_items = len(valid_items)
        if num_items < 2:
            return []

        bucket_cap = max(self.min_bucket_abs, int(num_items * self.max_bucket_ratio))

        # Flatten all frame hashes and track owning item position (0 .. num_items-1)
        counts = np.array([it.num_frames for it in valid_items], dtype=np.int32)
        all_hashes_u64 = np.concatenate([it.hashes for it in valid_items]).astype(
            np.uint64, copy=False
        )
        owner_pos = np.repeat(np.arange(num_items, dtype=np.int32), counts)

        # Stage A: Exact-hash IDF filter (count distinct items containing each exact uint64 hash)
        # Pack (hash_high_xor, owner) or lexsort (owner_pos, all_hashes_u64) to deduplicate within each item
        order = np.lexsort((owner_pos, all_hashes_u64))
        s_hashes = all_hashes_u64[order]
        s_owners = owner_pos[order]
        distinct_pair_mask = np.empty(len(s_hashes), dtype=bool)
        distinct_pair_mask[0] = True
        distinct_pair_mask[1:] = (s_hashes[1:] != s_hashes[:-1]) | (
            s_owners[1:] != s_owners[:-1]
        )
        dedup_hashes = s_hashes[distinct_pair_mask]

        uniq_h, df_counts = np.unique(dedup_hashes, return_counts=True)
        stop_hashes = uniq_h[df_counts > bucket_cap]
        if stop_hashes.size > 0:
            keep_frame_mask = ~np.isin(all_hashes_u64, stop_hashes)
            all_hashes_u64 = all_hashes_u64[keep_frame_mask]
            owner_pos = owner_pos[keep_frame_mask]

        total_frames = len(all_hashes_u64)
        if total_frames < 2:
            return []

        # Convert uint64 array -> contiguous (M, 8) uint8 matrix for FAISS 64-bit binary index
        matrix_u8 = np.ascontiguousarray(
            all_hashes_u64.view(np.uint8).reshape(total_frames, 8)
        )

        # Use Multi-Index Hashing when frame count is very large and max_hamming <= 15 (4x16-bit tables)
        if total_frames >= self.multihash_threshold and self.max_hamming <= 15:
            b_idx = faiss.IndexBinaryMultiHash(64, 4, 16)
            b_idx.add(matrix_u8)
            b_idx.range_search_radius = self.max_hamming + 1
            lims, _, labels = b_idx.range_search(matrix_u8, self.max_hamming + 1)
        else:
            b_idx = faiss.IndexBinaryFlat(64)
            b_idx.add(matrix_u8)
            # FAISS binary range_search returns distances STRICTLY LESS than radius (`dist < radius`)
            lims, _, labels = b_idx.range_search(matrix_u8, self.max_hamming + 1)

        deg = np.diff(lims)
        if labels.size == 0:
            return []

        # Stage B: Hub-frame query filter (suppresses near-duplicate animated outros like CapCut/TikTok)
        valid_query = np.ones(total_frames, dtype=bool)
        heavy_queries = np.flatnonzero(deg > bucket_cap)
        for q in heavy_queries:
            hit_owners = owner_pos[labels[lims[q] : lims[q + 1]]]
            # Count distinct other items matched by this single query frame
            if np.unique(hit_owners).size - 1 > bucket_cap:
                valid_query[q] = False

        q_idx = np.repeat(np.arange(total_frames, dtype=np.int64), deg)
        src_pos = owner_pos[q_idx]
        dst_pos = owner_pos[labels]

        valid_hit_mask = valid_query[q_idx] & (src_pos != dst_pos)
        if not np.any(valid_hit_mask):
            return []

        q_valid = q_idx[valid_hit_mask].astype(np.uint64)
        dst_valid = dst_pos[valid_hit_mask].astype(np.uint64)

        # Deduplicate `(query_frame_q, target_item_dst)` so 1 query frame hitting 10 static frames in dst counts ONCE
        qf_packed = (q_valid << np.uint64(32)) | dst_valid
        qf_packed.sort()
        uniq_qf_mask = np.empty(len(qf_packed), dtype=bool)
        uniq_qf_mask[0] = True
        uniq_qf_mask[1:] = qf_packed[1:] != qf_packed[:-1]
        qf_uniq = qf_packed[uniq_qf_mask]

        u_q = (qf_uniq >> np.uint64(32)).astype(np.int64)
        u_dst = (qf_uniq & np.uint64(0xFFFFFFFF)).astype(np.uint64)
        u_src = owner_pos[u_q].astype(np.uint64)

        # Count directed hits `hits(src -> dst)`
        dir_packed = (u_src << np.uint64(32)) | u_dst
        uniq_dir, dir_counts = np.unique(dir_packed, return_counts=True)

        dir_src = (uniq_dir >> np.uint64(32)).astype(np.int32)
        dir_dst = (uniq_dir & np.uint64(0xFFFFFFFF)).astype(np.int32)

        directed_map: dict[tuple[int, int], int] = {
            (int(s), int(d)): int(c)
            for s, d, c in zip(dir_src, dir_dst, dir_counts, strict=False)
        }

        candidates: list[tuple[int, int, int]] = []
        seen_undirected: set[tuple[int, int]] = set()
        for (s, d), fwd_hits in directed_map.items():
            a, b = (s, d) if s < d else (d, s)
            if (a, b) in seen_undirected:
                continue
            seen_undirected.add((a, b))
            rev_hits = directed_map.get((b, a), 0) if (a, b) == (s, d) else directed_map.get((a, b), 0)
            sym_hits = min(fwd_hits, rev_hits)
            req = max(1, min(self.min_shared_frames, int(counts[a]), int(counts[b])))
            if sym_hits >= req:
                id_a = int(valid_items[a].item_id)  # type: ignore[arg-type]
                id_b = int(valid_items[b].item_id)  # type: ignore[arg-type]
                if id_a > id_b:
                    id_a, id_b = id_b, id_a
                candidates.append((id_a, id_b, sym_hits))

        candidates.sort(key=lambda t: (-t[2], t[0], t[1]))
        return candidates
