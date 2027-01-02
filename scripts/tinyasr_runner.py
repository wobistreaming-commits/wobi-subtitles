"""Wobi TinyASR Runner for GitHub Actions & Server Workers.

Design invariants:
  - NO on-device TinyASR and NO user model downloads.
  - NO Sinhala translation — outputs source-audio WebVTT only.
  - Strict authorized source access gate: never bypasses DRM or fabricates
    transcripts; explicitly marks `blocked_source_access` if media is unavailable.
  - Supports TWO execution modes:
      1. `queue`: claims deduplicated jobs from Supabase `wobi-subtitles` Edge
         Function (`worker/claim`, `heartbeat`, progressive `publish-chunk`,
         resume-skipping completed chunks, `finalize`, `fail`).
      2. `direct`: runs on an explicit authorized `media_url` from
         `workflow_dispatch` and writes immutable `chunks/chunk_00000.vtt`,
         `full.vtt`, and v2 `manifest.json` directly into the repo checkout.
"""

from __future__ import annotations

import json
import logging
import ipaddress
import re
import socket
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from vtt_validator import (  # noqa: E402
    VttCue,
    WordToken,
    build_v2_manifest_dict,
    build_vtt,
    compute_coverage_ratio,
    group_words_into_cues,
    merge_chunk_cues_with_overlap_dedupe,
    parse_and_validate_vtt,
)

LOG = logging.getLogger("wobi.tinyasr.runner")


@dataclass(frozen=True)
class RunnerConfig:
    mode: str  # "queue" or "direct"
    coordinator_url: Optional[str]
    worker_secret: Optional[str]
    worker_id: str
    tinyasr_cli_bin: str
    model_path: str
    vad_path: str
    model_version: str
    direct_media_url: Optional[str]
    direct_type: str
    direct_tmdb_id: int
    direct_season: int
    direct_episode: int
    direct_lang: str
    repo_root: Path
    github_repo: str
    github_branch: str
    chunk_seconds: int = 120
    overlap_seconds: int = 3
    lease_seconds: int = 300
    heartbeat_seconds: int = 45
    max_jobs: int = 5
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"

    @staticmethod
    def from_env() -> "RunnerConfig":
        raw_mode = os.environ.get("WOBI_RUNNER_MODE", "").strip().lower()
        coord = os.environ.get("WOBI_COORDINATOR_URL", "").strip().rstrip("/") or None
        secret = os.environ.get("WOBI_ASR_WORKER_SECRET", "").strip() or None
        direct_media = os.environ.get("WOBI_DIRECT_MEDIA_URL", "").strip() or None

        if raw_mode not in ("queue", "direct"):
            raw_mode = "queue" if (coord and secret) else "direct"

        return RunnerConfig(
            mode=raw_mode,
            coordinator_url=coord,
            worker_secret=secret,
            worker_id=os.environ.get("WOBI_WORKER_ID", f"gha-tinyasr-{os.getpid()}").strip(),
            tinyasr_cli_bin=os.environ.get("TINYASR_CLI_BIN", "tinyasr-cli").strip() or "tinyasr-cli",
            model_path=os.environ.get("TINYASR_MODEL_PATH", "").strip(),
            vad_path=os.environ.get("TINYASR_VAD_PATH", "").strip(),
            model_version=os.environ.get("TINYASR_MODEL_VERSION", "tinyasr-v1").strip() or "tinyasr-v1",
            direct_media_url=direct_media,
            direct_type=(os.environ.get("WOBI_CONTENT_TYPE", "movie").strip().lower() or "movie"),
            direct_tmdb_id=int(os.environ.get("WOBI_TMDB_ID", "0") or 0),
            direct_season=int(os.environ.get("WOBI_SEASON", "0") or 0),
            direct_episode=int(os.environ.get("WOBI_EPISODE", "0") or 0),
            direct_lang=(os.environ.get("WOBI_LANGUAGE", "en").strip().lower() or "en"),
            repo_root=Path(os.environ.get("WOBI_REPO_ROOT", ".")).resolve(),
            github_repo=os.environ.get("GITHUB_SUBTITLES_REPO", "wobistreaming-commits/wobi-subtitles").strip(),
            github_branch=os.environ.get("GITHUB_SUBTITLES_BRANCH", "main").strip() or "main",
            chunk_seconds=max(30, min(300, int(os.environ.get("CHUNK_SECONDS", "120")))),
            overlap_seconds=max(0, min(10, int(os.environ.get("OVERLAP_SECONDS", "3")))),
            lease_seconds=max(60, min(900, int(os.environ.get("LEASE_SECONDS", "300")))),
            heartbeat_seconds=max(15, min(120, int(os.environ.get("HEARTBEAT_SECONDS", "45")))),
            max_jobs=max(1, min(20, int(os.environ.get("WOBI_MAX_JOBS", "5")))),
            ffmpeg_bin=os.environ.get("FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg",
            ffprobe_bin=os.environ.get("FFPROBE_BIN", "ffprobe").strip() or "ffprobe",
        )


def build_asset_key(
    content_type: str,
    tmdb_id: int,
    season: int,
    episode: int,
    language: str,
    model_version: str = "tinyasr-v1",
) -> str:
    base = f"movie:{tmdb_id}" if content_type == "movie" else f"tv:{tmdb_id}:s{season}:e{episode}"
    return f"{base}:{language}:{model_version}"


def build_base_dir(
    content_type: str,
    tmdb_id: int,
    season: int,
    episode: int,
    language: str,
) -> str:
    if content_type == "tv":
        return f"tv/{tmdb_id}/s{season}/e{episode}/{language}"
    return f"movies/{tmdb_id}/{language}"


class SourceAccessBlockedError(RuntimeError):
    """The supplied provider URL is not publicly reachable from the GitHub runner."""


SAFE_MEDIA_HEADER_NAMES = {"referer": "Referer", "origin": "Origin", "user-agent": "User-Agent"}
SAFE_HTTPS_PORTS = {None, 443, 8443, 2053, 2083, 2087, 2096}
HTTP_ACCESS_BLOCK_CODES = {401, 403, 410}


def validate_public_https_media_url(raw_url: str) -> str:
    """Reject non-HTTPS, credentials, non-public DNS/IPs, and unusual ports (SSRF defense in depth)."""
    value = str(raw_url or "").strip()
    if not value or len(value) > 4096 or any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        raise SourceAccessBlockedError("SOURCE_ACCESS_BLOCKED")
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise SourceAccessBlockedError("SOURCE_ACCESS_BLOCKED")
        if parsed.username or parsed.password or parsed.fragment or parsed.port not in SAFE_HTTPS_PORTS:
            raise SourceAccessBlockedError("SOURCE_ACCESS_BLOCKED")
        host = parsed.hostname.rstrip(".")
        try:
            addresses = {ipaddress.ip_address(host)}
        except ValueError:
            try:
                records = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise SourceAccessBlockedError("SOURCE_DNS_LOOKUP_FAILED") from exc
            addresses = {ipaddress.ip_address(record[4][0].split("%", 1)[0]) for record in records}
        if not addresses or any(not address.is_global for address in addresses):
            raise SourceAccessBlockedError("SOURCE_PRIVATE_OR_RESERVED_IP")
        return value
    except SourceAccessBlockedError:
        raise
    except (ValueError, TypeError) as exc:
        raise SourceAccessBlockedError("SOURCE_ACCESS_BLOCKED") from exc


def sanitize_media_headers(raw_headers: Any) -> Dict[str, str]:
    """Only pass a minimal safe header allowlist to the provider: Referer, Origin, User-Agent."""
    if not isinstance(raw_headers, dict):
        return {}
    result: Dict[str, str] = {}
    for raw_name, raw_value in raw_headers.items():
        name = SAFE_MEDIA_HEADER_NAMES.get(str(raw_name).strip().lower())
        if not name or not isinstance(raw_value, str):
            continue
        value = raw_value.strip()
        limit = 256 if name == "User-Agent" else 2048
        if not value or len(value) > limit or any(ch in value for ch in ("\r", "\n", "\x00")):
            continue
        if name in {"Referer", "Origin"}:
            try:
                parsed = urlsplit(value)
                if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
                    continue
                if parsed.port not in SAFE_HTTPS_PORTS:
                    continue
                if name == "Origin":
                    value = f"{parsed.scheme.lower()}://{parsed.netloc}"
            except ValueError:
                continue
        result[name] = value
    return result


def build_http_header_block(headers: Optional[Dict[str, str]]) -> str:
    safe = sanitize_media_headers(headers or {})
    return "".join(f"{name}: {value}\r\n" for name, value in safe.items())


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        # Permit provider redirects only after validating every redirect target as public HTTPS.
        validate_public_https_media_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


DEFAULT_MEDIA_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _with_default_user_agent(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    safe = sanitize_media_headers(headers or {})
    if "User-Agent" not in safe:
        safe["User-Agent"] = DEFAULT_MEDIA_USER_AGENT
    return safe


def _sanitize_ffmpeg_stderr(stderr: str) -> str:
    cleaned = re.sub(r"https?://\S+", "<url>", stderr or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:200]


def is_hls_url(media_url: str) -> bool:
    try:
        path = urlsplit(str(media_url or "")).path.lower()
    except ValueError:
        return False
    return path.endswith(".m3u8") or ".m3u8" in path


def _open_preflight(safe_url: str, request_headers: Dict[str, str]) -> str:
    request = urllib.request.Request(safe_url, headers=request_headers, method="GET")
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    response = opener.open(request, timeout=18)
    try:
        status = getattr(response, "status", 200)
        if status in HTTP_ACCESS_BLOCK_CODES:
            raise SourceAccessBlockedError(f"SOURCE_HTTP_{status}")
        if status >= 400:
            raise RuntimeError(f"SOURCE_HTTP_{status}")
        return validate_public_https_media_url(response.geturl())
    finally:
        response.close()


def preflight_media_source(media_url: str, headers: Optional[Dict[str, str]] = None) -> str:
    """Check provider reachability, validate redirects, and return the final public HTTPS URL."""
    safe_url = validate_public_https_media_url(media_url)
    base_headers = _with_default_user_agent(headers)
    range_headers = dict(base_headers)
    range_headers["Range"] = "bytes=0-0"
    try:
        return _open_preflight(safe_url, range_headers)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 405, 416):
            # Some HLS playlists/CDNs reject byte-range probes; retry once without Range.
            try:
                return _open_preflight(safe_url, base_headers)
            except urllib.error.HTTPError as retry_exc:
                if retry_exc.code in HTTP_ACCESS_BLOCK_CODES:
                    raise SourceAccessBlockedError(f"SOURCE_HTTP_{retry_exc.code}") from retry_exc
                raise RuntimeError(f"SOURCE_HTTP_{retry_exc.code}") from retry_exc
            except SourceAccessBlockedError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as retry_exc:
                raise RuntimeError("SOURCE_PREFLIGHT_FAILED") from retry_exc
        if exc.code in HTTP_ACCESS_BLOCK_CODES:
            raise SourceAccessBlockedError(f"SOURCE_HTTP_{exc.code}") from exc
        raise RuntimeError(f"SOURCE_HTTP_{exc.code}") from exc
    except SourceAccessBlockedError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("SOURCE_PREFLIGHT_FAILED") from exc


def _raise_for_provider_access_error(stderr: str) -> None:
    match = re.search(r"(?:HTTP error|server returned)\s*(401|403|410)\b", stderr or "", flags=re.IGNORECASE)
    if match:
        raise SourceAccessBlockedError(f"SOURCE_HTTP_{match.group(1)}")


_HLS_EXT_FLAGS_CACHE: Dict[str, List[str]] = {}


def _supported_hls_extension_args(binary: str) -> List[str]:
    """Return HLS extension-override flags supported by the installed FFmpeg/ffprobe build."""
    cached = _HLS_EXT_FLAGS_CACHE.get(binary)
    if cached is not None:
        return list(cached)
    flags: List[str] = []
    try:
        proc = subprocess.run(
            [binary, "-hide_banner", "-h", "demuxer=hls"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        help_text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if "-allowed_extensions" in help_text:
            flags.extend(["-allowed_extensions", "ALL"])
        if "-allowed_segment_extensions" in help_text:
            flags.extend(["-allowed_segment_extensions", "ALL"])
        if "-extension_picky" in help_text:
            flags.extend(["-extension_picky", "0"])
    except Exception:
        flags = ["-allowed_extensions", "ALL"]
    if not flags:
        flags = ["-allowed_extensions", "ALL"]
    _HLS_EXT_FLAGS_CACHE[binary] = flags
    return list(flags)


def _needs_hls_extension_override(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        marker in low
        for marker in (
            "allowed_extensions",
            "allowed_segment_extensions",
            "extension_picky",
            "not a common multimedia extension",
        )
    )


def build_ffmpeg_extract_wav_cmd(
    ffmpeg_bin: str,
    input_path_or_url: str,
    output_wav_path: Path,
    *,
    start_sec: float,
    duration_sec: float,
    headers: Optional[Dict[str, str]] = None,
    allow_hls_extensions: bool = False,
) -> List[str]:
    """Build a shell-free FFmpeg command producing 16 kHz mono PCM s16le WAV."""
    if start_sec < 0 or duration_sec <= 0:
        raise ValueError("Invalid FFmpeg segment range")
    safe_headers = build_http_header_block(_with_default_user_agent(headers))
    command = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "https,tls,tcp,crypto,data",
    ]
    if allow_hls_extensions or is_hls_url(input_path_or_url):
        command.extend(_supported_hls_extension_args(ffmpeg_bin))
    command.extend([
        "-ss",
        f"{start_sec:.3f}",
        "-t",
        f"{duration_sec:.3f}",
    ])
    if safe_headers:
        command.extend(["-headers", safe_headers])
    command.extend([
        "-i",
        input_path_or_url,
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-acodec",
        "pcm_s16le",
        "-y",
        str(output_wav_path),
    ])
    return command


def parse_hls_vod_duration_ms(playlist_text: str) -> Optional[int]:
    """Sum #EXTINF segment durations for a VOD HLS media playlist (#EXT-X-ENDLIST)."""
    if not playlist_text or not playlist_text.lstrip().startswith("#EXTM3U"):
        return None
    if "#EXT-X-ENDLIST" not in playlist_text:
        return None
    total_sec = 0.0
    found = False
    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXTINF:"):
            raw_dur = line[8:].split(",", 1)[0].strip()
            try:
                dur = float(raw_dur)
            except ValueError:
                continue
            if dur > 0 and dur < 36000:
                total_sec += dur
                found = True
    return int(round(total_sec * 1000.0)) if found and total_sec > 0 else None


def _extract_first_hls_variant_url(playlist_text: str, base_url: str) -> Optional[str]:
    lines = [ln.strip() for ln in playlist_text.splitlines()]
    for idx, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            for next_ln in lines[idx + 1 :]:
                if not next_ln or next_ln.startswith("#"):
                    continue
                return urljoin(base_url, next_ln)
    return None


def probe_hls_playlist_duration_ms(
    media_source: str,
    headers: Optional[Dict[str, str]] = None,
    *,
    _depth: int = 0,
) -> Tuple[bool, Optional[int]]:
    """Fetch an HLS playlist (up to 2 MB) to detect HLS and compute VOD duration from #EXTINF."""
    if _depth > 2:
        return False, None
    safe_url = validate_public_https_media_url(media_source)
    req_headers = _with_default_user_agent(headers)
    request = urllib.request.Request(safe_url, headers=req_headers, method="GET")
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    try:
        response = opener.open(request, timeout=18)
        try:
            status = getattr(response, "status", 200)
            if status in HTTP_ACCESS_BLOCK_CODES:
                raise SourceAccessBlockedError(f"SOURCE_HTTP_{status}")
            if status >= 400:
                return False, None
            final_url = validate_public_https_media_url(response.geturl())
            raw = response.read(2 * 1024 * 1024)
        finally:
            response.close()
    except urllib.error.HTTPError as exc:
        if exc.code in HTTP_ACCESS_BLOCK_CODES:
            raise SourceAccessBlockedError(f"SOURCE_HTTP_{exc.code}") from exc
        return False, None
    except SourceAccessBlockedError:
        raise
    except Exception:
        return False, None

    text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
    if not text.lstrip().startswith("#EXTM3U"):
        return False, None

    vod_ms = parse_hls_vod_duration_ms(text)
    if vod_ms is not None:
        return True, vod_ms

    variant_url = _extract_first_hls_variant_url(text, final_url)
    if variant_url:
        try:
            _, variant_ms = probe_hls_playlist_duration_ms(variant_url, headers, _depth=_depth + 1)
            return True, variant_ms
        except SourceAccessBlockedError:
            raise
        except Exception:
            return True, None
    return True, None


def _parse_ffprobe_duration_ms(stdout: str) -> Optional[int]:
    best = 0.0
    for line in (stdout or "").splitlines():
        token = line.strip()
        if not token or token.upper() == "N/A":
            continue
        try:
            val = float(token)
        except ValueError:
            continue
        if val > best and val < 86400 * 7:
            best = val
    return int(round(best * 1000.0)) if best > 0 else None


def _run_ffprobe_duration(
    ffprobe_bin: str,
    safe_url: str,
    header_block: str,
    *,
    allow_hls_extensions: bool,
) -> Tuple[Optional[int], int, str]:
    command = [ffprobe_bin, "-v", "error", "-protocol_whitelist", "https,tls,tcp,crypto,data"]
    if allow_hls_extensions:
        command.extend(_supported_hls_extension_args(ffprobe_bin))
    if header_block:
        command.extend(["-headers", header_block])
    command.extend([
        "-show_entries",
        "format=duration:stream=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        safe_url,
    ])
    proc = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        _raise_for_provider_access_error(proc.stderr)
        return None, proc.returncode, proc.stderr or ""
    return _parse_ffprobe_duration_ms(proc.stdout), 0, proc.stderr or ""


def probe_duration_ms(
    ffprobe_bin: str,
    media_source: str,
    headers: Optional[Dict[str, str]] = None,
) -> Optional[int]:
    """Query media duration via ffprobe (with HLS #EXTINF VOD fallback) using safe headers."""
    safe_url = validate_public_https_media_url(media_source)
    allow_hls = is_hls_url(safe_url)
    header_block = build_http_header_block(_with_default_user_agent(headers))

    if shutil.which(ffprobe_bin):
        try:
            duration_ms, rc, stderr = _run_ffprobe_duration(
                ffprobe_bin,
                safe_url,
                header_block,
                allow_hls_extensions=allow_hls,
            )
            if duration_ms is not None:
                return duration_ms
            if not allow_hls and _needs_hls_extension_override(stderr):
                allow_hls = True
                duration_ms, rc, stderr = _run_ffprobe_duration(
                    ffprobe_bin,
                    safe_url,
                    header_block,
                    allow_hls_extensions=True,
                )
                if duration_ms is not None:
                    return duration_ms
            LOG.warning(
                "ffprobe duration unavailable (rc=%d, hls_flag=%s, err=%s)",
                rc,
                allow_hls,
                _sanitize_ffmpeg_stderr(stderr) or "N/A",
            )
        except SourceAccessBlockedError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOG.warning("ffprobe duration exception (%s)", type(exc).__name__)

    # Fallback for HLS VOD playlists (including extensionless tokenized proxy URLs)
    detected_hls, hls_duration_ms = probe_hls_playlist_duration_ms(safe_url, headers)
    if hls_duration_ms is not None:
        LOG.info("Resolved HLS VOD duration via #EXTINF fallback (%d ms).", hls_duration_ms)
        return hls_duration_ms
    if detected_hls:
        LOG.warning("Detected HLS playlist but could not determine VOD duration (#EXT-X-ENDLIST missing or empty).")
    return None



def parse_tinyasr_jsonl(jsonl_text: str, *, offset_ms: int = 0) -> List[VttCue]:
    """Parse JSONL object or array events emitted by `tinyasr-cli` into offset-shifted VttCues."""
    words: List[WordToken] = []
    for raw_line in jsonl_text.splitlines():
        line = raw_line.strip()
        if not line or (not line.startswith("{") and not line.startswith("[")):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue

        items: List[Any] = parsed if isinstance(parsed, list) else [parsed]
        for obj in items:
            if not isinstance(obj, dict):
                continue
            event_type = str(obj.get("type", "commit")).lower()
            if event_type in ("partial", "replace"):
                continue

            # Support both `{"text","start","end"}` (seconds) and `{"text","start_ms","end_ms"}`
            text = str(obj.get("text", "")).strip()
            if not text:
                continue
            if "start_ms" in obj and "end_ms" in obj:
                s_ms = int(obj["start_ms"])
                e_ms = int(obj["end_ms"])
            elif "start" in obj and "end" in obj:
                s_ms = int(round(float(obj["start"]) * 1000.0))
                e_ms = int(round(float(obj["end"]) * 1000.0))
            else:
                continue
            if e_ms <= s_ms:
                e_ms = s_ms + 120
            words.append(WordToken(text=text, start_ms=offset_ms + s_ms, end_ms=offset_ms + e_ms))

    return group_words_into_cues(words)


class TinyAsrCliEngine:
    """Runs the compiled `tinyasr-cli` binary (linked to dkaraush/tinyasr libtinyasr.a)."""

    def __init__(self, cli_bin: str, model_path: str, vad_path: str) -> None:
        self.cli_bin = cli_bin
        self.model_path = model_path
        self.vad_path = vad_path

    def is_ready(self) -> bool:
        bin_exists = bool(shutil.which(self.cli_bin)) or Path(self.cli_bin).is_file()
        return (
            bin_exists
            and bool(self.model_path)
            and Path(self.model_path).is_file()
            and bool(self.vad_path)
            and Path(self.vad_path).is_file()
        )

    def transcribe_wav_chunk(
        self,
        wav_path: Path,
        *,
        offset_ms: int,
        language: str,
    ) -> List[VttCue]:
        if not self.is_ready():
            raise RuntimeError("TINYASR_MODEL_NOT_READY")
        cmd = [
            self.cli_bin,
            "--model",
            self.model_path,
            "--vad",
            self.vad_path,
            "--lang",
            language,
            "--wav",
            str(wav_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"TINYASR_CLI_EXIT_{proc.returncode}: {proc.stderr[:240]}")
        return parse_tinyasr_jsonl(proc.stdout, offset_ms=offset_ms)


class CoordinatorClient:
    """Authenticated HTTP client for Supabase `wobi-subtitles` Edge Function."""

    def __init__(self, coord_url: str, worker_secret: str, worker_id: str, lease_seconds: int) -> None:
        self._coord_url = coord_url.rstrip("/")
        self._secret = worker_secret
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds

    def _post(self, action: str, payload: Dict[str, Any], timeout: int = 30) -> Dict[str, Any]:
        url = f"{self._coord_url}/{action.lstrip('/')}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._secret}",
                "User-Agent": "wobi-tinyasr-gha-runner/2.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Coordinator HTTP {exc.code} on {action}: {detail}") from exc

    def claim(self, lease_token: str) -> Dict[str, Any]:
        return self._post(
            "worker/claim",
            {
                "worker_id": self._worker_id,
                "lease_token": lease_token,
                "lease_seconds": self._lease_seconds,
            },
        )

    def heartbeat(self, asset_key: str, lease_token: str, progress_ms: int) -> Dict[str, Any]:
        return self._post(
            "worker/heartbeat",
            {
                "asset_key": asset_key,
                "worker_id": self._worker_id,
                "lease_token": lease_token,
                "lease_seconds": self._lease_seconds,
                "last_progress_ms": progress_ms,
            },
        )

    def publish_chunk(
        self,
        *,
        asset_key: str,
        lease_token: str,
        chunk_index: int,
        start_ms: int,
        end_ms: int,
        vtt: str,
        checksum_sha256: str,
        duration_ms: int,
    ) -> Dict[str, Any]:
        return self._post(
            "worker/publish-chunk",
            {
                "asset_key": asset_key,
                "worker_id": self._worker_id,
                "lease_token": lease_token,
                "chunk_index": chunk_index,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "vtt": vtt,
                "checksum_sha256": checksum_sha256,
                "duration_ms": duration_ms,
            },
        )

    def finalize(
        self,
        *,
        asset_key: str,
        lease_token: str,
        vtt: str,
        checksum_sha256: str,
        coverage_ratio: float,
        duration_ms: int,
    ) -> Dict[str, Any]:
        return self._post(
            "worker/finalize",
            {
                "asset_key": asset_key,
                "worker_id": self._worker_id,
                "lease_token": lease_token,
                "vtt": vtt,
                "checksum_sha256": checksum_sha256,
                "coverage_ratio": coverage_ratio,
                "duration_ms": duration_ms,
            },
        )

    def fail(
        self,
        *,
        asset_key: str,
        lease_token: str,
        error_code: str,
        blocked_source_access: bool = False,
        retry_after_seconds: int = 300,
    ) -> Dict[str, Any]:
        return self._post(
            "worker/fail",
            {
                "asset_key": asset_key,
                "worker_id": self._worker_id,
                "lease_token": lease_token,
                "error_code": error_code,
                "blocked_source_access": blocked_source_access,
                "retry_after_seconds": retry_after_seconds,
            },
        )


def resolve_authorized_media_source(
    cfg: RunnerConfig,
    job: Dict[str, Any],
) -> Tuple[Optional[str], Optional[int], Dict[str, str]]:
    """Use only the short-lived source URL delivered by the authenticated coordinator claim."""
    media_url = cfg.direct_media_url or job.get("media_url")
    if not isinstance(media_url, str) or not media_url.strip():
        raise SourceAccessBlockedError("SOURCE_ACCESS_BLOCKED")
    safe_url = validate_public_https_media_url(media_url)
    headers = sanitize_media_headers(job.get("media_headers", {}) if not cfg.direct_media_url else {})

    expires_raw = job.get("media_expires_at")
    if not cfg.direct_media_url and expires_raw:
        try:
            expires_at = datetime.fromisoformat(str(expires_raw).replace("Z", "+00:00"))
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at.timestamp() <= datetime.now(timezone.utc).timestamp() + 5:
                raise SourceAccessBlockedError("SOURCE_ACCESS_EXPIRED")
        except SourceAccessBlockedError:
            raise
        except (TypeError, ValueError, OverflowError) as exc:
            raise SourceAccessBlockedError("SOURCE_ACCESS_EXPIRED") from exc

    safe_url = preflight_media_source(safe_url, headers)
    raw_duration = job.get("duration_ms") if not cfg.direct_media_url else None
    duration_ms = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None
    if duration_ms is None:
        duration_ms = probe_duration_ms(cfg.ffprobe_bin, safe_url, headers)
    return safe_url, duration_ms, headers


def _extract_existing_completed_chunks(job: Dict[str, Any]) -> Tuple[Set[int], List[Tuple[int, int]]]:
    done_indices: Set[int] = set()
    done_ranges: List[Tuple[int, int]] = []
    for item in job.get("chunks") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("state", "")).lower() != "completed":
            continue
        idx = item.get("chunk_index")
        s_ms = item.get("start_ms")
        e_ms = item.get("end_ms")
        if isinstance(idx, int) and isinstance(s_ms, (int, float)) and isinstance(e_ms, (int, float)) and e_ms > s_ms:
            done_indices.add(idx)
            done_ranges.append((int(s_ms), int(e_ms)))
    return done_indices, done_ranges


def _fetch_existing_chunk_cues(raw_base: str, chunk: Dict[str, Any]) -> List[VttCue]:
    vtt_path = str(chunk.get("vtt_path", "")).strip()
    if not raw_base or not vtt_path:
        return []
    url = f"{raw_base}/{vtt_path}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            text = resp.read().decode("utf-8")
        cues, _, _ = parse_and_validate_vtt(text)
        return cues
    except Exception:
        return []


def run_queue_job(
    cfg: RunnerConfig,
    client: CoordinatorClient,
    engine: TinyAsrCliEngine,
    job: Dict[str, Any],
    lease_token: str,
) -> str:
    asset_key = str(job["asset_key"])
    language = str(job.get("language", "en"))

    try:
        media_source, duration_ms, media_headers = resolve_authorized_media_source(cfg, job)
    except SourceAccessBlockedError as exc:
        LOG.warning("Job %s blocked by source-access validation (%s).", asset_key, str(exc)[:60])
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code="SOURCE_ACCESS_BLOCKED",
            blocked_source_access=True,
        )
        return "blocked_source_access"
    except Exception as exc:  # noqa: BLE001
        safe_code = str(exc)[:60] if str(exc).startswith("SOURCE_") else type(exc).__name__
        LOG.warning("Source preflight failed for %s (%s).", asset_key, safe_code)
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code=safe_code if safe_code.startswith("SOURCE_") else "SOURCE_PREFLIGHT_FAILED",
            blocked_source_access=False,
            retry_after_seconds=300,
        )
        return "source_preflight_failed"

    if not media_source:
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code="SOURCE_ACCESS_BLOCKED",
            blocked_source_access=True,
        )
        return "blocked_source_access"

    if not engine.is_ready():
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code="TINYASR_MODEL_NOT_READY",
            blocked_source_access=False,
            retry_after_seconds=600,
        )
        return "model_not_ready"

    if not duration_ms or duration_ms <= 0:
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code="DURATION_UNKNOWN",
            blocked_source_access=False,
        )
        return "duration_unknown"

    stop_hb = threading.Event()
    progress_state = {"ms": int(job.get("last_progress_ms", 0) or 0)}

    def _heartbeat_loop() -> None:
        while not stop_hb.wait(cfg.heartbeat_seconds):
            try:
                client.heartbeat(asset_key, lease_token, progress_state["ms"])
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Heartbeat failed for %s: %s", asset_key, exc)

    hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    hb_thread.start()

    try:
        chunk_ms = cfg.chunk_seconds * 1000
        overlap_ms = cfg.overlap_seconds * 1000
        done_indices, completed_ranges = _extract_existing_completed_chunks(job)
        raw_base = f"https://raw.githubusercontent.com/{cfg.github_repo}/{cfg.github_branch}" if cfg.github_repo else ""
        chunk_cue_lists: List[List[VttCue]] = []

        # Reuse already-completed chunks on recovery so we never re-transcribe finished segments.
        for existing in job.get("chunks") or []:
            if isinstance(existing, dict) and str(existing.get("state", "")).lower() == "completed":
                reused = _fetch_existing_chunk_cues(raw_base, existing)
                if reused:
                    chunk_cue_lists.append(reused)

        with tempfile.TemporaryDirectory(prefix="wobi_tinyasr_") as tmp:
            tmp_dir = Path(tmp)
            chunk_index = 0
            start_ms = 0
            use_hls_flags = is_hls_url(media_source)
            while start_ms < duration_ms:
                end_ms = min(duration_ms, start_ms + chunk_ms)
                if chunk_index in done_indices:
                    LOG.info("Skipping already completed chunk %d for %s", chunk_index, asset_key)
                    chunk_index += 1
                    start_ms += chunk_ms
                    continue

                extract_end_ms = min(duration_ms, end_ms + overlap_ms)
                wav_path = tmp_dir / f"chunk_{chunk_index:05d}.wav"
                # Revalidate DNS and the short-lived expiry before every source request.
                validate_public_https_media_url(media_source)
                expires_raw = job.get("media_expires_at")
                if expires_raw and not cfg.direct_media_url:
                    try:
                        expires_at = datetime.fromisoformat(str(expires_raw).replace("Z", "+00:00"))
                        if expires_at.tzinfo is None:
                            expires_at = expires_at.replace(tzinfo=timezone.utc)
                        if expires_at.timestamp() <= datetime.now(timezone.utc).timestamp() + 5:
                            raise SourceAccessBlockedError("SOURCE_ACCESS_EXPIRED")
                    except SourceAccessBlockedError:
                        raise
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise SourceAccessBlockedError("SOURCE_ACCESS_EXPIRED") from exc

                cmd = build_ffmpeg_extract_wav_cmd(
                    cfg.ffmpeg_bin,
                    media_source,
                    wav_path,
                    start_sec=start_ms / 1000.0,
                    duration_sec=(extract_end_ms - start_ms) / 1000.0,
                    headers=media_headers,
                    allow_hls_extensions=use_hls_flags,
                )
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, check=False)
                if proc.returncode != 0 and not use_hls_flags and _needs_hls_extension_override(proc.stderr):
                    use_hls_flags = True
                    cmd = build_ffmpeg_extract_wav_cmd(
                        cfg.ffmpeg_bin,
                        media_source,
                        wav_path,
                        start_sec=start_ms / 1000.0,
                        duration_sec=(extract_end_ms - start_ms) / 1000.0,
                        headers=media_headers,
                        allow_hls_extensions=True,
                    )
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, check=False)
                if proc.returncode != 0:
                    _raise_for_provider_access_error(proc.stderr)
                    LOG.warning(
                        "FFmpeg extract failed for %s chunk %d (rc=%d, err=%s)",
                        asset_key,
                        chunk_index,
                        proc.returncode,
                        _sanitize_ffmpeg_stderr(proc.stderr),
                    )
                    raise RuntimeError(f"FFMPEG_EXTRACT_FAILED_{proc.returncode}")

                raw_cues = engine.transcribe_wav_chunk(wav_path, offset_ms=start_ms, language=language)
                chunk_vtt = build_vtt(raw_cues)
                validated_cues, normalized_vtt, digest = parse_and_validate_vtt(chunk_vtt, max_duration_ms=duration_ms)
                client.publish_chunk(
                    asset_key=asset_key,
                    lease_token=lease_token,
                    chunk_index=chunk_index,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    vtt=normalized_vtt,
                    checksum_sha256=digest,
                    duration_ms=duration_ms,
                )
                chunk_cue_lists.append(validated_cues)
                completed_ranges.append((start_ms, end_ms))
                progress_state["ms"] = max(progress_state["ms"], end_ms)
                wav_path.unlink(missing_ok=True)
                chunk_index += 1
                start_ms += chunk_ms

        merged = merge_chunk_cues_with_overlap_dedupe(chunk_cue_lists)
        final_vtt = build_vtt(merged)
        _, normalized_final, final_sha = parse_and_validate_vtt(final_vtt, max_duration_ms=duration_ms)
        coverage = compute_coverage_ratio(completed_ranges, duration_ms)
        client.finalize(
            asset_key=asset_key,
            lease_token=lease_token,
            vtt=normalized_final,
            checksum_sha256=final_sha,
            coverage_ratio=coverage,
            duration_ms=duration_ms,
        )
        return "completed"
    except SourceAccessBlockedError as exc:
        LOG.warning("Job %s blocked by source access (%s).", asset_key, str(exc)[:60])
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code="SOURCE_ACCESS_BLOCKED",
            blocked_source_access=True,
        )
        return "blocked_source_access"
    except Exception as exc:  # noqa: BLE001
        raw_msg = str(exc).strip()
        if raw_msg.startswith(("FFMPEG_EXTRACT_FAILED_", "TINYASR_CLI_EXIT_", "TINYASR_MODEL_NOT_READY", "SOURCE_")):
            safe_err = re.sub(r"[^A-Za-z0-9_:-]", "_", raw_msg.split(":", 1)[0])[:60]
        else:
            safe_err = type(exc).__name__.upper()[:60]
        LOG.exception("Job %s failed (%s)", asset_key, safe_err)
        client.fail(
            asset_key=asset_key,
            lease_token=lease_token,
            error_code=safe_err,
            blocked_source_access=False,
        )
        return "failed"
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)


def run_direct_job(cfg: RunnerConfig, engine: TinyAsrCliEngine) -> int:
    """Standalone workflow_dispatch mode writing chunks + full.vtt + v2 manifest.json locally."""
    if cfg.direct_tmdb_id <= 0:
        LOG.error("WOBI_TMDB_ID must be > 0 in direct mode.")
        return 2
    if cfg.direct_type == "tv" and (cfg.direct_season <= 0 or cfg.direct_episode <= 0):
        LOG.error("WOBI_SEASON and WOBI_EPISODE must be > 0 for TV in direct mode.")
        return 2
    if not cfg.direct_media_url or not cfg.direct_media_url.startswith("https://"):
        LOG.warning("No authorized HTTPS media_url provided; status=blocked_source_access (zero fabricated output).")
        return 0
    if not engine.is_ready():
        LOG.error("TINYASR_CLI_BIN / model / VAD not ready.")
        return 3

    duration_ms = probe_duration_ms(cfg.ffprobe_bin, cfg.direct_media_url)
    if not duration_ms or duration_ms <= 0:
        LOG.error("Unable to probe media duration for authorized source.")
        return 4

    asset_key = build_asset_key(
        cfg.direct_type,
        cfg.direct_tmdb_id,
        cfg.direct_season,
        cfg.direct_episode,
        cfg.direct_lang,
        cfg.model_version,
    )
    rel_base = build_base_dir(
        cfg.direct_type,
        cfg.direct_tmdb_id,
        cfg.direct_season,
        cfg.direct_episode,
        cfg.direct_lang,
    )
    out_dir = cfg.repo_root / rel_base
    chunks_dir = out_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    manifest_rel = f"{rel_base}/manifest.json"
    manifest_file = cfg.repo_root / manifest_rel

    chunk_ms = cfg.chunk_seconds * 1000
    overlap_ms = cfg.overlap_seconds * 1000
    chunks_meta: List[Dict[str, Any]] = []
    completed_ranges: List[Tuple[int, int]] = []
    chunk_cue_lists: List[List[VttCue]] = []

    with tempfile.TemporaryDirectory(prefix="wobi_tinyasr_direct_") as tmp:
        tmp_dir = Path(tmp)
        chunk_index = 0
        start_ms = 0
        while start_ms < duration_ms:
            end_ms = min(duration_ms, start_ms + chunk_ms)
            chunk_rel = f"{rel_base}/chunks/chunk_{chunk_index:05d}.vtt"
            chunk_file = cfg.repo_root / chunk_rel

            if chunk_file.exists():
                existing_text = chunk_file.read_text(encoding="utf-8")
                cues, _, digest = parse_and_validate_vtt(existing_text, max_duration_ms=duration_ms)
                chunks_meta.append(
                    {
                        "chunk_index": chunk_index,
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "state": "completed",
                        "vtt_path": chunk_rel,
                        "checksum_sha256": digest,
                        "cue_count": len(cues),
                    }
                )
                chunk_cue_lists.append(cues)
                completed_ranges.append((start_ms, end_ms))
                chunk_index += 1
                start_ms += chunk_ms
                continue

            extract_end_ms = min(duration_ms, end_ms + overlap_ms)
            wav_path = tmp_dir / f"chunk_{chunk_index:05d}.wav"
            cmd = build_ffmpeg_extract_wav_cmd(
                cfg.ffmpeg_bin,
                cfg.direct_media_url,
                wav_path,
                start_sec=start_ms / 1000.0,
                duration_sec=(extract_end_ms - start_ms) / 1000.0,
            )
            subprocess.run(cmd, check=True, timeout=240)

            raw_cues = engine.transcribe_wav_chunk(wav_path, offset_ms=start_ms, language=cfg.direct_lang)
            chunk_vtt = build_vtt(raw_cues)
            validated_cues, normalized_vtt, digest = parse_and_validate_vtt(chunk_vtt, max_duration_ms=duration_ms)
            chunk_file.write_text(normalized_vtt, encoding="utf-8")

            chunks_meta.append(
                {
                    "chunk_index": chunk_index,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "state": "completed",
                    "vtt_path": chunk_rel,
                    "checksum_sha256": digest,
                    "cue_count": len(validated_cues),
                }
            )
            chunk_cue_lists.append(validated_cues)
            completed_ranges.append((start_ms, end_ms))
            wav_path.unlink(missing_ok=True)
            chunk_index += 1
            start_ms += chunk_ms

    merged = merge_chunk_cues_with_overlap_dedupe(chunk_cue_lists)
    final_vtt = build_vtt(merged)
    final_cues, normalized_final, final_sha = parse_and_validate_vtt(final_vtt, max_duration_ms=duration_ms)
    final_rel = f"{rel_base}/full.vtt"
    (cfg.repo_root / final_rel).write_text(normalized_final, encoding="utf-8")

    coverage = compute_coverage_ratio(completed_ranges, duration_ms)
    status = "completed" if coverage >= 0.85 else "partial"
    manifest = build_v2_manifest_dict(
        asset_key=asset_key,
        content_type=cfg.direct_type,
        tmdb_id=cfg.direct_tmdb_id,
        season=cfg.direct_season if cfg.direct_type == "tv" else None,
        episode=cfg.direct_episode if cfg.direct_type == "tv" else None,
        language=cfg.direct_lang,
        model_version=cfg.model_version,
        status=status,
        duration_ms=duration_ms,
        coverage_ratio=coverage,
        completed_ranges=completed_ranges,
        chunks=chunks_meta,
        repo=cfg.github_repo,
        branch=cfg.github_branch,
        manifest_path=manifest_rel,
        final_vtt_path=final_rel if status == "completed" else None,
        checksum_sha256=final_sha if status == "completed" else None,
        total_cues=len(final_cues),
    )
    manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    LOG.info("Direct TinyASR finished for %s (status=%s, cues=%d, coverage=%.2f)", asset_key, status, len(final_cues), coverage)
    return 0


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    cfg = RunnerConfig.from_env()
    engine = TinyAsrCliEngine(cfg.tinyasr_cli_bin, cfg.model_path, cfg.vad_path)

    if cfg.mode == "direct":
        return run_direct_job(cfg, engine)

    if not cfg.coordinator_url or not cfg.worker_secret:
        LOG.error("Queue mode requires WOBI_COORDINATOR_URL and WOBI_ASR_WORKER_SECRET.")
        return 2

    client = CoordinatorClient(cfg.coordinator_url, cfg.worker_secret, cfg.worker_id, cfg.lease_seconds)
    processed = 0
    claim_rejections = 0
    outcomes: Dict[str, int] = {}
    while processed < cfg.max_jobs and claim_rejections < 10:
        lease_token = secrets.token_urlsafe(32)
        job = client.claim(lease_token)
        if not job.get("claimed"):
            err_code = str(job.get("error_code", "") or "").strip()
            status = str(job.get("status", "") or "").strip()
            if err_code or status == "blocked_source_access":
                LOG.warning("Coordinator rejected a claimable job (%s / %s); checking next job.", status or "rejected", err_code or "UNKNOWN")
                claim_rejections += 1
                outcomes["claim_rejected"] = outcomes.get("claim_rejected", 0) + 1
                continue
            LOG.info("No pending TinyASR jobs in queue (processed=%d, claim_rejections=%d).", processed, claim_rejections)
            break
        result = run_queue_job(cfg, client, engine, job, lease_token)
        outcomes[result] = outcomes.get(result, 0) + 1
        LOG.info("Processed job %s -> %s", job.get("asset_key"), result)
        processed += 1
    completed = outcomes.get("completed", 0)
    LOG.info("TinyASR queue summary: processed=%d completed=%d outcomes=%s", processed, completed, outcomes)
    if (processed > 0 or claim_rejections > 0) and completed == 0:
        print(f"::warning::TinyASR queue finished with 0 completed jobs (outcomes={outcomes}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
