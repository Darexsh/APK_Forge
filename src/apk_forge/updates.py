from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from apk_forge.errors import ForgeError
from apk_forge.models import ManagedApp, MppSource
from apk_forge.mpp import (
    compatible_versions,
    download_mpp,
    download_release_mpp_asset,
    is_newer_version,
    list_release_mpp_assets,
)
from apk_forge.releases import source_version_name
from apk_forge.tools import resolve_morphe_cli


@dataclass(frozen=True)
class AvailableSourceUpdate:
    app_id: str
    app_name: str
    current_version: str
    available_version: str
    mpp_asset: str


def find_available_source_updates(
    apps: tuple[ManagedApp, ...],
    workspace_root: Path,
    morphe_cli_jar: Path | None = None,
    github_token: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[AvailableSourceUpdate, ...]:
    """Find newer app versions supported by MPP assets for apps queued to build."""
    if not apps:
        return ()

    try:
        resolved_cli = resolve_morphe_cli(workspace_root, morphe_cli_jar, github_token)
    except (ForgeError, OSError) as exc:
        if progress is not None:
            progress(f"Could not check for newer source versions: {exc}")
        return ()

    release_assets_cache: dict[tuple[str, ...], tuple[dict, ...]] = {}
    release_paths_cache: dict[tuple[str, ...], Path] = {}
    version_cache: dict[tuple[Path, str], tuple[str, ...]] = {}
    updates: list[AvailableSourceUpdate] = []

    for app in apps:
        current_version = _configured_source_version(app)
        if not current_version or current_version == "unknown":
            if progress is not None:
                progress(f"Skipping newer-version check for {app.id}: source version is unknown")
            continue

        try:
            candidate_assets = _candidate_mpp_assets(
                app.mpp,
                workspace_root,
                github_token,
                release_assets_cache,
                release_paths_cache,
            )
            best: AvailableSourceUpdate | None = None
            for mpp_asset, patches_path in candidate_assets:
                versions_key = (patches_path, app.package_name)
                versions = version_cache.get(versions_key)
                if versions is None:
                    versions = compatible_versions(resolved_cli, patches_path, app.package_name)
                    version_cache[versions_key] = versions

                for version in versions:
                    if not is_newer_version(version, current_version):
                        continue
                    if best is None or is_newer_version(version, best.available_version):
                        best = AvailableSourceUpdate(
                            app_id=app.id,
                            app_name=app.name,
                            current_version=current_version,
                            available_version=version,
                            mpp_asset=mpp_asset,
                        )
            if best is not None:
                updates.append(best)
                if progress is not None:
                    progress(
                        f"Newer source version available for {app.name} ({app.id}): "
                        f"{current_version} -> {best.available_version} ({best.mpp_asset})"
                    )
        except (ForgeError, OSError, ValueError) as exc:
            if progress is not None:
                progress(f"Could not check newer versions for {app.id}: {exc}")

    return tuple(updates)


def _configured_source_version(app: ManagedApp) -> str:
    source = app.source_apk
    if source.version_name:
        return source.version_name.strip()
    source_name = source.asset or source.path or ""
    return source_version_name(Path(source_name))


def _candidate_mpp_assets(
    source: MppSource,
    workspace_root: Path,
    github_token: str | None,
    release_assets_cache: dict[tuple[str, ...], tuple[dict, ...]],
    release_paths_cache: dict[tuple[str, ...], Path],
) -> tuple[tuple[str, Path], ...]:
    if source.path is not None:
        path_key = ("path", source.provider, source.owner, source.repository, source.path, source.ref)
        path = release_paths_cache.get(path_key)
        if path is None:
            path = download_mpp(
                source,
                _update_workspace(workspace_root, path_key),
                github_token,
            )
            release_paths_cache[path_key] = path
        return ((Path(source.path).name, path),)

    release_key = ("release", source.provider, source.owner, source.repository, source.release)
    assets = release_assets_cache.get(release_key)
    if assets is None:
        assets = list_release_mpp_assets(source, github_token)
        release_assets_cache[release_key] = assets

    results = []
    for asset in assets:
        asset_name = asset["name"]
        path_key = (*release_key, asset_name)
        path = release_paths_cache.get(path_key)
        if path is None:
            path = download_release_mpp_asset(
                source,
                asset,
                _update_workspace(workspace_root, path_key),
                github_token,
            )
            release_paths_cache[path_key] = path
        results.append((asset_name, path))
    return tuple(results)


def _update_workspace(workspace_root: Path, key: tuple[str, ...]) -> Path:
    digest = hashlib.sha256("\0".join(key).encode("utf-8")).hexdigest()[:16]
    return workspace_root / "source-update-check" / digest
