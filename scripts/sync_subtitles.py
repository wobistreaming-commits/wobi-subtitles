"""
Offline/CI subtitle synchronization & Quality Gate verification for Wobi.

Supports:
  1. ALASS CLI (`alass-cli` / `alass`) when present on PATH against an authorized
     reference `.vtt` or media file.
  2. FFsubsync CLI (`ffsubsync`) when present on PATH against authorized media.
  3. Deterministic Python 1-to-1 monotonic reference-track aligner + Quality Gate
     scoring (`STRONG_AUTO_APPLY` | `NEEDS_REVIEW` | `REJECT` | `UNSYNCED`).

Never promotes `NEEDS_REVIEW` or `REJECT` results as automatically applied.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from vtt_utils import VttCue, parse_vtt  # noqa: E402

MATCH_TOLERANCE_MS = 850
MAX_OFFSET_MS = 180_000


@dataclass
class GateMetrics:
    offset_ms: int
    confidence: float
    matched_pairs: int
    median_residual_ms: int
    covered_segments: int
    monotonic_unique_ratio: float
    missing_dialogue_ratio: float
    runner_up_margin: float
    verdict: str  # STRONG_AUTO_APPLY | NEEDS_REVIEW | REJECT
    engine: str


def format_timestamp_ms(ms: int) -> str:
    clamped = max(0, int(ms))
    hours = clamped // 3_600_000
    rem = clamped % 3_600_000
    minutes = rem // 60_000
    rem %= 60_000
    seconds = rem // 1000
    millis = rem % 1000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def render_vtt_with_offset(header: str, cues: Sequence[VttCue], offset_ms: int) -> str:
    clean_header = header.strip() if header.strip().upper().startswith("WEBVTT") else "WEBVTT"
    out_lines: List[str] = [clean_header, ""]
    for cue in cues:
        start = max(0, cue.start_ms + offset_ms)
        end = max(start + 150, cue.end_ms + offset_ms)
        settings = cue.settings or ""
        if cue.cue_id:
            out_lines.append(cue.cue_id)
        out_lines.append(f"{format_timestamp_ms(start)} --> {format_timestamp_ms(end)}{settings}")
        out_lines.append(cue.text)
        out_lines.append("")
    return "\n".join(out_lines).rstrip() + "\n"


def _evaluate_monotonic_match(
    target_cues: Sequence[VttCue],
    ref_cues: Sequence[VttCue],
    offset_ms: int,
) -> Tuple[int, int, int]:
    """
    Strict 1-to-1 monotonic cue matching between shifted target cues and sorted ref cues.
    Returns (matched_pairs, median_abs_residual_ms, covered_segments_out_of_3).
    """
    if not target_cues or not ref_cues:
        return 0, 9999, 0

    ref_starts = [c.start_ms for c in ref_cues]
    matched_residuals: List[int] = []
    min_ref_idx = 0
    covered_thirds = [False, False, False]
    min_s = ref_starts[0]
    span = max(1, ref_starts[-1] - min_s)

    for cue in target_cues:
        if min_ref_idx >= len(ref_starts):
            break
        shifted = cue.start_ms + offset_ms
        pos = bisect.bisect_left(ref_starts, shifted, lo=min_ref_idx)

        best_idx = -1
        best_dist = MATCH_TOLERANCE_MS + 1
        for candidate_idx in (pos - 1, pos):
            if min_ref_idx <= candidate_idx < len(ref_starts):
                dist = abs(ref_starts[candidate_idx] - shifted)
                if dist < best_dist:
                    best_dist = dist
                    best_idx = candidate_idx

        if best_idx >= 0:
            matched_residuals.append(best_dist)
            min_ref_idx = best_idx + 1
            bucket = min(2, max(0, ((ref_starts[best_idx] - min_s) * 3) // (span + 1)))
            covered_thirds[bucket] = True

    if not matched_residuals:
        return 0, 9999, 0

    median_res = int(statistics.median(matched_residuals))
    return len(matched_residuals), median_res, sum(1 for x in covered_thirds if x)


def align_cues_to_reference(
    target_cues: Sequence[VttCue],
    ref_cues: Sequence[VttCue],
    engine_label: str = "reference-vtt",
) -> GateMetrics:
    if len(target_cues) < 6 or len(ref_cues) < 6:
        return GateMetrics(
            offset_ms=0,
            confidence=0.0,
            matched_pairs=0,
            median_residual_ms=9999,
            covered_segments=0,
            monotonic_unique_ratio=0.0,
            missing_dialogue_ratio=1.0,
            runner_up_margin=1.0,
            verdict="REJECT",
            engine=engine_label,
        )

    sampled_target = list(target_cues[:240]) if len(target_cues) <= 240 else [
        target_cues[int(i * (len(target_cues) - 1) / 239)] for i in range(240)
    ]
    sorted_ref = sorted(ref_cues, key=lambda c: c.start_ms)

    # Coarse histogram binning over [-180s..+180s] using 200ms bins
    bins: Dict[int, int] = {}
    ref_sample = sorted_ref[:300]
    for tc in sampled_target[:120]:
        for rc in ref_sample:
            diff = rc.start_ms - tc.start_ms
            if -MAX_OFFSET_MS <= diff <= MAX_OFFSET_MS:
                b = round(diff / 200.0) * 200
                bins[b] = bins.get(b, 0) + 1

    top_bins = sorted(bins.items(), key=lambda kv: -kv[1])[:5]
    if not top_bins:
        top_bins = [(0, 0)]

    best_offset = 0
    best_matches = 0
    best_median = 9999
    best_covered = 0
    best_conf = 0.0

    for coarse_off, _ in top_bins:
        # Fine search around coarse peak in 50ms steps
        for delta in range(-300, 350, 50):
            cand_off = coarse_off + delta
            matches, median_res, covered = _evaluate_monotonic_match(sampled_target, sorted_ref, cand_off)
            ratio = matches / max(1, len(sampled_target))
            if ratio > best_conf or (abs(ratio - best_conf) < 1e-4 and median_res < best_median):
                best_conf = ratio
                best_offset = cand_off
                best_matches = matches
                best_median = median_res
                best_covered = covered

    monotonic_ratio = best_matches / max(1, len(sampled_target))
    missing_ratio = max(0.0, 1.0 - best_conf)

    if best_matches < 6 or best_conf < 0.40:
        verdict = "REJECT"
    elif (
        best_covered >= 2
        and best_median <= 380
        and monotonic_ratio >= 0.35
        and missing_ratio <= 0.50
    ):
        verdict = "STRONG_AUTO_APPLY"
    else:
        verdict = "NEEDS_REVIEW"

    return GateMetrics(
        offset_ms=best_offset,
        confidence=round(best_conf, 4),
        matched_pairs=best_matches,
        median_residual_ms=best_median,
        covered_segments=best_covered,
        monotonic_unique_ratio=round(monotonic_ratio, 4),
        missing_dialogue_ratio=round(missing_ratio, 4),
        runner_up_margin=1.0,
        verdict=verdict,
        engine=engine_label,
    )


def _try_alass_sync(ref_path: Path, in_vtt: Path, out_vtt: Path) -> Optional[str]:
    alass_bin = shutil.which("alass-cli") or shutil.which("alass")
    if not alass_bin:
        return None
    try:
        proc = subprocess.run(
            [alass_bin, str(ref_path), str(in_vtt), str(out_vtt)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode == 0 and out_vtt.exists() and out_vtt.stat().st_size > 20:
            return "alass-cli"
    except Exception:
        return None
    return None


def _try_ffsubsync(ref_media: str, in_vtt: Path, out_vtt: Path) -> Optional[str]:
    ffs_bin = shutil.which("ffsubsync")
    if not ffs_bin or not ref_media:
        return None
    try:
        proc = subprocess.run(
            [ffs_bin, ref_media, "-i", str(in_vtt), "-o", str(out_vtt), "--vad", "webrtc"],
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        if proc.returncode == 0 and out_vtt.exists() and out_vtt.stat().st_size > 20:
            return "ffsubsync"
    except Exception:
        return None
    return None


def sync_directory_with_reference(
    sub_dir: Path,
    ref_vtt_path: Optional[Path] = None,
    ref_media: str = "",
    dry_run: bool = False,
) -> Dict[str, object]:
    manifest_path = sub_dir / "manifest.json"
    if not manifest_path.exists():
        return {"dir": str(sub_dir), "status": "SKIPPED_NO_MANIFEST"}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_status = str(manifest.get("status", "")).strip().lower()
    if manifest_status and manifest_status not in ("completed", "ready", "done"):
        return {"dir": str(sub_dir), "status": f"SKIPPED_STATUS_{manifest_status.upper()}"}

    candidates = [
        c
        for c in (manifest.get("candidates") or [])
        if isinstance(c, dict)
        and not c.get("is_progressive")
        and str(c.get("file", "")).lower().endswith(".vtt")
    ]
    if not candidates:
        return {"dir": str(sub_dir), "status": "SKIPPED_EMPTY_CANDIDATES"}

    local_ref_vtt = ref_vtt_path if (ref_vtt_path and ref_vtt_path.exists()) else (sub_dir / "reference.vtt")
    has_ref_vtt = local_ref_vtt.exists()

    if not has_ref_vtt and not ref_media:
        for cand in candidates:
            cand.setdefault("sync_status", "UNSYNCED")
        if not dry_run:
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return {"dir": str(sub_dir), "status": "UNSYNCED"}

    ref_cues: List[VttCue] = []
    if has_ref_vtt:
        _, ref_cues = parse_vtt(local_ref_vtt.read_text(encoding="utf-8"))

    metrics_by_id: Dict[str, GateMetrics] = {}
    synced_text_by_id: Dict[str, str] = {}

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        for cand in candidates:
            cid = str(cand.get("id", cand.get("file", "")))
            vtt_file = sub_dir / str(cand.get("file", ""))
            if not vtt_file.exists():
                continue

            raw_text = vtt_file.read_text(encoding="utf-8")
            header, cues = parse_vtt(raw_text)
            tmp_out = tmp / f"{cid}.vtt"
            used_engine = "reference-vtt"

            if ref_media:
                cli_engine = _try_alass_sync(Path(ref_media), vtt_file, tmp_out) if Path(ref_media).exists() else None
                if not cli_engine:
                    cli_engine = _try_ffsubsync(ref_media, vtt_file, tmp_out)
                if cli_engine:
                    used_engine = cli_engine

            if has_ref_vtt and used_engine == "reference-vtt":
                cli_alass = _try_alass_sync(local_ref_vtt, vtt_file, tmp_out)
                if cli_alass:
                    used_engine = cli_alass

            if tmp_out.exists() and tmp_out.stat().st_size > 20 and ref_cues:
                _, aligned_cues = parse_vtt(tmp_out.read_text(encoding="utf-8"))
                metrics = align_cues_to_reference(aligned_cues, ref_cues, engine_label=used_engine)
                metrics_by_id[cid] = metrics
                synced_text_by_id[cid] = tmp_out.read_text(encoding="utf-8")
            elif ref_cues:
                metrics = align_cues_to_reference(cues, ref_cues, engine_label="reference-vtt")
                metrics_by_id[cid] = metrics
                synced_text_by_id[cid] = render_vtt_with_offset(header, cues, metrics.offset_ms)

    # Tournament runner-up margin across usable candidates
    usable = sorted(
        [(cid, m) for cid, m in metrics_by_id.items() if m.verdict != "REJECT"],
        key=lambda item: (item[1].verdict == "STRONG_AUTO_APPLY", item[1].confidence),
        reverse=True,
    )
    if len(usable) >= 2:
        top_cid, top_m = usable[0]
        runner_margin = max(0.0, top_m.confidence - usable[1][1].confidence)
        top_m.runner_up_margin = round(runner_margin, 4)
        if top_m.verdict == "STRONG_AUTO_APPLY" and runner_margin < 0.02:
            top_m.verdict = "NEEDS_REVIEW"

    applied_count = 0
    review_count = 0
    for cand in candidates:
        cid = str(cand.get("id", cand.get("file", "")))
        m = metrics_by_id.get(cid)
        if not m:
            cand["sync_status"] = "UNSYNCED"
            continue

        cand["sync_status"] = m.verdict
        cand["sync_offset_ms"] = m.offset_ms
        cand["sync_confidence"] = m.confidence
        cand["sync_median_residual_ms"] = m.median_residual_ms
        cand["sync_covered_segments"] = m.covered_segments
        cand["sync_runner_up_margin"] = m.runner_up_margin
        cand["sync_engine"] = m.engine

        if m.verdict == "STRONG_AUTO_APPLY":
            applied_count += 1
            if not dry_run and cid in synced_text_by_id:
                vtt_file = sub_dir / str(cand.get("file", ""))
                vtt_file.write_text(synced_text_by_id[cid], encoding="utf-8")
        elif m.verdict == "NEEDS_REVIEW":
            review_count += 1

    if not dry_run:
        manifest["updated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    return {
        "dir": str(sub_dir),
        "status": "SYNCED" if applied_count > 0 else ("NEEDS_REVIEW" if review_count > 0 else "REJECT"),
        "applied_count": applied_count,
        "review_count": review_count,
    }


def discover_sync_targets(repo_root: Path, explicit_target: str = "") -> List[Path]:
    if explicit_target:
        p = (repo_root / explicit_target).resolve()
        if p.is_file():
            return [p.parent]
        if p.is_dir():
            return [p]
        return []

    found: List[Path] = []
    for base_name in ("movies", "tv"):
        base_dir = repo_root / base_name
        if not base_dir.exists():
            continue
        for ref_file in sorted(base_dir.rglob("reference.vtt")):
            if (ref_file.parent / "manifest.json").exists():
                found.append(ref_file.parent)
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description="Wobi Subtitle Sync & Quality Gate Verifier")
    parser.add_argument("--repo-root", default=".", help="Path to wobi-subtitles repo root")
    parser.add_argument("--target-path", default=os.environ.get("WOBI_TARGET_PATH", ""))
    parser.add_argument("--reference-vtt", default=os.environ.get("WOBI_REFERENCE_VTT", ""))
    parser.add_argument("--reference-media", default=os.environ.get("WOBI_REFERENCE_MEDIA", ""))
    parser.add_argument("--dry-run", action="store_true", default=os.environ.get("WOBI_DRY_RUN", "").lower() == "true")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    ref_vtt = Path(args.reference_vtt).resolve() if args.reference_vtt else None
    targets = discover_sync_targets(repo_root, args.target_path)
    if not targets:
        print("No subtitle directories with reference.vtt or explicit target_path found; nothing to do.")
        return 0

    for target_dir in targets:
        summary = sync_directory_with_reference(
            sub_dir=target_dir,
            ref_vtt_path=ref_vtt,
            ref_media=args.reference_media,
            dry_run=args.dry_run,
        )
        print(json.dumps(summary))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
