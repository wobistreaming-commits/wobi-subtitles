# Wobi Shared Subtitle Repository

Shared WebVTT storage and automation for the Wobi Android app. The repository stores finalized subtitle files and versioned manifests so multiple viewers can reuse the same subtitle asset.

## Workflows

- `.github/workflows/tinyasr-generate.yml` — server-side TinyASR generation. It listens for the Supabase coordinator's `repository_dispatch` event (`tinyasr_generate`) and can also be started manually. Manual modes are `queue`, `direct`, and `test`.
- `.github/workflows/tinyasr-tests.yml` — lightweight Python unit-test and syntax-check workflow. It runs on changes to the subtitle worker code and workflows; it does not download the ASR model.
- `.github/workflows/sync-subtitles.yml` — optional VTT-to-reference timeline sync quality gate (only folders with `reference.vtt`; incomplete/progressive assets are skipped by the script).\n- `.github/workflows/align-subtitles.yml` — optional alignment/quality gate for completed English subtitle manifests when an authorized target-audio reference is supplied. The script skips incomplete V2 manifests and progressive manifest pointers.

## V2 subtitle layout

- Movies: `movies/{tmdb_id}/en/manifest.json`, `full.vtt`, and `chunks/chunk_00000.vtt`.
- TV episodes: `tv/{tmdb_id}/s{season}/e{episode}/en/manifest.json`, `full.vtt`, and `chunks/chunk_00000.vtt`.

Only finalized V2 assets should be treated as complete subtitles. A partial manifest may expose progressive chunk metadata while generation is running; it is not a finalized `full.vtt`.

## Generation flow

1. Wobi asks the Supabase `wobi-subtitles` Edge Function for the English subtitle asset.
2. The coordinator deduplicates the asset in its queue and dispatches `tinyasr_generate` to this repository.
3. GitHub Actions runs the TinyASR CLI runner on a hosted Linux runner. It uses FFmpeg to extract bounded audio chunks, TinyASR to produce timestamped text, and the coordinator's authenticated worker endpoints to publish validated chunks and the final VTT.
4. The Edge Function publishes immutable VTT files and the V2 `manifest.json` to this repository using its server-side GitHub token.
5. Wobi can read the shared manifest/VTT while playback remains independent of subtitle generation.

The runner/model cache is on the GitHub Actions side; the Android APK does not contain or download the TinyASR model. This pipeline generates source-audio subtitles only. **Automatic Sinhala translation is not included.**

## GitHub Actions repository setup

Open **Settings → Actions → General → Workflow permissions** and enable **Read and write permissions**. The queue worker itself publishes through the Supabase coordinator; write permission is also required for the optional manual direct mode.

Add these repository secrets under **Settings → Secrets and variables → Actions**:

| Secret | Purpose |
|---|---|
| `WOBI_COORDINATOR_URL` | Supabase function URL, for example `https://<project-ref>.supabase.co/functions/v1/wobi-subtitles`. |
| `WOBI_ASR_WORKER_SECRET` | Random worker secret of at least 24 characters. It must exactly match the Supabase Edge Function secret. |
| `WOBI_AUTHORIZED_SOURCE_URL` | HTTPS server-side resolver that returns an authorized `media_url` and `duration_ms` for a queued asset. Required for queue mode. |
| `WOBI_AUTHORIZED_SOURCE_TOKEN` | Optional bearer token for the authorized source resolver. |

The resolver must provide access only to media the operator is authorized to process. It must not bypass DRM, provider authentication, or access controls. If the resolver has not been implemented and deployed yet, queue-mode generation is not ready; the workflow now fails early instead of spending runner time and marking queue jobs as blocked.

The manual `direct` mode accepts a media URL in the workflow form. Workflow inputs can be visible to repository collaborators, so **never enter signed URLs, private tokens, cookies, or other short-lived access credentials there**. Prefer the server-side queue resolver.

## Supabase coordinator setup

Deploy the Wobi migration and Edge Function before expecting app requests to generate subtitles:

- `supabase/migrations/20270102000023_wobi_tinyasr_subtitle_coordinator.sql`
- `supabase/functions/wobi-subtitles/`

Configure the Edge Function secrets:

- `GITHUB_SUBTITLES_REPO=wobistreaming-commits/wobi-subtitles`
- `GITHUB_SUBTITLES_BRANCH=main`
- `GITHUB_SUBTITLES_TOKEN` — a token with Contents read/write access to this repository.
- `WOBI_ASR_WORKER_SECRET` — the same value configured in the GitHub Actions repository secrets.
- `WOBI_DISPATCH_GITHUB_ACTIONS=true`

The GitHub token remains server-side in Supabase; it is never embedded in the APK or passed to clients.

## Local tests

Run both test suites from the repository root:

```bash
python3 -m unittest discover -s scripts -p "test_*.py" -v
python3 -m unittest discover -s tests -p "test_*.py" -v
python3 -m py_compile scripts/*.py
```

