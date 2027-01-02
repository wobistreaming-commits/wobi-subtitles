# Wobi Shared Subtitle Repository

Shared English source-audio WebVTT storage and automation for the Wobi Android app. The repository stores finalized subtitle files and versioned manifests so multiple viewers can reuse the same asset.

## Workflows

- `.github/workflows/tinyasr-generate.yml` — TinyASR generation, triggered by the Supabase coordinator's `repository_dispatch` event (`tinyasr_generate`) or manually.
- `.github/workflows/tinyasr-tests.yml` — lightweight Python regression tests and syntax validation; it does not download the ASR model.
- `.github/workflows/sync-subtitles.yml` — optional VTT-to-reference sync quality gate.
- `.github/workflows/align-subtitles.yml` — optional alignment quality gate; partial V2 manifests and progressive entries are skipped.

## V2 subtitle layout

- Movies: `movies/{tmdb_id}/en/manifest.json`, `full.vtt`, and `chunks/chunk_00000.vtt`.
- TV episodes: `tv/{tmdb_id}/s{season}/e{episode}/en/manifest.json`, `full.vtt`, and `chunks/chunk_00000.vtt`.

Only `status: completed` V2 manifests represent finalized subtitle assets. Progressive chunks may be read during generation but are never treated as final `full.vtt` files by the alignment jobs.

## Source access and privacy

On a cache miss, Android sends its extracted HTTPS stream URL, optional expiry and duration, and only the `Referer`, `Origin`, and `User-Agent` headers to the Supabase coordinator.

The Edge Function:

1. Validates HTTPS URL syntax, DNS answers, and public IP ranges; private, reserved, loopback, and local-network destinations are rejected.
2. Allows only the three media headers above and validates their values.
3. Encrypts the short-lived source payload with AES-GCM using a key derived from `WOBI_ASR_WORKER_SECRET`. Only ciphertext and expiry are stored in `subtitle_jobs`.
4. Returns the decrypted source only to the worker that has successfully claimed a job using the matching `WOBI_ASR_WORKER_SECRET`.
5. Clears the encrypted source and expiry on completion, failure, expiry, or GitHub dispatch failure.

The worker independently validates the HTTPS URL and public IP resolution, checks the expiry, and preflights provider access. Provider HTTP 401, 403, or 410 responses are marked `blocked_source_access`; no synthetic or guessed subtitles are generated. Redirect targets are also checked for public HTTPS access.

No server-side source-resolver endpoint or `WOBI_AUTHORIZED_SOURCE_URL` secret is required. The raw URL and headers are not put into the GitHub dispatch payload or committed to this repository.

The Android APK never downloads TinyASR models and never runs ASR on-device. This pipeline generates English/source-audio WebVTT only; Sinhala auto-translation is not included.

## GitHub Actions setup

Open **Settings → Actions → General → Workflow permissions** and select **Read and write permissions**.

Add exactly these two repository secrets under **Settings → Secrets and variables → Actions → Repository secrets**:

| Secret | Value |
|---|---|
| `WOBI_COORDINATOR_URL` | `https://<project-ref>.supabase.co/functions/v1/wobi-subtitles` |
| `WOBI_ASR_WORKER_SECRET` | Strong random value of at least 24 characters; it must match the exact value configured in Supabase. |

The GitHub Actions workflow dispatches and calls the Supabase worker endpoints using these credentials. It does not need `WOBI_AUTHORIZED_SOURCE_URL` or `WOBI_AUTHORIZED_SOURCE_TOKEN`.

For optional manual `direct` test mode, a public HTTPS media URL can be entered in the workflow form. Do not put cookies, Authorization headers, or other private credentials in workflow inputs.

## Supabase secrets

Keep the GitHub Contents token server-side in Supabase only:

- `GITHUB_SUBTITLES_REPO=wobistreaming-commits/wobi-subtitles`
- `GITHUB_SUBTITLES_BRANCH=main`
- `GITHUB_SUBTITLES_TOKEN` — Contents write access to this repository.
- `WOBI_ASR_WORKER_SECRET` — same exact value as the GitHub Actions secret.
- `WOBI_DISPATCH_GITHUB_ACTIONS=true` (optional; defaults to true).

Never place `GITHUB_SUBTITLES_TOKEN` or `WOBI_ASR_WORKER_SECRET` in the APK or Android repository secrets.

## Local tests

Run from the repository root:

```bash
python3 -m unittest discover -s scripts -p "test_*.py" -v
python3 -m unittest discover -s tests -p "test_*.py" -v
python3 -m py_compile scripts/*.py
```
