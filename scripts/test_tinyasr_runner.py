"""Unit tests for Wobi TinyASR GitHub Actions runner, validator, and v2 sync compatibility."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sync_subtitles import sync_directory_with_reference  # noqa: E402
from tinyasr_runner import (  # noqa: E402
    RunnerConfig,
    _extract_existing_completed_chunks,
    build_asset_key,
    build_base_dir,
    build_ffmpeg_extract_wav_cmd,
    parse_tinyasr_jsonl,
    run_queue_job,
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
            source_resolver_url=None,
            source_resolver_token=None,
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
