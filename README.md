# Wobi Subtitle Repository

Shared WebVTT subtitle storage for the Wobi Android app. Subtitle files and their manifests are published here so users can reuse the same generated subtitle instead of processing it independently.

## Repository layout

- `movies/{tmdb_id}/{language}/` — movie subtitle files and manifest.
- `tv/{tmdb_id}/s{season}/e{episode}/{language}/` — TV episode subtitle files and manifest.

Each language folder may contain WebVTT files and a `manifest.json` that lists the available candidates and their raw download URLs.

## Current contents

This repository currently includes an optional English subtitle alignment workflow:

- `.github/workflows/align-subtitles.yml`
- `scripts/align_subtitles.py`
- `scripts/requirements-align.txt`
- `tests/test_align_subtitles.py`

The alignment workflow does not generate subtitles or translate them. It compares existing English subtitle candidates against an authorized target-audio reference and only publishes an aligned candidate when its validation checks pass. See [ALIGNMENT.md](ALIGNMENT.md).

## Subtitle generation architecture

The intended next step is a centralized TinyASR worker that processes each unique media/audio version once and publishes timestamped VTT files plus the corresponding manifest here. The TinyASR model belongs on the worker, not in the Android APK. The central generation worker is not included or deployed by this repository yet.

## Translation

The automatic English-to-Sinhala translation workflow and its translation-only scripts and dependencies have been removed. This repository no longer runs an automatic Sinhala translation job.

## Safety

Only publish subtitles and media references that the operator is authorized to use. Never commit private cookies, credentials, signed media URLs, DRM keys, or other access secrets.
