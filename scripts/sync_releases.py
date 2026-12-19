#!/usr/bin/env python3
"""Sync public GitHub releases of an owner into Scoop bucket manifests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BUCKET_DIR = ROOT / "bucket"
CONFIG_PATH = ROOT / "config.json"

GITHUB_API = "https://api.github.com"
USER_AGENT = "tsnomura-scoop-bucket-sync"

NON_WINDOWS_TOKENS = (
    "linux",
    "darwin",
    "macos",
    "macosx",
    "osx",
    "ubuntu",
    "debian",
    "fedora",
    "freebsd",
    "openbsd",
    "netbsd",
    "android",
    "ios",
    "apple",
    "appimage",
)

INSTALLER_TOKENS = (
    "setup",
    "installer",
    "install",
    "uninstall",
    "unins",
    "vc_redist",
)

IGNORED_EXE_PATTERNS = (
    re.compile(r"^unins\d*\.exe$", re.IGNORECASE),
    re.compile(r"uninstall", re.IGNORECASE),
    re.compile(r"setup", re.IGNORECASE),
    re.compile(r"installer", re.IGNORECASE),
    re.compile(r"vc_redist", re.IGNORECASE),
    re.compile(r"crashpad", re.IGNORECASE),
)


def github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def api_get(url: str) -> Any | None:
    req = urllib.request.Request(url, headers=github_headers())
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def list_public_repos(owner: str) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    page = 1
    while True:
        url = (
            f"{GITHUB_API}/users/{owner}/repos"
            f"?type=public&per_page=100&page={page}&sort=full_name"
        )
        batch = api_get(url)
        if not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return repos


def score_windows_asset(asset: dict[str, Any]) -> int:
    """Return a positive score if the asset is a suitable Windows Scoop package, else 0."""
    name = asset.get("name", "")
    lower = name.lower()

    if any(tok in lower for tok in NON_WINDOWS_TOKENS):
        return 0

    is_zip = lower.endswith(".zip")
    is_exe = lower.endswith(".exe")
    if not (is_zip or is_exe):
        return 0

    if is_exe and any(tok in lower for tok in INSTALLER_TOKENS):
        return 0

    has_win = any(tok in lower for tok in ("windows", "win64", "win32", "win-", "-win", "_win", "win_"))
    has_x64 = any(tok in lower for tok in ("x86_64", "amd64", "x64", "win64"))
    has_arm = any(tok in lower for tok in ("arm64", "aarch64"))
    has_x86 = any(tok in lower for tok in ("i686", "i386", "win32")) or (
        "x86" in lower and "x86_64" not in lower
    )

    score = 0
    if is_zip:
        score += 100
    elif is_exe:
        score += 40

    if has_win:
        score += 50
    if has_x64:
        score += 20
    if has_arm:
        score -= 15
    if has_x86:
        score -= 10

    return max(score, 1)


def select_windows_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidates = []
    for asset in assets:
        score = score_windows_asset(asset)
        if score > 0:
            candidates.append((score, asset))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def download_and_hash(url: str, dest: Path) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    hasher = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=120) as resp, dest.open("wb") as fh:
        while True:
            chunk = resp.read(1024 * 128)
            if not chunk:
                break
            fh.write(chunk)
            hasher.update(chunk)
    return hasher.hexdigest()


def inspect_zip(zip_path: Path) -> tuple[str | None, list[str]]:
    """Inspect a zip archive and return (extract_dir, bin_exes)."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = [info.filename for info in zf.infolist() if not info.is_dir()]

    if not names:
        return None, []

    # Check if all files are nested under a single top-level directory
    top_dirs = {n.split("/", 1)[0] for n in names if "/" in n}
    has_root_files = any("/" not in n for n in names)
    extract_dir: str | None = None
    rel_names = names
    if not has_root_files and len(top_dirs) == 1:
        only_dir = next(iter(top_dirs))
        prefix = f"{only_dir}/"
        if all(n.startswith(prefix) for n in names):
            extract_dir = only_dir
            rel_names = [n[len(prefix) :] for n in names]

    exes: list[str] = []
    for rel in rel_names:
        if not rel.lower().endswith(".exe"):
            continue
        base = rel.rsplit("/", 1)[-1]
        if any(pat.search(base) for pat in IGNORED_EXE_PATTERNS):
            continue
        exes.append(rel)

    if not exes:
        return extract_dir, []

    # Prefer root-level exes; otherwise pick the shallowest depth
    min_depth = min(e.count("/") for e in exes)
    selected = sorted(e for e in exes if e.count("/") == min_depth)
    return extract_dir, selected


def normalize_version(tag: str) -> str:
    return tag.lstrip("vV")


def format_bin(exes: list[str]) -> str | list[str] | None:
    if not exes:
        return None
    if len(exes) == 1:
        return exes[0]
    return exes


def build_or_update_manifest(
    repo: dict[str, Any],
    release: dict[str, Any],
    asset: dict[str, Any],
    manifest_path: Path,
) -> bool:
    """Create or update a manifest file. Returns True if written/changed."""
    repo_name: str = repo["name"]
    version = normalize_version(release["tag_name"])
    asset_url: str = asset["browser_download_url"]
    asset_name: str = asset["name"]

    existing: dict[str, Any] | None = None
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        if existing.get("version") == version and existing.get("url") == asset_url:
            print(f"[skip] {repo_name} ({version}) is already up to date.")
            return False

    print(f"[sync] {repo_name} -> {version} ({asset_name})")
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_file = Path(tmpdir) / asset_name
        sha256 = download_and_hash(asset_url, tmp_file)

        extract_dir: str | None = None
        detected_bins: list[str] = []
        if asset_name.lower().endswith(".zip"):
            extract_dir, detected_bins = inspect_zip(tmp_file)
        elif asset_name.lower().endswith(".exe"):
            detected_bins = [asset_name]

    description = (repo.get("description") or "").strip()
    homepage = repo.get("homepage") or repo["html_url"]
    license_id = (repo.get("license") or {}).get("spdx_id")
    if license_id in (None, "", "NOASSERTION"):
        license_id = "Unknown"

    if existing is not None:
        manifest = dict(existing)
        manifest["version"] = version
        manifest["url"] = asset_url
        manifest["hash"] = sha256
        if not manifest.get("description") and description:
            manifest["description"] = description
        if "bin" not in manifest and detected_bins:
            manifest["bin"] = format_bin(detected_bins)
        if "extract_dir" in manifest:
            if extract_dir:
                manifest["extract_dir"] = extract_dir
            else:
                manifest.pop("extract_dir", None)
    else:
        manifest = {
            "version": version,
            "description": description or f"{repo_name} (from {repo['full_name']})",
            "homepage": homepage,
            "license": license_id,
            "url": asset_url,
            "hash": sha256,
        }
        if extract_dir:
            manifest["extract_dir"] = extract_dir
        bin_val = format_bin(detected_bins)
        if bin_val is not None:
            if (
                asset_name.lower().endswith(".exe")
                and isinstance(bin_val, str)
                and bin_val.lower() != f"{repo_name.lower()}.exe"
            ):
                manifest["bin"] = [[bin_val, repo_name.lower()]]
            else:
                manifest["bin"] = bin_val

    BUCKET_DIR.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(manifest, indent=4, ensure_ascii=False) + "\n"
    if manifest_path.exists() and manifest_path.read_text(encoding="utf-8") == rendered:
        return False

    manifest_path.write_text(rendered, encoding="utf-8", newline="\n")
    print(f"[wrote] {manifest_path.relative_to(ROOT)}")
    return True


def main() -> int:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    owner: str = config["owner"]
    exclude = {name.lower() for name in config.get("exclude", [])}

    repos = list_public_repos(owner)
    print(f"Found {len(repos)} public repositories for {owner}.")

    changed = False
    for repo in repos:
        name = repo["name"]
        if repo.get("fork") or repo.get("archived") or name.lower() in exclude:
            continue

        release = api_get(f"{GITHUB_API}/repos/{owner}/{name}/releases/latest")
        if not release or release.get("draft") or release.get("prerelease"):
            print(f"[none] {name}: no stable release.")
            continue

        asset = select_windows_asset(release.get("assets", []))
        if not asset:
            print(f"[none] {name} ({release['tag_name']}): no Windows asset found.")
            continue

        manifest_path = BUCKET_DIR / f"{name.lower()}.json"
        if build_or_update_manifest(repo, release, asset, manifest_path):
            changed = True

    if changed:
        print("Manifest updates completed.")
    else:
        print("No manifest changes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
