#!/usr/bin/env python3
"""Conservative ALASS + FFsubsync worker for Wobi English subtitle manifests.

Without an actual target-media audio reference this program only writes a
NEEDS_REFERENCE_MEDIA report. It never guesses synchronization from release
labels, filenames, or metadata.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "alignment-reports"
MOVIE_RE = re.compile(r"^movies/\d+/en/manifest\.json$")
TV_RE = re.compile(r"^tv/\d+/s\d+/e\d+/en/manifest\.json$")
SRT_TIME_RE = re.compile(r"^(\d{2}:\d{2}:\d{2}[,.]\d{3}|\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3}|\d{2}:\d{2}[,.]\d{3})(.*)$")
TIMING_RE = re.compile(r"^(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})(.*)$")


@dataclass
class Cue:
    index: int
    start_ms: int
    end_ms: int
    start_raw: str
    end_raw: str
    settings: str
    text: str
    cue_id: str = ""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_time(value: str) -> int:
    parts = value.strip().split(":")
    if len(parts) == 3:
        hours, minutes, tail = int(parts[0]), int(parts[1]), parts[2]
    elif len(parts) == 2:
        hours, minutes, tail = 0, int(parts[0]), parts[1]
    else:
        raise ValueError("Invalid WebVTT timestamp")
    seconds, millis = tail.replace(",", ".").split(".")
    return ((hours * 60 + minutes) * 60 + int(seconds)) * 1000 + int(millis.ljust(3, "0")[:3])


def format_time(ms: int, comma: bool = False) -> str:
    ms = max(0, int(ms))
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1_000)
    separator = "," if comma else "."
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def parse_vtt(raw: str) -> tuple[str, list[Cue]]:
    text = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text.strip())
    if not blocks:
        return "WEBVTT", []
    header = blocks[0] if blocks[0].startswith("WEBVTT") else "WEBVTT"
    cue_blocks = blocks[1:] if blocks[0].startswith("WEBVTT") else blocks
    cues: list[Cue] = []
    for block in cue_blocks:
        lines = block.split("\n")
        if not lines or lines[0].startswith(("NOTE", "STYLE", "REGION")):
            continue
        timing_index = next((i for i, line in enumerate(lines) if TIMING_RE.match(line.strip())), -1)
        if timing_index < 0:
            continue
        match = TIMING_RE.match(lines[timing_index].strip())
        if not match:
            continue
        start_raw, end_raw, settings = match.group(1), match.group(2), match.group(3)
        body = "\n".join(lines[timing_index + 1:]).strip()
        if not body:
            continue
        cues.append(Cue(
            index=len(cues) + 1,
            start_ms=parse_time(start_raw),
            end_ms=parse_time(end_raw),
            start_raw=start_raw,
            end_raw=end_raw,
            settings=settings,
            text=body,
            cue_id=lines[0].strip() if timing_index > 0 else "",
        ))
    return header, cues


def build_vtt(header: str, cues: list[Cue]) -> str:
    lines = [header if header.startswith("WEBVTT") else "WEBVTT", ""]
    for cue in cues:
        if cue.cue_id:
            lines.append(cue.cue_id)
        lines.extend([f"{cue.start_raw} --> {cue.end_raw}{cue.settings}", cue.text, ""])
    return "\n".join(lines).rstrip() + "\n"


def manifest_path(raw: str) -> Path:
    raw = raw.strip().replace("\\", "/")
    if not (MOVIE_RE.fullmatch(raw) or TV_RE.fullmatch(raw)):
        raise ValueError("Manifest path must be movies/{id}/en/manifest.json or tv/{id}/s{season}/e{episode}/en/manifest.json")
    target = (ROOT / raw).resolve()
    if ROOT.resolve() not in target.parents or not target.is_file():
        raise ValueError("Manifest path is outside repository root or does not exist")
    return target


def changed_manifests() -> list[str]:
    before = os.getenv("WOBI_BEFORE_SHA", "")
    after = os.getenv("WOBI_AFTER_SHA", os.getenv("GITHUB_SHA", "HEAD"))
    if not before or set(before) == {"0"}:
        command = ["git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", after]
    else:
        command = ["git", "diff", "--name-only", before, after]
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError("Could not determine changed English manifests")
    return sorted({x.strip() for x in result.stdout.splitlines() if MOVIE_RE.fullmatch(x.strip()) or TV_RE.fullmatch(x.strip())})


def validate_reference_url(raw: str) -> str:
    parsed = urlparse(raw.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Reference must be a credential-free HTTPS URL")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "metadata.google.internal"}:
        raise ValueError("Local and metadata hosts are not allowed")
    try:
        addresses = {entry[4][0] for entry in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise ValueError("Reference host could not be resolved") from exc
    if not addresses or any(not ipaddress.ip_address(value).is_global for value in addresses):
        raise ValueError("Reference host must resolve only to public IP addresses")
    allowed = [x.strip().lower().lstrip(".") for x in os.getenv("WOBI_REFERENCE_ALLOWED_HOSTS", "").split(",") if x.strip()]
    # The allowlist is optional for ordinary credential-free public HTTPS media.
    # When configured, it remains an additional host restriction.
    if allowed and not any(host == item or host.endswith("." + item) for item in allowed):
        raise ValueError("Reference host is not on the configured WOBI_REFERENCE_ALLOWED_HOSTS allowlist")
    return raw.strip()


def make_ffmpeg_headers() -> str | None:
    raw = os.getenv("WOBI_REFERENCE_HEADERS_JSON", "").strip()
    if not raw:
        return None
    # Extra headers may contain credentials or session-specific values. Keep
    # the host allowlist mandatory whenever custom headers are supplied.
    if not os.getenv("WOBI_REFERENCE_ALLOWED_HOSTS", "").strip():
        raise ValueError("WOBI_REFERENCE_ALLOWED_HOSTS is required when WOBI_REFERENCE_HEADERS_JSON is configured")
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("WOBI_REFERENCE_HEADERS_JSON must be a JSON object") from exc
    if not isinstance(values, dict):
        raise ValueError("WOBI_REFERENCE_HEADERS_JSON must be a JSON object")
    lines: list[str] = []
    for name, value in values.items():
        name, value = str(name).strip(), str(value)
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or "\r" in value or "\n" in value:
            raise ValueError("Invalid reference HTTP header")
        lines.append(f"{name}: {value}\r\n")
    return "".join(lines) or None


def extract_audio(url: str, output: Path) -> int:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed")
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    headers = make_ffmpeg_headers()
    if headers:
        command.extend(["-headers", headers])
    command.extend(["-protocol_whitelist", "https,tls,tcp,crypto,data", "-i", url, "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(output)])
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=int(os.getenv("WOBI_MEDIA_TIMEOUT_SECONDS", "5400")), check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Reference audio extraction timed out") from exc
    if result.returncode or not output.is_file():
        # Suppress FFmpeg stderr because it can contain signed URLs or headers.
        raise RuntimeError("Could not extract reference audio from the supplied media")
    with wave.open(str(output), "rb") as audio:
        duration_ms = int(audio.getnframes() * 1000 / audio.getframerate())
        if audio.getnchannels() != 1 or audio.getframerate() != 16000:
            raise RuntimeError("Reference audio normalization failed")
    if duration_ms < 120_000:
        raise RuntimeError("Reference audio is shorter than two minutes")
    return duration_ms


def write_srt(cues: list[Cue], output: Path) -> None:
    rows: list[str] = []
    for index, cue in enumerate(cues, 1):
        rows.extend([str(index), f"{format_time(cue.start_ms, True)} --> {format_time(cue.end_ms, True)}", cue.text, ""])
    output.write_text("\n".join(rows), encoding="utf-8")


def read_srt_times(path: Path) -> list[tuple[int, int]]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace").replace("\r", "")
    times: list[tuple[int, int]] = []
    for block in re.split(r"\n{2,}", raw.strip()):
        for line in block.split("\n"):
            match = SRT_TIME_RE.match(line.strip())
            if match:
                times.append((parse_time(match.group(1)), parse_time(match.group(2))))
                break
    return times


def validate_times(times: list[tuple[int, int]], count: int, duration_ms: int) -> tuple[bool, str]:
    if len(times) != count:
        return False, f"cue count changed ({len(times)} != {count})"
    previous = -1
    for index, (start, end) in enumerate(times, 1):
        if start < 0 or end <= start or start < previous:
            return False, f"invalid or non-monotonic cue at {index}"
        if end > duration_ms + 60_000:
            return False, f"cue {index} exceeds target media duration"
        previous = start
    return True, "ok"


def agreement_stats(first: list[tuple[int, int]], second: list[tuple[int, int]]) -> dict[str, int]:
    deltas = [abs(a - b) for (sa, ea), (sb, eb) in zip(first, second) for a, b in ((sa, sb), (ea, eb))]
    ordered = sorted(deltas)
    return {
        "median_delta_ms": int(median(deltas)) if deltas else 0,
        "p95_delta_ms": ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)] if ordered else 0,
        "max_delta_ms": max(deltas, default=0),
    }


def run_engine(command: list[str], name: str) -> None:
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=2400, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{name} timed out") from exc
    if result.returncode:
        raise RuntimeError(f"{name} failed (exit {result.returncode})")


def report_path(path: Path) -> Path:
    return REPORTS / (path.relative_to(ROOT).as_posix().replace("/", "__") + ".alignment.json")


def usable_candidates(manifest: dict) -> list[dict]:
    """Return real VTT candidates only; progressive manifest pointers are not subtitles."""
    candidates = manifest.get("candidates")
    if not isinstance(candidates, list):
        return []
    return [
        item for item in candidates
        if isinstance(item, dict)
        and not item.get("is_progressive")
        and isinstance(item.get("file"), str)
        and Path(item["file"]).name == item["file"]
        and item["file"].lower().endswith(".vtt")
    ]


def process_manifest(path: Path, reference: str | None, limit: int) -> dict:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("candidates"), list):
        raise ValueError("Invalid subtitle manifest")
    report = {
        "version": 1,
        "status": "NEEDS_REFERENCE_MEDIA",
        "manifest": path.relative_to(ROOT).as_posix(),
        "tmdb_id": manifest.get("tmdb_id"),
        "type": manifest.get("type"),
        "created_at": utc_now(),
        "published": False,
        "reason": "No target audio reference was supplied. Original VTT files were left unchanged.",
        "candidates": [],
    }
    manifest_status = str(manifest.get("status", "")).strip().lower()
    schema_version = int(manifest.get("schema_version", 1) or 1)
    completed_statuses = {"completed", "ready", "done"}
    if (schema_version >= 2 and manifest_status != "completed") or (
        manifest_status and manifest_status not in completed_statuses
    ):
        status_suffix = manifest_status.upper() if manifest_status else "UNKNOWN"
        report.update(
            status=f"SKIPPED_STATUS_{status_suffix}",
            reason="Only finalized subtitle manifests can be aligned; partial/progressive assets are ignored.",
        )
        target = report_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return report

    if not reference:
        target = report_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return report

    reference = validate_reference_url(reference)
    candidates = usable_candidates(manifest)
    candidates = sorted(candidates, key=lambda item: int(item.get("score") or 0), reverse=True)[:limit]
    if not candidates:
        report.update(status="NO_CANDIDATES", reason="Manifest contains no usable subtitle candidates")
        target = report_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return report

    alass = os.getenv("ALASS_BIN", "/usr/local/bin/alass")
    ffs = shutil.which("ffs")
    if not Path(alass).is_file() or not ffs:
        raise RuntimeError("ALASS or FFsubsync CLI is not installed")

    winners = []
    with tempfile.TemporaryDirectory(prefix="wobi-align-") as temporary:
        work = Path(temporary)
        reference_wav = work / "reference.wav"
        duration_ms = extract_audio(reference, reference_wav)
        for index, candidate in enumerate(candidates, 1):
            filename = candidate["file"]
            if Path(filename).name != filename or filename in {".", ".."}:
                report["candidates"].append({"file": filename, "status": "REJECTED", "reason": "Unsafe filename"})
                continue
            source = path.parent / filename
            if not source.is_file():
                report["candidates"].append({"file": filename, "status": "MISSING_FILE"})
                continue
            header, cues = parse_vtt(source.read_text(encoding="utf-8-sig"))
            if len(cues) < 30:
                report["candidates"].append({"file": filename, "status": "REJECTED", "reason": "Fewer than 30 parseable cues"})
                continue
            input_srt = work / f"candidate-{index}.srt"
            alass_srt = work / f"candidate-{index}.alass.srt"
            ffsubsync_srt = work / f"candidate-{index}.ffs.srt"
            write_srt(cues, input_srt)
            item_report = {"file": filename, "cue_count": len(cues)}
            try:
                # ALASS supports piecewise split correction. The original WAV is the timing ground truth.
                run_engine([alass, str(reference_wav), str(input_srt), str(alass_srt)], "ALASS")
                run_engine([ffs, str(reference_wav), "-i", str(input_srt), "-o", str(ffsubsync_srt)], "FFsubsync")
                a_times = read_srt_times(alass_srt)
                f_times = read_srt_times(ffsubsync_srt)
                a_ok, a_reason = validate_times(a_times, len(cues), duration_ms)
                f_ok, f_reason = validate_times(f_times, len(cues), duration_ms)
                if not a_ok or not f_ok:
                    item_report.update(status="NEEDS_REVIEW", reason=a_reason if not a_ok else f_reason)
                    report["candidates"].append(item_report)
                    continue
                stats = agreement_stats(a_times, f_times)
                # Provisional agreement gate: calibrate against labelled real media before production use.
                strong = stats["median_delta_ms"] <= 250 and stats["p95_delta_ms"] <= 750 and stats["max_delta_ms"] <= 2500
                item_report.update(status="STRONG_AUTO_APPLY" if strong else "NEEDS_REVIEW", engine_agreement=stats, score=int(candidate.get("score") or 0))
                report["candidates"].append(item_report)
                if strong:
                    winners.append((candidate, cues, a_times, stats, filename, header))
            except (OSError, RuntimeError, ValueError) as exc:
                item_report.update(status="NEEDS_REVIEW", reason=str(exc))
                report["candidates"].append(item_report)

        if winners:
            candidate, cues, times, stats, source_name, header = sorted(
                winners, key=lambda entry: (-int(entry[0].get("score") or 0), entry[3]["p95_delta_ms"])
            )[0]
            aligned = [Cue(i, start, end, format_time(start), format_time(end), cue.settings, cue.text, cue.cue_id)
                       for i, (cue, (start, end)) in enumerate(zip(cues, times), 1)]
            output = path.parent / "auto_synced.vtt"
            output.write_text(build_vtt(header, aligned), encoding="utf-8")
            repository = os.getenv("GITHUB_REPOSITORY", "wobistreaming-commits/wobi-subtitles")
            branch = os.getenv("GITHUB_REF_NAME", "main")
            auto_candidate = {
                "id": "wobi-auto-synced", "file": "auto_synced.vtt", "label": "English · Auto-synced",
                "release_name": candidate.get("release_name", source_name), "source_tag": "Auto-synced",
                "score": int(candidate.get("score") or 0) + 100, "cue_count": len(aligned), "removed_watermarks": 0,
                "raw_url": f"https://raw.githubusercontent.com/{repository}/{branch}/{output.relative_to(ROOT).as_posix()}",
                "alignment": {"status": "STRONG_AUTO_APPLY", "engines": ["ALASS", "FFsubsync"], **stats, "source_candidate": source_name},
            }
            manifest["candidates"] = [auto_candidate] + [
                item for item in manifest["candidates"] if not (isinstance(item, dict) and item.get("file") == "auto_synced.vtt")
            ]
            manifest["updated_at"] = utc_now()
            path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            report.update(status="STRONG_AUTO_APPLY", published=True, selected_source_candidate=source_name,
                          output_vtt=output.relative_to(ROOT).as_posix(), engine_agreement=stats,
                          reason="Both engines passed the provisional agreement gate; this is not a guarantee of perfect synchronization.")
        else:
            report.update(status="NEEDS_REVIEW", reason="No candidate passed both engine checks. No synchronized VTT was published.")

    target = report_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    target = os.getenv("WOBI_TARGET_MANIFEST", "").strip()
    reference = os.getenv("WOBI_REFERENCE_MEDIA_URL", "").strip() or None
    try:
        limit = max(1, min(20, int(os.getenv("WOBI_MAX_CANDIDATES", "8"))))
        paths = [target] if target else changed_manifests()
        if not paths:
            raise ValueError("No English manifest changed; set target_manifest for manual alignment")
        if reference and len(paths) != 1:
            raise ValueError("Only one manifest may be processed with one reference media URL")
        reports = [process_manifest(manifest_path(value), reference, limit) for value in paths]
        for item in reports:
            print(f'{item["manifest"]}: {item["status"]} (published={item["published"]})')
        summary = os.getenv("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as output:
                output.write("## Wobi subtitle alignment\n\n")
                for item in reports:
                    output.write(f'- **{item["status"]}** — {item["manifest"]} — published: {item["published"]}\n  - {item["reason"]}\n')
        return 0
    except Exception as exc:
        # Never print media URL, credentials, or raw FFmpeg stderr.
        print(f"Alignment worker error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
