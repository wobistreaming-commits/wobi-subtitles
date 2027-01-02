import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sync_subtitles import (  # noqa: E402
    align_cues_to_reference,
    sync_directory_with_reference,
)
from vtt_utils import parse_vtt  # noqa: E402


def _make_vtt(cues):
    lines = ["WEBVTT", ""]
    for idx, (start_ms, end_ms, text) in enumerate(cues, start=1):
        sh, rem = divmod(start_ms, 3_600_000)
        sm, rem = divmod(rem, 60_000)
        ss, sms = divmod(rem, 1000)
        eh, erem = divmod(end_ms, 3_600_000)
        em, erem = divmod(erem, 60_000)
        es, ems = divmod(erem, 1000)
        lines.append(f"{sh:02d}:{sm:02d}:{ss:02d}.{sms:03d} --> {eh:02d}:{em:02d}:{es:02d}.{ems:03d}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


class SyncSubtitlesTests(unittest.TestCase):
    def test_strong_auto_apply_rewrites_offset_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sub_dir = Path(tmpdir) / "movies" / "550" / "en"
            sub_dir.mkdir(parents=True)

            # 18 reference cues spanning 10s..180s
            ref_list = [(10_000 + i * 10_000, 12_000 + i * 10_000, f"Line {i}") for i in range(18)]
            # Candidate shifted earlier by -4.5s -> should detect +4500ms offset & STRONG_AUTO_APPLY
            cand_list = [(max(100, s - 4500), max(1000, e - 4500), t) for s, e, t in ref_list]

            (sub_dir / "reference.vtt").write_text(_make_vtt(ref_list), encoding="utf-8")
            (sub_dir / "1_webdl.vtt").write_text(_make_vtt(cand_list), encoding="utf-8")
            manifest = {
                "version": 1,
                "tmdb_id": 550,
                "type": "movie",
                "language": "en",
                "candidates": [{"id": "c1", "file": "1_webdl.vtt", "source_tag": "WEB-DL", "score": 90}],
            }
            (sub_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            res = sync_directory_with_reference(sub_dir)
            self.assertEqual(res["status"], "SYNCED")
            self.assertEqual(res["applied_count"], 1)

            updated_manifest = json.loads((sub_dir / "manifest.json").read_text(encoding="utf-8"))
            c1 = updated_manifest["candidates"][0]
            self.assertEqual(c1["sync_status"], "STRONG_AUTO_APPLY")
            self.assertLessEqual(abs(c1["sync_offset_ms"] - 4500), 100)

            _, rewritten_cues = parse_vtt((sub_dir / "1_webdl.vtt").read_text(encoding="utf-8"))
            self.assertLessEqual(abs(rewritten_cues[0].start_ms - 10_000), 100)

    def test_tie_between_equal_candidates_downgrades_to_needs_review_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sub_dir = Path(tmpdir) / "movies" / "551" / "en"
            sub_dir.mkdir(parents=True)

            ref_list = [(10_000 + i * 10_000, 12_000 + i * 10_000, f"Line {i}") for i in range(18)]
            cand_a = [(s - 3000, e - 3000, t) for s, e, t in ref_list]
            cand_b = [(s - 3000, e - 3000, t) for s, e, t in ref_list]

            orig_a = _make_vtt(cand_a)
            (sub_dir / "reference.vtt").write_text(_make_vtt(ref_list), encoding="utf-8")
            (sub_dir / "1_webdl.vtt").write_text(orig_a, encoding="utf-8")
            (sub_dir / "2_bluray.vtt").write_text(_make_vtt(cand_b), encoding="utf-8")
            manifest = {
                "version": 1,
                "tmdb_id": 551,
                "type": "movie",
                "language": "en",
                "candidates": [
                    {"id": "a", "file": "1_webdl.vtt", "source_tag": "WEB-DL", "score": 90},
                    {"id": "b", "file": "2_bluray.vtt", "source_tag": "BluRay", "score": 85},
                ],
            }
            (sub_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            res = sync_directory_with_reference(sub_dir)
            self.assertEqual(res["applied_count"], 1)  # Only runner-up #2 isn't downgraded when #1 loses margin; wait: winner downgraded!
            # Top candidate was downgraded to NEEDS_REVIEW so its file MUST NOT have been overwritten
            self.assertEqual((sub_dir / "1_webdl.vtt").read_text(encoding="utf-8"), orig_a)

            updated_manifest = json.loads((sub_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(updated_manifest["candidates"][0]["sync_status"], "NEEDS_REVIEW")
            self.assertLess(updated_manifest["candidates"][0]["sync_runner_up_margin"], 0.02)

    def test_single_segment_only_never_receives_strong_auto_apply(self):
        ref_list = [(10_000 + i * 10_000, 11_500 + i * 10_000, f"Line {i}") for i in range(18)]
        # All 8 target cues bunched in first 10 seconds only -> covered_segments == 1
        partial_target = [(10_000 + i * 1_000, 10_600 + i * 1_000, f"Sub {i}") for i in range(8)]
        _, ref_cues = parse_vtt(_make_vtt(ref_list))
        _, tgt_cues = parse_vtt(_make_vtt(partial_target))
        metrics = align_cues_to_reference(tgt_cues, ref_cues)
        self.assertNotEqual(metrics.verdict, "STRONG_AUTO_APPLY")


if __name__ == "__main__":
    unittest.main(verbosity=2)
