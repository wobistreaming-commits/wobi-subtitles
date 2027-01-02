import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import align_subtitles as worker  # noqa: E402


class WebVttTests(unittest.TestCase):
    def test_parse_build_preserves_cue_id_settings_and_text(self):
        source = (
            "WEBVTT\n\n"
            "cue-one\n00:00:01.000 --> 00:00:02.000 align:start\nHello\n\n"
            "00:00:03.250 --> 00:00:04.500\nWorld\n"
        )
        header, cues = worker.parse_vtt(source)
        self.assertEqual(header, "WEBVTT")
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].cue_id, "cue-one")
        rebuilt = worker.build_vtt(header, cues)
        self.assertIn("align:start", rebuilt)
        self.assertIn("Hello", rebuilt)
        self.assertIn("World", rebuilt)

    def test_timestamp_parser_supports_short_and_long_webvtt_forms(self):
        self.assertEqual(worker.parse_time("00:02.500"), 2500)
        self.assertEqual(worker.parse_time("00:00:02.500"), 2500)
        self.assertEqual(worker.parse_time("00:00:02,500"), 2500)

    def test_srt_reader_accepts_comma_milliseconds(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "out.srt"
            file.write_text("1\n00:00:01,250 --> 00:00:02,500\nHello\n", encoding="utf-8")
            self.assertEqual(worker.read_srt_times(file), [(1250, 2500)])


class GateTests(unittest.TestCase):
    def test_identical_engine_output_has_zero_delta(self):
        result = worker.agreement_stats([(1000, 2000), (3000, 4000)], [(1000, 2000), (3000, 4000)])
        self.assertEqual(result["max_delta_ms"], 0)
        self.assertTrue(worker.validate_times([(1000, 2000), (3000, 4000)], 2, 5000)[0])

    def test_invalid_non_monotonic_output_is_rejected(self):
        valid, reason = worker.validate_times([(3000, 4000), (1000, 2000)], 2, 5000)
        self.assertFalse(valid)
        self.assertIn("non-monotonic", reason)


class ReferenceUrlTests(unittest.TestCase):
    @patch(
        "align_subtitles.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    def test_public_https_url_works_without_optional_allowlist(self, _mock_dns):
        with patch.dict(os.environ, {"WOBI_REFERENCE_ALLOWED_HOSTS": "", "WOBI_REFERENCE_HEADERS_JSON": ""}):
            url = "https://media.example.test/video.mp4"
            self.assertEqual(worker.validate_reference_url(url), url)

    @patch(
        "align_subtitles.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    def test_configured_allowlist_still_restricts_hosts(self, _mock_dns):
        with patch.dict(os.environ, {"WOBI_REFERENCE_ALLOWED_HOSTS": "approved.example.test"}):
            with self.assertRaisesRegex(ValueError, "allowlist"):
                worker.validate_reference_url("https://media.example.test/video.mp4")

    def test_custom_headers_still_require_host_allowlist(self):
        with patch.dict(
            os.environ,
            {"WOBI_REFERENCE_ALLOWED_HOSTS": "", "WOBI_REFERENCE_HEADERS_JSON": '{"User-Agent":"Wobi"}'},
        ):
            with self.assertRaisesRegex(ValueError, "is required"):
                worker.make_ffmpeg_headers()


class SafeDefaultTests(unittest.TestCase):
    def test_v2_partial_manifest_is_skipped(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            manifest_file = Path(folder) / "manifest.json"
            manifest_file.write_text(
                json.dumps({
                    "schema_version": 2,
                    "status": "partial",
                    "candidates": [
                        {"id": "progressive", "file": "manifest.json", "is_progressive": True}
                    ],
                }),
                encoding="utf-8",
            )
            report = worker.process_manifest(manifest_file, None, 8)
            self.assertEqual(report["status"], "SKIPPED_STATUS_PARTIAL")
            self.assertFalse(report["published"])
            worker.report_path(manifest_file).unlink(missing_ok=True)

    def test_v2_alignment_ignores_progressive_and_non_vtt_candidates(self):
        manifest = {
            "schema_version": 2,
            "status": "completed",
            "candidates": [
                {"id": "progressive", "file": "manifest.json", "is_progressive": True},
                {"id": "json", "file": "manifest.json"},
                {"id": "final", "file": "full.vtt"},
                {"id": "chunk", "file": "chunks/chunk_00000.vtt"},
            ],
        }
        self.assertEqual(
            [item["id"] for item in worker.usable_candidates(manifest)],
            ["final", "chunk"],
        )

    def test_no_reference_only_writes_report(self):
        base = ROOT / "movies" / "999999" / "en"
        base.mkdir(parents=True, exist_ok=True)
        source = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"
        (base / "candidate.vtt").write_text(source, encoding="utf-8")
        manifest = {
            "version": 1,
            "tmdb_id": 999999,
            "type": "movie",
            "language": "en",
            "candidates": [{"id": "test", "file": "candidate.vtt", "score": 10}],
        }
        manifest_file = base / "manifest.json"
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        before = manifest_file.read_text(encoding="utf-8")
        report = worker.process_manifest(manifest_file, None, 8)
        self.assertEqual(report["status"], "NEEDS_REFERENCE_MEDIA")
        self.assertFalse(report["published"])
        self.assertFalse((base / "auto_synced.vtt").exists())
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), before)
        (base / "candidate.vtt").unlink(missing_ok=True)
        manifest_file.unlink(missing_ok=True)
        report_file = worker.report_path(manifest_file)
        report_file.unlink(missing_ok=True)
        try:
            report_file.parent.rmdir()
        except OSError:
            pass
        try:
            (base / "en").rmdir()
        except OSError:
            pass
        try:
            base.parent.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    unittest.main()
