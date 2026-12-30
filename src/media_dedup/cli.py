from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sys
import time

from media_dedup.aligner import TemporalAligner
from media_dedup.pipeline import DedupConfig, DedupPipeline, PipelineResult, _extract_worker
from media_dedup.safety import assert_path_outside_source
from media_dedup.storage import SQLiteStorage


def _get_peak_rss_mb() -> float:
    """Query OS peak Working Set / RSS in MB (Windows PSAPI + POSIX fallback)."""
    if sys.platform == "win32":
        from ctypes import wintypes
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        get_proc = ctypes.windll.kernel32.GetCurrentProcess
        get_proc.restype = wintypes.HANDLE
        get_mem = ctypes.windll.psapi.GetProcessMemoryInfo
        get_mem.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        get_mem.restype = wintypes.BOOL
        handle = get_proc()
        if get_mem(handle, ctypes.byref(pmc), pmc.cb):
            return round(pmc.PeakWorkingSetSize / (1024.0 * 1024.0), 2)
    else:
        try:
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF)
            return round(ru.ru_maxrss / 1024.0, 2)
        except Exception:
            pass
    return 0.0


def _result_to_dict(res: PipelineResult) -> dict:
    return {
        "summary": {
            "source_dir": res.source_dir,
            "total_scanned": res.total_scanned,
            "cached_count": res.cached_count,
            "newly_extracted": res.newly_extracted,
            "ok_count": res.ok_count,
            "empty_count": res.empty_count,
            "corrupt_count": res.corrupt_count,
            "candidate_pairs_count": res.candidate_pairs_count,
            "stage1_matches_count": res.stage1_matches_count,
            "stage2_verified_count": res.stage2_verified_count,
            "verified_matches_count": len(res.matches),
            "clusters_count": len(res.clusters),
            "subclip_matches_count": len(res.subclip_matches),
            "timings_sec": res.timings_sec,
            "peak_rss_mb": _get_peak_rss_mb(),
        },
        "clusters": [
            {
                "cluster_id": c.cluster_id,
                "canonical_path": c.canonical_path,
                "members": c.member_paths,
                "pairs": [
                    {
                        "path_a": m.path_a,
                        "path_b": m.path_b,
                        "offset_sec": m.offset_sec,
                        "stage1_score": m.stage1_score,
                        "stage2_cosine": m.stage2_cosine,
                        "final_confidence": m.final_confidence,
                        "matched_frames": m.matched_frames,
                        "mean_hamming": m.mean_hamming,
                    }
                    for m in c.matches
                ],
            }
            for c in res.clusters
        ],
        "subclips": [
            {
                "path_a": m.path_a,
                "path_b": m.path_b,
                "offset_sec": m.offset_sec,
                "stage1_score": m.stage1_score,
                "stage2_cosine": m.stage2_cosine,
                "final_confidence": m.final_confidence,
            }
            for m in res.subclip_matches
        ],
    }


def _render_markdown_report(res: PipelineResult) -> str:
    lines = [
        "# Media-Dedup Report",
        "",
        f"- **Source Directory (Read-Only):** `{res.source_dir}`",
        f"- **Total Scanned:** `{res.total_scanned}` (`{res.ok_count}` active, `{res.empty_count}` blank, `{res.corrupt_count}` corrupt/empty)",
        f"- **Cache Hits / Newly Extracted:** `{res.cached_count}` / `{res.newly_extracted}`",
        f"- **FAISS Candidate Pairs:** `{res.candidate_pairs_count}`",
        f"- **Stage 1 Aligned Pairs:** `{res.stage1_matches_count}`",
        f"- **Stage 2 ONNX Verifications:** `{res.stage2_verified_count}`",
        f"- **Duplicate Clusters Found:** `{len(res.clusters)}` (covering `{sum(len(c.member_paths) for c in res.clusters)}` files)",
        f"- **Compilation Subclip Matches:** `{len(res.subclip_matches)}`",
        f"- **Timings (sec):** `{json.dumps(res.timings_sec)}`",
        "",
        "---",
        "",
        "## Duplicate Clusters",
        "",
    ]
    if not res.clusters:
        lines.append("_No duplicate clusters found._")
    else:
        for c in res.clusters:
            lines.append(f"### Cluster #{c.cluster_id} ({len(c.member_paths)} items)")
            lines.append(f"- **Canonical:** `{c.canonical_path}`")
            for p in c.member_paths:
                if p != c.canonical_path:
                    lines.append(f"  - Duplicate: `{p}`")
            for m in c.matches[:5]:
                s2 = f", onnx={m.stage2_cosine:.3f}" if m.stage2_cosine is not None else ""
                lines.append(
                    f"  - _Match:_ `{Path(m.path_a).name}` ↔ `{Path(m.path_b).name}` "
                    f"(`conf={m.final_confidence:.3f}`, `s1={m.stage1_score:.3f}`{s2}, "
                    f"`offset={m.offset_sec:+.2f}s`, `ham={m.mean_hamming:.1f}`)"
                )
            lines.append("")

    if res.subclip_matches:
        lines.extend(["---", "", "## Subclip / Compilation Matches", ""])
        for m in res.subclip_matches[:100]:
            s2 = f", onnx={m.stage2_cosine:.3f}" if m.stage2_cosine is not None else ""
            lines.append(
                f"- `{Path(m.path_a).name}` ↔ `{Path(m.path_b).name}` "
                f"(`conf={m.final_confidence:.3f}`{s2}, `offset={m.offset_sec:+.2f}s`)"
            )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media-dedup",
        description="Modular near-duplicate & subclip video/image detector (strictly read-only on source media).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # scan
    p_scan = sub.add_parser("scan", help="Decode and cache perceptual hashes into SQLite")
    p_scan.add_argument("source_dir", type=Path)
    p_scan.add_argument("--db", type=Path, required=True)
    p_scan.add_argument("--workers", type=int, default=max(1, min(10, (os.cpu_count() or 4) - 2)))
    p_scan.add_argument("--executor", choices=["auto", "process", "thread"], default="auto")
    p_scan.add_argument("--limit", type=int, default=None)

    # dedup
    p_dedup = sub.add_parser("dedup", help="Run full Stage 1 + Stage 2 deduplication & clustering")
    p_dedup.add_argument("source_dir", type=Path)
    p_dedup.add_argument("--db", type=Path, required=True)
    p_dedup.add_argument("--report-json", type=Path, default=None)
    p_dedup.add_argument("--report-md", type=Path, default=None)
    p_dedup.add_argument("--workers", type=int, default=max(1, min(10, (os.cpu_count() or 4) - 2)))
    p_dedup.add_argument("--executor", choices=["auto", "process", "thread"], default="auto")
    p_dedup.add_argument("--limit", type=int, default=None)
    p_dedup.add_argument("--stage2", choices=["smart", "all", "off"], default="smart")
    p_dedup.add_argument("--max-hamming", type=int, default=12)

    # compare
    p_cmp = sub.add_parser("compare", help="Compare two media files directly")
    p_cmp.add_argument("file_a", type=Path)
    p_cmp.add_argument("file_b", type=Path)
    p_cmp.add_argument("--no-stage2", action="store_true")

    # benchmark
    p_bench = sub.add_parser("benchmark", help="Benchmark throughput (videos/sec) and RAM on N files")
    p_bench.add_argument("source_dir", type=Path)
    p_bench.add_argument("--db", type=Path, required=True)
    p_bench.add_argument("--limit", type=int, default=100)
    p_bench.add_argument("--workers", type=int, default=max(1, min(10, (os.cpu_count() or 4) - 2)))
    p_bench.add_argument("--executor", choices=["auto", "process", "thread"], default="auto")
    p_bench.add_argument("--stage2", choices=["smart", "all", "off"], default="smart")

    # web
    p_web = sub.add_parser("web", help="Launch local Web UI (127.0.0.1) for visual review & safe quarantine")
    p_web.add_argument("source_dir", type=Path)
    p_web.add_argument("--db", type=Path, required=True)
    p_web.add_argument("--quarantine-dir", type=Path, default=None)
    p_web.add_argument("--port", type=int, default=47835)
    p_web.add_argument("--stage2", choices=["smart", "all", "off"], default="smart")
    p_web.add_argument("--strict-readonly", action="store_true", help="Disable unlocking Quarantine Mode")
    p_web.add_argument("--open-browser", action="store_true", help="Open Web UI in default browser")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "scan":
        src = args.source_dir.resolve()
        assert_path_outside_source(args.db, src)
        cfg = DedupConfig(workers=args.workers, executor=args.executor)
        pipe = DedupPipeline(cfg)
        t0 = time.perf_counter()
        with SQLiteStorage(args.db, protected_sources=[src]) as store:
            items, cached, extracted = pipe.extract_and_cache(
                src, store, limit=args.limit
            )
        dt = max(1e-6, time.perf_counter() - t0)
        print(
            json.dumps(
                {
                    "scanned": len(items),
                    "cached": cached,
                    "extracted": extracted,
                    "elapsed_sec": round(dt, 3),
                    "items_per_sec": round(len(items) / dt, 2),
                    "peak_rss_mb": _get_peak_rss_mb(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "dedup":
        src = args.source_dir.resolve()
        assert_path_outside_source(args.db, src)
        if args.report_json:
            assert_path_outside_source(args.report_json, src)
        if args.report_md:
            assert_path_outside_source(args.report_md, src)

        cfg = DedupConfig(
            workers=args.workers,
            executor=args.executor,
            max_hamming=args.max_hamming,
            use_stage2=(args.stage2 != "off"),
            stage2_mode=args.stage2,
        )
        res = DedupPipeline(cfg).run(src, args.db, limit=args.limit)
        payload = _result_to_dict(res)

        if args.report_json:
            args.report_json.parent.mkdir(parents=True, exist_ok=True)
            args.report_json.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if args.report_md:
            args.report_md.parent.mkdir(parents=True, exist_ok=True)
            args.report_md.write_text(_render_markdown_report(res), encoding="utf-8")

        print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
        return 0

    if args.command == "compare":
        fa = str(args.file_a.resolve())
        fb = str(args.file_b.resolve())
        item_a = _extract_worker((fa, 2.0, 8.0, 2400))
        item_b = _extract_worker((fb, 2.0, 8.0, 2400))
        item_a.item_id = 1
        item_b.item_id = 2
        res_m = TemporalAligner(max_hamming=12, target_fps=2.0).align(item_a, item_b)
        if res_m is None:
            print(json.dumps({"match": False}, indent=2))
            return 0
        if not args.no_stage2:
            from media_dedup.vectorizers.onnx_embed import ONNXEmbedder

            cos = ONNXEmbedder().verify_pair(
                fa,
                fb,
                offset_sec=res_m.offset_sec,
                dur_a=item_a.duration_sec,
                dur_b=item_b.duration_sec,
            )
            res_m.stage2_cosine = round(cos, 4)
            res_m.final_confidence = round(0.55 * res_m.stage1_score + 0.45 * cos, 4)
        print(
            json.dumps(
                {
                    "match": res_m.final_confidence >= 0.65,
                    "offset_sec": res_m.offset_sec,
                    "stage1_score": res_m.stage1_score,
                    "stage2_cosine": res_m.stage2_cosine,
                    "final_confidence": res_m.final_confidence,
                    "matched_frames": res_m.matched_frames,
                    "mean_hamming": res_m.mean_hamming,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "benchmark":
        src = args.source_dir.resolve()
        assert_path_outside_source(args.db, src)
        cfg = DedupConfig(
            workers=args.workers,
            executor=args.executor,
            use_stage2=(args.stage2 != "off"),
            stage2_mode=args.stage2,
        )
        t0 = time.perf_counter()
        res = DedupPipeline(cfg).run(src, args.db, limit=args.limit)
        elapsed = max(1e-6, time.perf_counter() - t0)
        ext_sec = max(1e-6, res.timings_sec.get("extract_sec", elapsed))
        stats = {
            "benchmark_files": res.total_scanned,
            "newly_extracted": res.newly_extracted,
            "cached_count": res.cached_count,
            "workers": args.workers,
            "extract_videos_per_sec": round(
                (res.newly_extracted or res.total_scanned) / ext_sec, 2
            ),
            "end_to_end_videos_per_sec": round(res.total_scanned / elapsed, 2),
            "peak_main_rss_mb": _get_peak_rss_mb(),
            "clusters_found": len(res.clusters),
            "corrupt_count": res.corrupt_count,
            "timings_sec": res.timings_sec,
        }
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    if args.command == "web":
        from media_dedup.web.server import create_web_server
        from media_dedup.web.state import WebAppState
        import webbrowser

        state = WebAppState(
            source_dir=args.source_dir,
            db_path=args.db,
            quarantine_dir=args.quarantine_dir,
            strict_readonly=args.strict_readonly,
            stage2_mode=args.stage2,
        )
        httpd, url = create_web_server(state, host="127.0.0.1", port=args.port)
        snap = state.get_snapshot()
        print(
            json.dumps(
                {
                    "status": "listening",
                    "url": url,
                    "source_dir": snap["source_dir"],
                    "quarantine_dir": snap["quarantine_dir"],
                    "strict_readonly": snap["strict_readonly"],
                    "stats": snap["stats"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        if args.open_browser:
            webbrowser.open(url)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
            state.close()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
