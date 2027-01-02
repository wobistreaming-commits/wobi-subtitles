# Wobi English subtitle alignment

The existing Supabase `wobi-subtitles` function searches SubDL, cleans candidate files and stores English VTT files plus `manifest.json` here. This optional GitHub Actions worker aligns those candidates against the **actual target audio** with ALASS and FFsubsync.

The Android app discovers stream links at playback time. A GitHub-hosted runner cannot automatically inspect that playback session. A push-triggered run without a target reference therefore creates a `NEEDS_REFERENCE_MEDIA` report only; it never changes source VTTs or claims they are synchronized.

## Setup

1. Add `.github/workflows/align-subtitles.yml`, `scripts/align_subtitles.py` and `scripts/requirements-align.txt` to the `wobistreaming-commits/wobi-subtitles` repository. Keep the existing Sinhala translation workflow intact.
2. In repository Settings → Actions → General, enable **Read and write permissions** for `GITHUB_TOKEN` so a verified output can be committed.
3. `WOBI_REFERENCE_ALLOWED_HOSTS` is now optional for ordinary credential-free HTTPS media URLs that resolve only to public IP addresses. Set it only when you want an extra host restriction. If you configure `WOBI_REFERENCE_HEADERS_JSON` for custom request headers, the host allowlist becomes mandatory so those headers are not sent to an unrestricted host.
4. Only when an approved source requires additional non-secret request headers, configure `WOBI_REFERENCE_HEADERS_JSON` as a repository secret. Do not include private cookies, DRM keys, or secrets to bypass access controls.

## Manual run

Open Actions → **Align English Subtitles to Target Media (Wobi)** → Run workflow.

- `target_manifest`: for example `movies/550/en/manifest.json` or `tv/1396/s1/e2/en/manifest.json`.
- `reference_media_url`: a direct HTTPS URL to media you are authorized to access and that is not DRM-protected or encrypted. Inputs are visible to repository collaborators; do not paste signed/private URLs, cookies, or credentials.
- `max_candidates`: 1–20; defaults to 8.

## Validation gate

ALASS is the primary alignment engine; FFsubsync independently cross-checks the resulting timeline. Cue count, cue order, interval validity, duration bounds and inter-engine agreement are validated. The initial agreement gate is provisional: median delta ≤250 ms, p95 ≤750 ms and maximum ≤2500 ms. Calibrate against a labelled real-media test set before relying on automatic publication at scale. Only a passing candidate is published as `auto_synced.vtt`; original candidates remain unchanged. Weak results stay in `NEEDS_REVIEW`.

This is a conservative starting implementation, not a guarantee of perfect synchronization. It requires no VPS; GitHub-hosted runners do the work. The existing Sinhala translation workflow remains separate.
