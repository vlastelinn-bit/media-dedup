from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from media_dedup.models import MatchResult, MediaItem, MediaType
from media_dedup.vectorizers.phash import _POPCNT_U8, hamming_distance


def _array_hamming(a: NDArray[np.uint64], b: NDArray[np.uint64]) -> NDArray[np.uint8]:
    xor_arr = np.bitwise_xor(a, b)
    raw = xor_arr.view(np.uint8).reshape(-1, 8)
    return _POPCNT_U8[raw].sum(axis=1, dtype=np.uint8)


class TemporalAligner:
    """
    Sparse quantized-timestamp sliding-window aligner (`t_a ≈ t_b + offset_sec`).
    Handles 1-2s start shifts, 0.25s fractional phase jitter, mid-video dropped black frames, and subclips.
    """

    def __init__(
        self,
        max_hamming: int = 12,
        target_fps: float = 2.0,
        min_matched_frames: int = 3,
        min_stage1_score: float = 0.62,
        min_subclip_coverage: float = 0.45,
        min_standalone_subclip_sec: float = 6.0,
    ) -> None:
        self.max_hamming = int(max_hamming)
        self.target_fps = float(target_fps)
        self.min_matched_frames = int(min_matched_frames)
        self.min_stage1_score = float(min_stage1_score)
        self.min_subclip_coverage = float(min_subclip_coverage)
        self.min_standalone_subclip_sec = float(min_standalone_subclip_sec)

    def align(self, item_a: MediaItem, item_b: MediaItem) -> MatchResult | None:
        if item_a.num_frames == 0 or item_b.num_frames == 0:
            return None

        id_a = item_a.item_id if item_a.item_id is not None else 0
        id_b = item_b.item_id if item_b.item_id is not None else 0

        # Single-frame image comparison fast-path
        if (
            item_a.media_type == MediaType.IMAGE
            and item_b.media_type == MediaType.IMAGE
        ) or (item_a.num_frames == 1 and item_b.num_frames == 1):
            dist = hamming_distance(item_a.hashes[0], item_b.hashes[0])
            if dist > self.max_hamming:
                return None
            score = 1.0 - (dist / 64.0)
            return MatchResult(
                item_a_id=id_a,
                item_b_id=id_b,
                path_a=item_a.path,
                path_b=item_b.path,
                offset_sec=0.0,
                stage1_score=round(score, 4),
                matched_frames=1,
                overlap_frames=1,
                mean_hamming=float(dist),
                final_confidence=round(score, 4),
                is_subclip=False,
            )

        raw_bins_a = np.rint(item_a.timestamps * self.target_fps).astype(np.int32)
        raw_bins_b = np.rint(item_b.timestamps * self.target_fps).astype(np.int32)

        bins_a, idx_a = np.unique(np.maximum(0, raw_bins_a), return_index=True)
        bins_b, idx_b = np.unique(np.maximum(0, raw_bins_b), return_index=True)
        hashes_a = item_a.hashes[idx_a]
        hashes_b = item_b.hashes[idx_b]

        max_bin_a = max(
            int(bins_a[-1]),
            max(0, int(round(item_a.duration_sec * self.target_fps)) - 1),
        )
        max_bin_b = max(
            int(bins_b[-1]),
            max(0, int(round(item_b.duration_sec * self.target_fps)) - 1),
        )

        slot_valid_a = np.zeros(max_bin_a + 1, dtype=bool)
        slot_hash_a = np.zeros(max_bin_a + 1, dtype=np.uint64)
        slot_valid_a[bins_a] = True
        slot_hash_a[bins_a] = hashes_a

        shorter_active = min(len(bins_a), len(bins_b))
        req_matched = max(1, min(self.min_matched_frames, shorter_active))

        # Candidate deltas (`t_a_bin = t_b_bin + delta`)
        if (max_bin_a + max_bin_b) > 400:
            # Generalized Hough transform offset proposal for long videos
            candidate_set: set[int] = {0}
            # Subsample B up to 80 frames to propose all plausible shift peaks
            step = max(1, len(bins_b) // 80)
            for jb in range(0, len(bins_b), step):
                dists = _array_hamming(
                    np.broadcast_to(hashes_b[jb], hashes_a.shape), hashes_a
                )
                hits = np.flatnonzero(dists <= self.max_hamming)
                for ia in hits:
                    d_bin = int(bins_a[ia]) - int(bins_b[jb])
                    candidate_set.update((d_bin - 1, d_bin, d_bin + 1))
            candidate_deltas = sorted(candidate_set)
        else:
            candidate_deltas = list(range(-max_bin_b, max_bin_a + 1))

        best_result: MatchResult | None = None
        best_rank_key: tuple[float, int, float] = (-1.0, -1, -999.0)

        for delta in candidate_deltas:
            ov_start = max(0, delta)
            ov_end = min(max_bin_a, max_bin_b + delta)
            ov_bins = ov_end - ov_start + 1
            if ov_bins < req_matched:
                continue

            b_shifted = bins_b + delta
            in_ov_b = (b_shifted >= 0) & (b_shifted <= max_bin_a)
            n_b_ov = int(np.count_nonzero(in_ov_b))
            if n_b_ov < req_matched:
                continue

            n_a_ov = int(np.count_nonzero((bins_a >= ov_start) & (bins_a <= ov_end)))
            if n_a_ov < req_matched:
                continue

            ov_active_min = min(n_a_ov, n_b_ov)
            coverage = ov_active_min / float(max(1, shorter_active))
            ov_span_sec = ov_bins / self.target_fps
            if (
                coverage < self.min_subclip_coverage
                and ov_span_sec < self.min_standalone_subclip_sec
            ):
                continue

            tb = b_shifted[in_ov_b]
            hb = hashes_b[in_ov_b]

            # Exact bin check
            pen_best = np.full(len(tb), 99, dtype=np.int16)
            raw_best = np.full(len(tb), 64, dtype=np.int16)

            v0 = slot_valid_a[tb]
            if np.any(v0):
                d0 = _array_hamming(slot_hash_a[tb[v0]], hb[v0]).astype(np.int16)
                pen_best[v0] = d0
                raw_best[v0] = d0

            # Neighbor -1 bin (+1 bit tie-break penalty so exact shift beats ±1 shift)
            tb_m1 = tb - 1
            vm1 = (tb_m1 >= 0) & slot_valid_a[np.maximum(0, tb_m1)]
            if np.any(vm1):
                dm1 = _array_hamming(slot_hash_a[tb_m1[vm1]], hb[vm1]).astype(np.int16)
                better = (dm1 <= self.max_hamming) & ((dm1 + 1) < pen_best[vm1])
                if np.any(better):
                    idx_vm1 = np.flatnonzero(vm1)[better]
                    pen_best[idx_vm1] = dm1[better] + 1
                    raw_best[idx_vm1] = dm1[better]

            # Neighbor +1 bin
            tb_p1 = tb + 1
            vp1 = (tb_p1 <= max_bin_a) & slot_valid_a[np.minimum(max_bin_a, tb_p1)]
            if np.any(vp1):
                dp1 = _array_hamming(slot_hash_a[tb_p1[vp1]], hb[vp1]).astype(np.int16)
                better = (dp1 <= self.max_hamming) & ((dp1 + 1) < pen_best[vp1])
                if np.any(better):
                    idx_vp1 = np.flatnonzero(vp1)[better]
                    pen_best[idx_vp1] = dp1[better] + 1
                    raw_best[idx_vp1] = dp1[better]

            matched_mask = raw_best <= self.max_hamming
            matched = int(np.count_nonzero(matched_mask))
            if matched < req_matched:
                continue

            denom = max(float(matched), 0.5 * float(n_a_ov + n_b_ov))
            match_ratio = matched / denom
            if match_ratio < self.min_stage1_score:
                continue

            mean_ham = float(np.mean(raw_best[matched_mask]))
            mean_pen = float(np.mean(pen_best[matched_mask]))
            ham_quality = 1.0 - (mean_ham / 64.0)
            score = match_ratio * (0.85 + 0.15 * ham_quality)
            if score < self.min_stage1_score:
                continue

            dur_hi = max(item_a.duration_sec, item_b.duration_sec, 0.5)
            dur_lo = max(min(item_a.duration_sec, item_b.duration_sec), 0.5)
            is_subclip = (dur_lo / dur_hi) < 0.35

            rank_key = (round(score, 5), matched, -mean_pen)
            if rank_key > best_rank_key:
                best_rank_key = rank_key
                best_result = MatchResult(
                    item_a_id=id_a,
                    item_b_id=id_b,
                    path_a=item_a.path,
                    path_b=item_b.path,
                    offset_sec=round(delta / self.target_fps, 4),
                    stage1_score=round(score, 4),
                    matched_frames=matched,
                    overlap_frames=int(round(denom)),
                    mean_hamming=round(mean_ham, 3),
                    final_confidence=round(score, 4),
                    is_subclip=is_subclip,
                )

        return best_result
