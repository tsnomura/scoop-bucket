# tsnomura Scoop Bucket

Personal [Scoop](https://scoop.sh/) bucket that automatically tracks Windows releases from public repositories under [`tsnomura`](https://github.com/tsnomura).

## Usage

```powershell
scoop bucket add tsnomura https://github.com/tsnomura/scoop-bucket
scoop install tsnomura/<app>
```

## How auto-sync works

`.github/workflows/sync-releases.yml` runs `scripts/sync_releases.py` every 6 hours (and on manual `workflow_dispatch` or `repository_dispatch`):

1. Scans all non-fork, non-archived public repositories of `tsnomura` (excluding entries listed in `config.json`).
2. Checks `releases/latest` for a Windows-compatible asset (`.zip` or portable `.exe`; installers like `*setup.exe` are ignored).
3. Creates `bucket/<repo>.json` automatically for new releases (detecting `.exe` binaries inside `.zip` archives), or updates `version`, `url`, and `hash` while preserving manual customizations (`bin`, `shortcuts`, `persist`, etc.).

## Triggering immediately from another repo's release workflow

If you want a release to appear immediately instead of waiting for the 6-hour schedule, add a step to that repository's release workflow with a Personal Access Token (`contents: write` on `tsnomura/scoop-bucket`):

```yaml
- name: Notify scoop-bucket
  run: |
    curl -X POST \
      -H "Accept: application/vnd.github+json" \
      -H "Authorization: Bearer ${{ secrets.SCOOP_BUCKET_TOKEN }}" \
      https://api.github.com/repos/tsnomura/scoop-bucket/dispatches \
      -d '{"event_type":"sync-releases"}'
```
