"""
Deterministic WebVTT parser, broken-sentence group joiner/splitter,
validator, and Wobi-compatible si/manifest.json generator.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_TIMESTAMP_RE = re.compile(
    r"^(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})(.*)$"
)
_SENTENCE_END_RE = re.compile(r"[.?!…:;\"”'’\]]\s*$")
_SOUND_ONLY_RE = re.compile(r"^[\s♪♫♩♬#*()\[\]\-–—.,!?:;]+$")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_MULTISPACE_RE = re.compile(r"\s+")


@dataclass
class VttCue:
    index: int
    start_raw: str
    end_raw: str
    start_ms: int
    end_ms: int
    settings: str
    text: str
    cue_id: str = ""


@dataclass
class TranslationGroup:
    cue_indices: List[int]
    merged_text: str
    is_sound_only: bool = False


def parse_timestamp_ms(ts: str) -> int:
    """Parse HH:MM:SS.mmm or MM:SS.mmm into milliseconds."""
    parts = ts.strip().split(":")
    if len(parts) == 3:
        hours = int(parts[0])
        minutes = int(parts[1])
        sec_parts = parts[2].split(".")
    elif len(parts) == 2:
        hours = 0
        minutes = int(parts[0])
        sec_parts = parts[1].split(".")
    else:
        return 0
    seconds = int(sec_parts[0])
    millis = int(sec_parts[1].ljust(3, "0")[:3]) if len(sec_parts) > 1 else 0
    return ((hours * 3600) + (minutes * 60) + seconds) * 1000 + millis


def parse_vtt(content: str) -> Tuple[str, List[VttCue]]:
    """
    Parse WebVTT into (header, cues), preserving exact timestamp strings and settings.
    Handles CRLF/LF, BOM, optional cue identifiers, and NOTE blocks safely.
    """
    text = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text.strip())
    if not blocks:
        return "WEBVTT", []

    header = blocks[0].strip()
    if not header.upper().startswith("WEBVTT"):
        header = "WEBVTT"
        cue_blocks = blocks
    else:
        cue_blocks = blocks[1:]

    cues: List[VttCue] = []
    for block in cue_blocks:
        lines = [ln.rstrip() for ln in block.split("\n")]
        if not lines:
            continue
        first = lines[0].strip()
        if first.startswith("NOTE") or first.startswith("STYLE") or first.startswith("REGION"):
            continue

        cue_id = ""
        ts_idx = -1
        for i, line in enumerate(lines):
            if "-->" in line and _TIMESTAMP_RE.match(line.strip()):
                ts_idx = i
                if i > 0:
                    cue_id = lines[0].strip()
                break
        if ts_idx < 0:
            continue

        match = _TIMESTAMP_RE.match(lines[ts_idx].strip())
        if not match:
            continue

        start_raw, end_raw, settings = match.group(1), match.group(2), match.group(3)
        payload = "\n".join(lines[ts_idx + 1 :]).strip()
        if not payload:
            continue

        cues.append(
            VttCue(
                index=len(cues) + 1,
                start_raw=start_raw,
                end_raw=end_raw,
                start_ms=parse_timestamp_ms(start_raw),
                end_ms=parse_timestamp_ms(end_raw),
                settings=settings,
                text=payload,
                cue_id=cue_id,
            )
        )

    return header, cues


def _is_sound_only(text: str) -> bool:
    stripped = _HTML_TAG_RE.sub("", text).strip()
    if not stripped:
        return True
    if _SOUND_ONLY_RE.match(stripped):
        return True
    return False


def _starts_like_continuation(text: str) -> bool:
    clean = _HTML_TAG_RE.sub("", text).lstrip(" \"'“‘([")
    if not clean:
        return False
    # Multi-speaker lines should never be joined across cues.
    if clean.startswith(("-", "–", "—")):
        return False
    return clean[0].islower()


def _ends_mid_sentence(text: str) -> bool:
    clean = _HTML_TAG_RE.sub("", text).strip()
    if not clean:
        return False
    if "\n-" in clean or "\n–" in clean or clean.startswith("-"):
        return False
    return not _SENTENCE_END_RE.search(clean)


def build_translation_groups(
    cues: List[VttCue],
    max_group_cues: int = 3,
    max_gap_ms: int = 1200,
    max_merged_chars: int = 240,
) -> List[TranslationGroup]:
    """
    Join ONLY true mid-sentence split cues (no terminal punctuation + lowercase start
    or tight gap) so sentence-level NMT like NLLB-200 produces much more natural grammar
    without merging unrelated dialogue cues.
    """
    groups: List[TranslationGroup] = []
    i = 0
    while i < len(cues):
        cue = cues[i]
        if _is_sound_only(cue.text):
            groups.append(TranslationGroup(cue_indices=[i], merged_text=cue.text, is_sound_only=True))
            i += 1
            continue

        indices = [i]
        merged_parts = [_MULTISPACE_RE.sub(" ", cue.text).strip()]
        merged_len = len(merged_parts[0])
        j = i + 1

        while j < len(cues) and len(indices) < max_group_cues:
            prev = cues[j - 1]
            nxt = cues[j]
            if _is_sound_only(nxt.text):
                break
            gap = nxt.start_ms - prev.end_ms
            if gap > max_gap_ms or gap < -500:
                break
            if not _ends_mid_sentence(prev.text):
                break
            if not (_starts_like_continuation(nxt.text) or prev.text.rstrip().endswith((",", "..."))):
                break
            nxt_flat = _MULTISPACE_RE.sub(" ", nxt.text).strip()
            if merged_len + 1 + len(nxt_flat) > max_merged_chars:
                break

            indices.append(j)
            merged_parts.append(nxt_flat)
            merged_len += 1 + len(nxt_flat)
            j += 1

        groups.append(
            TranslationGroup(
                cue_indices=indices,
                merged_text=" ".join(merged_parts),
                is_sound_only=False,
            )
        )
        i = j

    return groups


def split_translation_proportionally(
    translated: str,
    original_texts: List[str],
) -> List[str]:
    """
    Split a merged translated sentence back across its original cue count using
    character-length ratios, preferring clean word and punctuation boundaries.
    """
    count = len(original_texts)
    if count <= 1:
        return [translated.strip()]

    flat = _MULTISPACE_RE.sub(" ", translated).strip()
    if not flat:
        return [""] * count

    words = flat.split(" ")
    if len(words) < count:
        # Fewer words than cues: place text in first cues, keep remaining short/blank safely.
        out = [w for w in words]
        while len(out) < count:
            out.append("")
        return out

    # Compute target cumulative weights from original English cue lengths.
    weights = [max(1, len(_HTML_TAG_RE.sub("", t).strip())) for t in original_texts]
    total_weight = float(sum(weights))
    total_words = len(words)

    pieces: List[str] = []
    cursor = 0
    for idx in range(count - 1):
        remaining_slots = count - idx - 1
        target_ratio = sum(weights[: idx + 1]) / total_weight
        ideal_end = int(round(target_ratio * total_words))
        min_end = cursor + 1
        max_end = total_words - remaining_slots
        ideal_end = max(min_end, min(max_end, ideal_end))

        # Nudge slightly toward nearby comma/clause punctuation for cleaner reading flow.
        best_end = ideal_end
        for delta in (0, -1, 1, -2, 2):
            cand = ideal_end + delta
            if min_end <= cand <= max_end and words[cand - 1].endswith((",", ";", ":", "—", "–", "-", "…")):
                best_end = cand
                break

        pieces.append(" ".join(words[cursor:best_end]).strip())
        cursor = best_end

    pieces.append(" ".join(words[cursor:]).strip())
    return pieces


def build_vtt(header: str, cues: List[VttCue], translated_texts: List[str]) -> str:
    """Rebuild WebVTT with exact original timestamps and cue settings."""
    if len(cues) != len(translated_texts):
        raise ValueError(f"Cue mismatch: {len(cues)} cues vs {len(translated_texts)} translations")

    out_lines: List[str] = [header if header.upper().startswith("WEBVTT") else "WEBVTT", ""]
    for cue, body in zip(cues, translated_texts):
        if cue.cue_id:
            out_lines.append(cue.cue_id)
        out_lines.append(f"{cue.start_raw} --> {cue.end_raw}{cue.settings}")
        out_lines.append(body.strip() if body.strip() else cue.text.strip())
        out_lines.append("")

    return "\n".join(out_lines).rstrip() + "\n"


def validate_vtt_sync(original_cues: List[VttCue], output_vtt: str) -> Tuple[bool, str]:
    """Verify the generated VTT preserves exact cue count and timestamps."""
    _, parsed_out = parse_vtt(output_vtt)
    if len(parsed_out) != len(original_cues):
        return False, f"Cue count mismatch ({len(parsed_out)} != {len(original_cues)})"
    for src, dst in zip(original_cues, parsed_out):
        if src.start_raw != dst.start_raw or src.end_raw != dst.end_raw:
            return False, f"Timestamp drift at cue {src.index}: {src.start_raw}->{src.end_raw} vs {dst.start_raw}->{dst.end_raw}"
    return True, "ok"


def _build_si_label(source_tag: str, same_tag_index: int) -> str:
    tag = source_tag.strip() or "Release"
    return f"Sinhala · {tag} #{same_tag_index}"


def write_si_manifest(
    si_dir: Path,
    en_manifest_path: Optional[Path],
    translated_files: Dict[str, int],
    repo: str,
    branch: str,
    repo_root: Path,
) -> Dict[str, object]:
    """
    Generate or update si/manifest.json matching Wobi's exact manifest schema
    consumed by Supabase Edge Function & Android SubdlSubtitleRepository.
    """
    si_dir.mkdir(parents=True, exist_ok=True)
    si_manifest_path = si_dir / "manifest.json"
    rel_si_dir = si_dir.relative_to(repo_root).as_posix()

    base_meta: Dict[str, object] = {}
    en_candidates: List[Dict[str, object]] = []
    if en_manifest_path and en_manifest_path.exists():
        try:
            en_data = json.loads(en_manifest_path.read_text(encoding="utf-8"))
            if isinstance(en_data, dict):
                base_meta = en_data
                raw_cands = en_data.get("candidates", [])
                if isinstance(raw_cands, list):
                    en_candidates = [c for c in raw_cands if isinstance(c, dict)]
        except (OSError, json.JSONDecodeError):
            pass

    existing_candidates: Dict[str, Dict[str, object]] = {}
    if si_manifest_path.exists():
        try:
            old_data = json.loads(si_manifest_path.read_text(encoding="utf-8"))
            if isinstance(old_data, dict):
                for c in old_data.get("candidates", []):
                    if isinstance(c, dict) and isinstance(c.get("file"), str):
                        existing_candidates[c["file"]] = c
        except (OSError, json.JSONDecodeError):
            pass

    # Merge EN metadata with existing/new SI translated files on disk
    en_by_file = {str(c.get("file")): c for c in en_candidates if c.get("file")}
    all_vtt_files = sorted(p.name for p in si_dir.glob("*.vtt") if p.is_file())
    tag_counts: Dict[str, int] = {}
    candidates_out: List[Dict[str, object]] = []

    for fname in all_vtt_files:
        en_c = en_by_file.get(fname, {})
        old_c = existing_candidates.get(fname, {})
        source_tag = str(en_c.get("source_tag") or old_c.get("source_tag") or "Release")
        tag_counts[source_tag] = tag_counts.get(source_tag, 0) + 1
        rel_file = f"{rel_si_dir}/{fname}"
        raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{rel_file}" if repo else ""

        cue_count = translated_files.get(fname)
        if cue_count is None:
            cue_count = int(old_c.get("cue_count") or en_c.get("cue_count") or 0)

        candidates_out.append(
            {
                "id": str(en_c.get("id") or old_c.get("id") or fname.replace(".vtt", "")),
                "file": fname,
                "label": _build_si_label(source_tag, tag_counts[source_tag]),
                "release_name": str(en_c.get("release_name") or old_c.get("release_name") or fname),
                "source_tag": source_tag,
                "score": int(en_c.get("score") or old_c.get("score") or 0),
                "cue_count": int(cue_count),
                "removed_watermarks": int(en_c.get("removed_watermarks") or old_c.get("removed_watermarks") or 0),
                "raw_url": raw_url,
            }
        )

    candidates_out.sort(key=lambda c: int(c.get("score", 0)), reverse=True)

    # Infer movie/tv identifiers from folder path if EN manifest wasn't present
    parts = Path(rel_si_dir).parts
    tmdb_id = int(base_meta.get("tmdb_id") or 0)
    media_type = str(base_meta.get("type") or "")
    season = base_meta.get("season")
    episode = base_meta.get("episode")

    if len(parts) >= 3 and parts[0] == "movies":
        media_type = media_type or "movie"
        if not tmdb_id and parts[1].isdigit():
            tmdb_id = int(parts[1])
    elif len(parts) >= 5 and parts[0] == "tv":
        media_type = media_type or "tv"
        if not tmdb_id and parts[1].isdigit():
            tmdb_id = int(parts[1])
        if season is None and parts[2].startswith("s") and parts[2][1:].isdigit():
            season = int(parts[2][1:])
        if episode is None and parts[3].startswith("e") and parts[3][1:].isdigit():
            episode = int(parts[3][1:])

    manifest: Dict[str, object] = {
        "version": 1,
        "tmdb_id": tmdb_id,
        "type": media_type or "movie",
    }
    if manifest["type"] == "tv" and season is not None and episode is not None:
        manifest["season"] = int(season)
        manifest["episode"] = int(episode)
    manifest["language"] = "si"
    manifest["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest["candidates"] = candidates_out

    si_manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest
