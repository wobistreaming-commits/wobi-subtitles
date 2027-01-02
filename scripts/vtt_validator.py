"""Strict WebVTT validation, word-to-cue grouping, overlap deduplication, and v2 manifest helpers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_VTT_BYTES = 1_000_000
MAX_VTT_CUES = 10_000
MAX_CUE_CHARS_PER_LINE = 42
MAX_CUE_DURATION_MS = 6_500
MAX_CUE_GAP_MS = 1_200

_TIME_LINE_RE = re.compile(
    r"^\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})\.(\d{3})(?:\s.*)?$"
)


@dataclass(frozen=True)
class VttCue:
    start_ms: int
    end_ms: int
    lines: Tuple[str, ...]


@dataclass(frozen=True)
class WordToken:
    text: str
    start_ms: int
    end_ms: int


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_ms(h: Optional[str], m: str, s: str, ms: str) -> int:
    hours = int(h) if h else 0
    return ((hours * 3600) + (int(m) * 60) + int(s)) * 1000 + int(ms)


def format_vtt_time(ms: int) -> str:
    safe = max(0, int(ms))
    hours = safe // 3_600_000
    mins = (safe % 3_600_000) // 60_000
    secs = (safe % 60_000) // 1000
    millis = safe % 1000
    return f"{hours:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def _wrap_two_lines(text: str, max_chars: int = MAX_CUE_CHARS_PER_LINE) -> Tuple[str, ...]:
    cleaned = " ".join(text.split())
    if not cleaned:
        return ()
    if len(cleaned) <= max_chars:
        return (cleaned,)
    mid = len(cleaned) // 2
    split_pos = cleaned.rfind(" ", 0, max_chars + 1)
    if split_pos <= 0:
        split_pos = cleaned.find(" ", mid)
    if split_pos <= 0:
        return (cleaned,)
    first = cleaned[:split_pos].strip()
    second = cleaned[split_pos + 1 :].strip()
    return (first, second) if second else (first,)


def group_words_into_cues(
    words: Sequence[WordToken],
    *,
    max_chars: int = MAX_CUE_CHARS_PER_LINE * 2,
    max_duration_ms: int = MAX_CUE_DURATION_MS,
    max_gap_ms: int = MAX_CUE_GAP_MS,
) -> List[VttCue]:
    """Group committed ASR word timestamps into readable, monotonic 1-2 line WebVTT cues."""
    if not words:
        return []
    ordered = sorted(
        (
            WordToken(
                text=w.text.strip(),
                start_ms=max(0, int(w.start_ms)),
                end_ms=max(int(w.start_ms) + 80, int(w.end_ms)),
            )
            for w in words
            if w.text and w.text.strip()
        ),
        key=lambda w: (w.start_ms, w.end_ms),
    )
    if not ordered:
        return []

    cues: List[VttCue] = []
    bucket: List[WordToken] = []

    def _flush() -> None:
        if not bucket:
            return
        text = " ".join(tok.text for tok in bucket)
        wrapped = _wrap_two_lines(text)
        if not wrapped:
            bucket.clear()
            return
        start_ms = bucket[0].start_ms
        if cues and start_ms < cues[-1].start_ms:
            start_ms = cues[-1].start_ms
        end_ms = max(start_ms + 250, bucket[-1].end_ms)
        cues.append(VttCue(start_ms=start_ms, end_ms=end_ms, lines=wrapped))
        bucket.clear()

    for tok in ordered:
        if not bucket:
            bucket.append(tok)
            continue
        cur_text_len = sum(len(x.text) for x in bucket) + len(bucket)
        gap_ms = tok.start_ms - bucket[-1].end_ms
        span_ms = tok.end_ms - bucket[0].start_ms
        prev_ended_sentence = bucket[-1].text.endswith((".", "!", "?"))
        if (
            gap_ms > max_gap_ms
            or span_ms > max_duration_ms
            or cur_text_len + len(tok.text) > max_chars
            or (prev_ended_sentence and cur_text_len >= 18)
        ):
            _flush()
        bucket.append(tok)
    _flush()

    # Clamp overlaps while preserving strictly monotonic starts
    normalized: List[VttCue] = []
    for cue in cues:
        if normalized and cue.start_ms < normalized[-1].end_ms:
            prev = normalized[-1]
            clamped_end = max(prev.start_ms + 120, cue.start_ms - 10)
            normalized[-1] = VttCue(prev.start_ms, clamped_end, prev.lines)
            safe_start = max(cue.start_ms, normalized[-1].start_ms)
            safe_end = max(safe_start + 120, cue.end_ms)
            normalized.append(VttCue(safe_start, safe_end, cue.lines))
        else:
            normalized.append(cue)
    return normalized


def parse_and_validate_vtt(
    raw_vtt: str,
    *,
    max_duration_ms: Optional[int] = None,
    expected_sha256: Optional[str] = None,
) -> Tuple[List[VttCue], str, str]:
    """Validate UTF-8 WebVTT text and return (cues, normalized_vtt, sha256_hex).

    Raises ValueError with an explicit error code on any invalid payload.
    """
    encoded = raw_vtt.encode("utf-8")
    if not encoded or len(encoded) > MAX_VTT_BYTES:
        raise ValueError("INVALID_VTT_SIZE")
    if b"\x00" in encoded[:2048]:
        raise ValueError("BINARY_VTT_REJECTED")

    normalized = raw_vtt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or not lines[0].strip().startswith("WEBVTT"):
        raise ValueError("MISSING_WEBVTT_HEADER")

    cues: List[VttCue] = []
    last_start_ms = -1
    i = 1
    while i < len(lines):
        trimmed = lines[i].strip()
        if not trimmed:
            i += 1
            continue
        if trimmed.startswith(("NOTE", "STYLE", "REGION")):
            while i < len(lines) and lines[i].strip():
                i += 1
            continue

        match = _TIME_LINE_RE.match(trimmed)
        if match is None and i + 1 < len(lines):
            next_match = _TIME_LINE_RE.match(lines[i + 1].strip())
            if next_match is not None:
                match = next_match
                i += 1
        if match is None:
            raise ValueError("MALFORMED_VTT_CUE")

        start_ms = _parse_ms(match.group(1), match.group(2), match.group(3), match.group(4))
        end_ms = _parse_ms(match.group(5), match.group(6), match.group(7), match.group(8))
        if end_ms <= start_ms:
            raise ValueError("INVALID_CUE_RANGE")
        if start_ms < last_start_ms:
            raise ValueError("NON_MONOTONIC_TIMESTAMPS")
        if max_duration_ms is not None and end_ms > max_duration_ms + 10_000:
            raise ValueError("CUE_EXCEEDS_DURATION_BOUND")

        last_start_ms = start_ms
        i += 1
        text_lines: List[str] = []
        while i < len(lines) and lines[i].strip():
            text_lines.append(lines[i].strip())
            i += 1
        if not text_lines:
            raise ValueError("EMPTY_CUE_TEXT")

        cues.append(VttCue(start_ms=start_ms, end_ms=end_ms, lines=tuple(text_lines)))
        if len(cues) > MAX_VTT_CUES:
            raise ValueError("EXCESSIVE_CUE_COUNT")

    digest = sha256_hex(normalized)
    if expected_sha256 is not None and digest != expected_sha256.lower():
        raise ValueError("CHECKSUM_MISMATCH")

    return cues, normalized, digest


def build_vtt(cues: Sequence[VttCue]) -> str:
    """Serialize validated cues into canonical WebVTT."""
    out = ["WEBVTT", ""]
    for cue in cues:
        out.append(f"{format_vtt_time(cue.start_ms)} --> {format_vtt_time(cue.end_ms)}")
        out.extend(cue.lines)
        out.append("")
    return "\n".join(out)


def merge_chunk_cues_with_overlap_dedupe(
    chunk_cue_lists: Sequence[Sequence[VttCue]],
    *,
    overlap_tolerance_ms: int = 800,
) -> List[VttCue]:
    """Merge progressive overlapping chunk cues while dropping boundary duplicates."""
    merged: List[VttCue] = []
    all_cues: List[VttCue] = [cue for cues in chunk_cue_lists for cue in cues]
    all_cues.sort(key=lambda c: (c.start_ms, c.end_ms))

    for cue in all_cues:
        norm_text = " ".join(cue.lines).strip().lower()
        if not norm_text:
            continue
        is_dup = False
        for prev in reversed(merged[-6:]):
            prev_text = " ".join(prev.lines).strip().lower()
            if prev_text == norm_text and abs(cue.start_ms - prev.start_ms) <= overlap_tolerance_ms:
                is_dup = True
                break
        if not is_dup:
            merged.append(cue)
    return merged


def compute_coverage_ratio(
    completed_ranges: Sequence[Tuple[int, int]],
    total_duration_ms: int,
) -> float:
    """Compute union-merged range coverage ratio in [0.0, 1.0]."""
    if total_duration_ms <= 0 or not completed_ranges:
        return 0.0
    intervals = sorted(
        (max(0, s), min(total_duration_ms, e))
        for s, e in completed_ranges
        if e > s
    )
    if not intervals:
        return 0.0
    cur_start, cur_end = intervals[0]
    covered = 0
    for s, e in intervals[1:]:
        if s <= cur_end:
            cur_end = max(cur_end, e)
        else:
            covered += cur_end - cur_start
            cur_start, cur_end = s, e
    covered += cur_end - cur_start
    return max(0.0, min(1.0, covered / float(total_duration_ms)))


def build_v2_manifest_dict(
    *,
    asset_key: str,
    content_type: str,
    tmdb_id: int,
    season: Optional[int],
    episode: Optional[int],
    language: str,
    model_version: str,
    status: str,
    duration_ms: Optional[int],
    coverage_ratio: float,
    completed_ranges: Sequence[Tuple[int, int]],
    chunks: Sequence[Dict[str, Any]],
    repo: str,
    branch: str,
    manifest_path: str,
    final_vtt_path: Optional[str] = None,
    checksum_sha256: Optional[str] = None,
    total_cues: int = 0,
) -> Dict[str, Any]:
    """Build Wobi schema_version=2 manifest consumed by Android SharedSubtitleRepository."""
    raw_base = f"https://raw.githubusercontent.com/{repo}/{branch}" if repo else ""
    final_url = f"{raw_base}/{final_vtt_path}" if (raw_base and final_vtt_path) else None
    manifest_url = f"{raw_base}/{manifest_path}" if raw_base else ""

    enriched_chunks: List[Dict[str, Any]] = []
    for c in chunks:
        vtt_path = str(c.get("vtt_path", ""))
        enriched_chunks.append(
            {
                "chunk_index": int(c.get("chunk_index", 0)),
                "start_ms": int(c.get("start_ms", 0)),
                "end_ms": int(c.get("end_ms", 0)),
                "state": str(c.get("state", "completed")),
                "vtt_path": vtt_path,
                "url": f"{raw_base}/{vtt_path}" if (raw_base and vtt_path) else "",
                "checksum_sha256": str(c.get("checksum_sha256", "")),
                "cue_count": int(c.get("cue_count", 0)),
            }
        )

    candidates: List[Dict[str, Any]] = []
    if final_vtt_path and final_url:
        candidates.append(
            {
                "id": f"{asset_key}_full",
                "file": "full.vtt",
                "url": final_url,
                "raw_url": final_url,
                "language": language,
                "label": f"{language.upper()} · TinyASR",
                "source_tag": "TinyASR",
                "cue_count": int(total_cues),
                "checksum_sha256": checksum_sha256,
                "status": status,
            }
        )
    elif enriched_chunks:
        candidates.append(
            {
                "id": f"{asset_key}_progressive",
                "file": "manifest.json",
                "url": manifest_url,
                "raw_url": manifest_url,
                "language": language,
                "label": f"{language.upper()} · Generating…",
                "source_tag": "TinyASR",
                "cue_count": int(total_cues),
                "status": status,
                "is_progressive": True,
            }
        )

    return {
        "schema_version": 2,
        "asset_key": asset_key,
        "type": content_type,
        "tmdb_id": int(tmdb_id),
        "season": int(season) if content_type == "tv" and season is not None else None,
        "episode": int(episode) if content_type == "tv" and episode is not None else None,
        "language": language,
        "model_version": model_version,
        "status": status,
        "duration_ms": int(duration_ms) if duration_ms is not None else None,
        "coverage_ratio": round(max(0.0, min(1.0, float(coverage_ratio))), 4),
        "completed_ranges": [[int(s), int(e)] for s, e in completed_ranges],
        "final_vtt_path": final_vtt_path,
        "final_vtt_url": final_url,
        "checksum_sha256": checksum_sha256,
        "manifest_url": manifest_url,
        "chunks": enriched_chunks,
        "candidates": candidates,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
