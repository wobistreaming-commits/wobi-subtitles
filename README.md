
# Wobi Sinhala Subtitle Auto-Translator (GitHub Actions)

Drop-in pipeline for **`wobistreaming-commits/wobi-subtitles`** that automatically translates incoming English subtitles (`movies/**/en/*.vtt`, `tv/**/en/*.vtt`) into natural **spoken Sinhala (`si`)** and publishes matching `si/manifest.json` files compatible with Wobi's Supabase Edge Function and Android app.

## What's Inside

- `.github/workflows/translate-si.yml` — Triggered automatically on `push` (strictly watching `en/manifest.json` so each movie triggers once after all `.vtt` files finish uploading and `si/` commits never loop) and manually via `workflow_dispatch`.
- `scripts/translate_si.py` — **Dual-Engine Zero-Failover Pipeline**:
  1. **Offline Open-Source Engine (`NLLB-200-distilled-600M` + `CTranslate2 int8`)** — 100% free, zero API keys, zero rate limits, zero `429`/`503` server-busy errors. Cached automatically after first run.
  2. **Fast Parallel LLM Waterfall (optional secrets)** — `gemini-2.5-flash-lite` (thinking disabled) → `gemini-2.5-flash` → `OpenRouter` → per-chunk fallback to offline `NLLB-200 CT2`. Includes Pass-1 glossary extraction, 5-cue read-only overlap context, strict JSON ID checks, multi-key rotation, and exponential backoff with jitter.
- `scripts/sinhala_polish.py` — Safe spoken Sinhala (*kathana bhashawa*) regex post-processor preserving Unicode `ZWJ` (`U+200D`), HTML tags, speaker dashes, and mobile 2-line wrapping.
- `scripts/vtt_utils.py` — Deterministic WebVTT parser, smart mid-sentence joiner & proportional re-splitter, exact timestamp sync validator, and Wobi `si/manifest.json` generator.
- `scripts/test_translate_si.py` — Unit tests for the full pipeline.

## Setup in `wobistreaming-commits/wobi-subtitles`

1. Copy `.github/workflows/translate-si.yml` and the `scripts/` folder into the root of your `wobi-subtitles` repo.
2. In GitHub repo **Settings → Actions → General → Workflow permissions**, enable **Read and write permissions**.
3. **Mode A — 100% Offline, Zero API Keys, Zero Server Busy:**
   - Do **nothing else**! Leave secrets empty. The workflow automatically uses `NLLB-200-distilled-600M (CTranslate2 int8)` + broken-sentence joining + spoken Sinhala cleanup.
4. **Mode B — Fastest + Most Natural Spoken Sinhala (Recommended, Still Zero Failure):**
   - Go to **Settings → Secrets and variables → Actions → Repository secrets** and add any combination of:
     - `GEMINI_API_KEYS` — one or more comma-separated Gemini API keys (rotated automatically).
     - `OPENROUTER_API_KEY` — optional backup key when Google AI Studio is busy.
   - If every API hits `429`/`503`, leftover cues automatically fall back to offline `NLLB-200 CT2` so jobs never crash.

## Running Manually

Open **Actions → Auto-Translate Subtitles to Sinhala (Wobi) → Run workflow**:
- `engine`: `auto` (recommended), `nllb_ct2`, `gemini`, or `openrouter`
- `target_path`: optional path like `movies/550/en` or `tv/1396/s1/e2/en/1_webdl.vtt`
- `only_best_candidate`: `true` translates only the #1 highest-scored subtitle first for speed
- `max_files`: cap per run (default `10`)

## Verify Locally

```bash
python3 scripts/test_translate_si.py
```

## English subtitle auto-alignment

See [ALIGNMENT.md](ALIGNMENT.md) for the optional ALASS + FFsubsync workflow. It runs separately from the Sinhala translation workflow and only publishes a synchronized VTT when an authorized target-audio reference is supplied and both alignment engines pass the configured validation gate. Without target audio, the workflow creates a `NEEDS_REFERENCE_MEDIA` report and leaves source subtitles untouched.
