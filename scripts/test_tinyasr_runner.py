"""Unit tests for Wobi TinyASR GitHub Actions runner, validator, and v2 sync compatibility."""

from __future__ import annotations

import json
import socket
import sys
import urllib.error
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sync_subtitles import sync_directory_with_reference  # noqa: E402
from tinyasr_runner import (  # noqa: E402
    RunnerConfig,
    SourceAccessBlockedError,
    _HLS_EXT_FLAGS_CACHE,
    _extract_existing_completed_chunks,
    _needs_hls_extension_override,
    _sanitize_ffmpeg_stderr,
    _supported_hls_extension_args,
    build_asset_key,
    build_base_dir,
    build_ffmpeg_extract_wav_cmd,
    build_http_header_block,
    parse_hls_vod_duration_ms,
    parse_tinyasr_jsonl,
    preflight_media_source,
    probe_duration_ms,
    run_queue_job,
    sanitize_media_headers,
    validate_public_https_media_url,
)
from vtt_validator import (  # noqa: E402
    VttCue,
    WordToken,
    build_v2_manifest_dict,
    build_vtt,
    compute_coverage_ratio,
    group_words_into_cues,
    merge_chunk_cues_with_overlap_dedupe,
    parse_and_validate_vtt,
    sha256_hex,
)


class TinyAsrRunnerTests(unittest.TestCase):
    def test_asset_key_and_paths(self) -> None:
        self.assertEqual(build_asset_key("movie", 550, 0, 0, "en"), "movie:550:en:tinyasr-v1")
        self.assertEqual(build_asset_key("tv", 1396, 1, 2, "en"), "tv:1396:s1:e2:en:tinyasr-v1")
        self.assertEqual(build_base_dir("movie", 550, 0, 0, "en"), "movies/550/en")
        self.assertEqual(build_base_dir("tv", 1396, 1, 2, "en"), "tv/1396/s1/e2/en")

    def test_parse_tinyasr_jsonl_ignores_partials_and_groups_words(self) -> None:
        jsonl = "\n".join(
            [
                json.dumps({"type": "partial", "text": "ignore me", "start": 0.1, "end": 0.5}),
                json.dumps({"text": "Hello", "start": 1.0, "end": 1.3}),
                json.dumps({"text": "world.", "start": 1.35, "end": 1.8}),
                json.dumps({"text": "Next", "start": 4.0, "end": 4.3}),
                json.dumps({"text": "line.", "start": 4.35, "end": 4.8}),
            ]
        )
        cues = parse_tinyasr_jsonl(jsonl, offset_ms=10_000)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start_ms, 11_000)
        self.assertEqual(" ".join(cues[0].lines), "Hello world.")
        self.assertEqual(cues[1].start_ms, 14_000)

    def test_parse_tinyasr_jsonl_supports_json_arrays(self) -> None:
        jsonl = "\n".join(
            [
                json.dumps(
                    [
                        {"text": "Hello", "start": 0.5, "end": 0.8},
                        {"text": "TinyASR.", "start": 0.85, "end": 1.4},
                    ]
                ),
                json.dumps([{"text": "Works!", "start": 4.0, "end": 4.5}]),
            ]
        )
        cues = parse_tinyasr_jsonl(jsonl, offset_ms=5_000)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start_ms, 5_500)
        self.assertEqual(" ".join(cues[0].lines), "Hello TinyASR.")
        self.assertEqual(cues[1].start_ms, 9_000)

    def test_word_grouping_and_overlap_dedupe(self) -> None:
        words = [
            WordToken("First", 0, 300),
            WordToken("sentence.", 350, 800),
            WordToken("Second", 900, 1200),
            WordToken("one.", 1250, 1600),
        ]
        cues = group_words_into_cues(words)
        self.assertTrue(len(cues) >= 1)
        self.assertTrue(build_vtt(cues).startswith("WEBVTT"))

        chunk0 = [VttCue(0, 2000, ("Opening line",)), VttCue(118_000, 121_000, ("Overlap dialogue",))]
        chunk1 = [VttCue(118_250, 121_100, ("Overlap dialogue",)), VttCue(122_000, 125_000, ("After",))]
        merged = merge_chunk_cues_with_overlap_dedupe([chunk0, chunk1])
        self.assertEqual(len(merged), 3)
        self.assertAlmostEqual(compute_coverage_ratio([(0, 60_000), (50_000, 120_000)], 120_000), 1.0)

    def test_v2_manifest_builder_and_checksum(self) -> None:
        manifest = build_v2_manifest_dict(
            asset_key="movie:550:en:tinyasr-v1",
            content_type="movie",
            tmdb_id=550,
            season=None,
            episode=None,
            language="en",
            model_version="tinyasr-v1",
            status="partial",
            duration_ms=240_000,
            coverage_ratio=0.5,
            completed_ranges=[(0, 120_000)],
            chunks=[
                {
                    "chunk_index": 0,
                    "start_ms": 0,
                    "end_ms": 120_000,
                    "state": "completed",
                    "vtt_path": "movies/550/en/chunks/chunk_00000.vtt",
                    "checksum_sha256": "a" * 64,
                    "cue_count": 10,
                }
            ],
            repo="wobistreaming-commits/wobi-subtitles",
            branch="main",
            manifest_path="movies/550/en/manifest.json",
            total_cues=10,
        )
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["status"], "partial")
        self.assertTrue(manifest["candidates"][0]["is_progressive"])
        self.assertTrue(manifest["candidates"][0]["raw_url"].startswith("https://raw.githubusercontent.com/"))

        raw = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nOk\n"
        cues, _, digest = parse_and_validate_vtt(raw, expected_sha256=sha256_hex(raw))
        self.assertEqual(len(cues), 1)
        self.assertEqual(len(digest), 64)

    def test_ffmpeg_cmd_is_shell_free(self) -> None:
        cmd = build_ffmpeg_extract_wav_cmd("ffmpeg", "https://auth.example/video.mp4", Path("/tmp/a.wav"), start_sec=0.0, duration_sec=123.0)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("16000", cmd)
        self.assertIn("pcm_s16le", cmd)

    def test_non_https_credentials_fragment_and_unsupported_ports_are_rejected(self) -> None:
        invalid_urls = [
            "http://media.example.test/video.mp4",
            "https://user:pass@media.example.test/video.mp4",
            "https://media.example.test:8080/video.mp4",
            "https://media.example.test/video.mp4#fragment",
        ]
        for url in invalid_urls:
            with self.subTest(url=url), self.assertRaises(SourceAccessBlockedError):
                validate_public_https_media_url(url)

    def test_loopback_ip_literal_is_rejected_without_dns(self) -> None:
        for url in ("https://127.0.0.1/admin", "https://169.254.169.254/latest/meta-data"):
            with self.subTest(url=url), self.assertRaises(SourceAccessBlockedError):
                validate_public_https_media_url(url)

    def test_source_expiry_is_checked_before_provider_preflight(self) -> None:
        cfg = RunnerConfig(
            mode="queue",
            coordinator_url="https://example.supabase.co/functions/v1/wobi-subtitles",
            worker_secret="x" * 32,
            worker_id="gha-expiry-test",
            tinyasr_cli_bin="tinyasr-cli",
            model_path="",
            vad_path="",
            model_version="tinyasr-v1",
            direct_media_url=None,
            direct_type="movie",
            direct_tmdb_id=550,
            direct_season=0,
            direct_episode=0,
            direct_lang="en",
            repo_root=Path("."),
            github_repo="wobistreaming-commits/wobi-subtitles",
            github_branch="main",
        )
        job = {
            "media_url": "https://media.example.test/video.m3u8",
            "media_expires_at": "2000-01-01T00:00:00Z",
        }
        with patch("tinyasr_runner.validate_public_https_media_url", return_value=job["media_url"]), \
             patch("tinyasr_runner.preflight_media_source") as preflight:
            with self.assertRaises(SourceAccessBlockedError):
                from tinyasr_runner import resolve_authorized_media_source
                resolve_authorized_media_source(cfg, job)
            preflight.assert_not_called()

    @patch(
        "tinyasr_runner.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    def test_public_https_source_url_passes_ssrf_guard(self, _mock_dns) -> None:
        url = "https://media.example.test/video/master.m3u8?token=short-lived"
        self.assertEqual(validate_public_https_media_url(url), url)

    @patch(
        "tinyasr_runner.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 443))],
    )
    def test_private_dns_answer_is_rejected(self, _mock_dns) -> None:
        with self.assertRaises(SourceAccessBlockedError):
            validate_public_https_media_url("https://media.example.test/video.mp4")

    @patch("tinyasr_runner.socket.getaddrinfo", side_effect=socket.gaierror("DNS unavailable"))
    def test_dns_failure_is_rejected_closed(self, _mock_dns) -> None:
        with self.assertRaises(SourceAccessBlockedError):
            validate_public_https_media_url("https://unresolved.example.test/video.mp4")

    @patch(
        "tinyasr_runner.socket.getaddrinfo",
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.2", 443)),
        ],
    )
    def test_mixed_public_and_private_dns_answers_are_rejected(self, _mock_dns) -> None:
        with self.assertRaises(SourceAccessBlockedError):
            validate_public_https_media_url("https://mixed.example.test/video.mp4")

    def test_source_headers_are_allowlisted_and_control_safe(self) -> None:
        headers = sanitize_media_headers(
            {
                "Referer": "https://provider.example/watch/42",
                "ORIGIN": "https://provider.example/",
                "user-agent": "WobiAndroid/1.0",
                "Cookie": "session=must-not-leak",
                "Authorization": "Bearer must-not-leak",
                "X-Forwarded-For": "127.0.0.1",
                "User-Agent-Extra": "not-allowed",
                "Referer-Injected": "https://bad.example/\\r\\nX-Evil: yes",
            }
        )
        self.assertEqual(set(headers), {"Referer", "Origin", "User-Agent"})
        self.assertEqual(headers["Origin"], "https://provider.example")
        self.assertNotIn("session=must-not-leak", build_http_header_block(headers))
        self.assertNotIn("Bearer must-not-leak", build_http_header_block(headers))
        self.assertNotIn("X-Evil", build_http_header_block(headers))

        injected = sanitize_media_headers(
            {"Referer": "https://provider.example/watch\r\nX-Evil: yes"}
        )
        self.assertEqual(injected, {})

    def test_ffmpeg_command_passes_only_safe_headers(self) -> None:
        cmd = build_ffmpeg_extract_wav_cmd(
            "ffmpeg",
            "https://media.example.test/video.m3u8",
            Path("/tmp/a.wav"),
            start_sec=0.0,
            duration_sec=60.0,
            headers={
                "Referer": "https://provider.example/watch",
                "User-Agent": "Wobi",
                "Cookie": "private=1",
            },
        )
        header_index = cmd.index("-headers")
        header_block = cmd[header_index + 1]
        self.assertIn("Referer: https://provider.example/watch", header_block)
        self.assertIn("User-Agent: Wobi", header_block)
        self.assertNotIn("Cookie", header_block)
        self.assertIn("-allowed_extensions", cmd)
        mp4_cmd = build_ffmpeg_extract_wav_cmd(
            "ffmpeg",
            "https://media.example.test/video.mp4",
            Path("/tmp/a.wav"),
            start_sec=0.0,
            duration_sec=60.0,
        )
        self.assertNotIn("-allowed_extensions", mp4_cmd)

    def test_hls_vod_duration_parser_and_stderr_sanitizer(self) -> None:
        vod = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.000,\nseg0.jpg\n#EXTINF:4.500,\nseg1.jpg\n#EXT-X-ENDLIST\n"
        live = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.000,\nseg0.ts\n"
        self.assertEqual(parse_hls_vod_duration_ms(vod), 10_500)
        self.assertIsNone(parse_hls_vod_duration_ms(live))
        sanitized = _sanitize_ffmpeg_stderr("Error opening https://cdn.example/master.m3u8?token=SECRET123: 403")
        self.assertNotIn("SECRET123", sanitized)
        self.assertIn("<url>", sanitized)

    @patch("tinyasr_runner.probe_hls_playlist_duration_ms", return_value=(True, 123_456))
    @patch("tinyasr_runner.subprocess.run")
    @patch("tinyasr_runner.shutil.which", return_value="/usr/bin/ffprobe")
    @patch("tinyasr_runner.validate_public_https_media_url", return_value="https://media.example.test/stream?token=abc")
    def test_probe_duration_falls_back_to_hls_extinf_when_ffprobe_returns_na(
        self, _url_mock, _which_mock, run_mock, _hls_mock
    ) -> None:
        proc = MagicMock(returncode=0, stdout="N/A\nN/A\n", stderr="")
        run_mock.return_value = proc
        self.assertEqual(probe_duration_ms("ffprobe", "https://media.example.test/stream?token=abc"), 123_456)

    def test_hls_segment_extension_detection_and_override_flags(self) -> None:
        self.assertTrue(_needs_hls_extension_override("URL <url> is not in allowed_segment_extensions"))
        self.assertTrue(_needs_hls_extension_override("not a common multimedia extension"))
        self.assertTrue(_needs_hls_extension_override("set extension_picky to 0"))
        self.assertFalse(_needs_hls_extension_override("Connection reset by peer"))

        fake_bin = "ffmpeg-modern-test"
        _HLS_EXT_FLAGS_CACHE.pop(fake_bin, None)
        help_out = (
            " -allowed_extensions <string>\n"
            " -allowed_segment_extensions <string>\n"
            " -extension_picky <boolean>\n"
        )
        with patch("tinyasr_runner.subprocess.run", return_value=MagicMock(stdout=help_out, stderr="")):
            args = _supported_hls_extension_args(fake_bin)
        _HLS_EXT_FLAGS_CACHE.pop(fake_bin, None)
        self.assertEqual(
            args,
            ["-allowed_extensions", "ALL", "-allowed_segment_extensions", "ALL", "-extension_picky", "0"],
        )

    @patch("tinyasr_runner.urllib.request.build_opener")
    @patch("tinyasr_runner.validate_public_https_media_url", return_value="https://media.example.test/blocked.m3u8")
    def test_provider_401_403_410_become_blocked_source_access(self, _url_mock, opener_mock) -> None:
        opener = MagicMock()
        opener_mock.return_value = opener
        for status in (401, 403, 410):
            with self.subTest(status=status):
                opener.open.side_effect = urllib.error.HTTPError(
                    "https://media.example.test/blocked.m3u8",
                    status,
                    "Provider blocked GitHub Actions",
                    {},
                    None,
                )
                with self.assertRaises(SourceAccessBlockedError):
                    preflight_media_source("https://media.example.test/blocked.m3u8")

    @patch("tinyasr_runner.urllib.request.build_opener")
    @patch("tinyasr_runner.validate_public_https_media_url", return_value="https://media.example.test/master.m3u8")
    def test_preflight_retries_without_range_on_405_or_416(self, _url_mock, opener_mock) -> None:
        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.geturl.return_value = "https://media.example.test/master.m3u8"
        opener = MagicMock()
        opener.open.side_effect = [
            urllib.error.HTTPError("https://media.example.test/master.m3u8", 405, "Method Not Allowed", {}, None),
            ok_resp,
        ]
        opener_mock.return_value = opener
        final_url = preflight_media_source("https://media.example.test/master.m3u8")
        self.assertEqual(final_url, "https://media.example.test/master.m3u8")
        self.assertEqual(opener.open.call_count, 2)
        first_req = opener.open.call_args_list[0].args[0]
        second_req = opener.open.call_args_list[1].args[0]
        self.assertIn("Range", first_req.headers)
        self.assertNotIn("Range", second_req.headers)
        self.assertIn("User-agent", second_req.headers)

    def test_blocked_source_access_never_fabricates_transcript(self) -> None:
        cfg = RunnerConfig(
            mode="queue",
            coordinator_url="https://example.supabase.co/functions/v1/wobi-subtitles",
            worker_secret="x" * 32,
            worker_id="gha-test",
            tinyasr_cli_bin="/nonexistent/tinyasr-cli",
            model_path="",
            vad_path="",
            model_version="tinyasr-v1",
            direct_media_url=None,
            direct_type="movie",
            direct_tmdb_id=0,
            direct_season=0,
            direct_episode=0,
            direct_lang="en",
            repo_root=Path("."),
            github_repo="wobistreaming-commits/wobi-subtitles",
            github_branch="main",
        )
        client = MagicMock()
        engine = MagicMock()
        job = {"asset_key": "movie:550:en:tinyasr-v1", "language": "en"}
        result = run_queue_job(cfg, client, engine, job, "tok" * 10)
        self.assertEqual(result, "blocked_source_access")
        client.fail.assert_called_once()
        kwargs = client.fail.call_args.kwargs
        self.assertTrue(kwargs["blocked_source_access"])
        self.assertEqual(kwargs["error_code"], "SOURCE_ACCESS_BLOCKED")
        engine.transcribe_wav_chunk.assert_not_called()

    def test_extract_existing_completed_chunks_for_recovery(self) -> None:
        job = {
            "chunks": [
                {"chunk_index": 0, "start_ms": 0, "end_ms": 120_000, "state": "completed"},
                {"chunk_index": 1, "start_ms": 120_000, "end_ms": 240_000, "state": "failed"},
            ]
        }
        indices, ranges = _extract_existing_completed_chunks(job)
        self.assertEqual(indices, {0})
        self.assertEqual(ranges, [(0, 120_000)])

    def test_sync_subtitles_skips_partial_v2_manifest_and_progressive_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sub_dir = Path(tmp) / "movies" / "550" / "en"
            sub_dir.mkdir(parents=True)
            (sub_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "status": "partial",
                        "candidates": [{"id": "prog", "file": "manifest.json", "is_progressive": True}],
                    }
                ),
                encoding="utf-8",
            )
            res = sync_directory_with_reference(sub_dir)
            self.assertEqual(res["status"], "SKIPPED_STATUS_PARTIAL")


if __name__ == "__main__":
    unittest.main(verbosity=2)
