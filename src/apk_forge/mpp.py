from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from apk_forge.errors import ForgeError
from apk_forge.models import MppSource
from apk_forge.process import run_process


_MPP_VERSION_PATTERN = re.compile(
    r"(?<![0-9A-Za-z])v?(\d+(?:\.\d+)+)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
    re.IGNORECASE,
)
_VERSION_NAME_PATTERN = re.compile(
    r"(?<![0-9A-Za-z])v?(\d+(?:\.\d+)+)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?",
    re.IGNORECASE,
)


class MppError(ForgeError):
    """Raised when an .mpp definition cannot be resolved."""


def mpp_raw_url(source: MppSource) -> str:
    if source.path is None:
        raise MppError("Raw MPP URL requires mpp.path")
    if source.provider == "codeberg":
        owner = quote(source.owner, safe="")
        repository = quote(source.repository, safe="")
        path = quote(source.path.lstrip("/"), safe="/")
        ref = quote(source.ref, safe="")
        return (
            f"https://codeberg.org/api/v1/repos/{owner}/{repository}/media/{path}"
            f"?ref={ref}"
        )
    return (
        "https://raw.githubusercontent.com/"
        f"{source.owner}/{source.repository}/{source.ref}/{source.path}"
    )


def mpp_release_url(source: MppSource) -> str:
    owner = quote(source.owner, safe="")
    repository = quote(source.repository, safe="")
    repo = f"{owner}/{repository}"
    if source.provider == "codeberg":
        api_root = f"https://codeberg.org/api/v1/repos/{repo}/releases"
        if source.release == "latest":
            return f"{api_root}/latest"
        return f"{api_root}/tags/{quote(source.release, safe='')}"
    if source.release == "latest":
        return f"https://api.github.com/repos/{repo}/releases/latest"
    encoded_release = quote(source.release, safe="")
    return f"https://api.github.com/repos/{repo}/releases/tags/{encoded_release}"


def download_mpp(source: MppSource, output_dir: Path, token: str | None = None) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    if source.path is None:
        return download_release_mpp(source, output_dir, token)

    output_path = output_dir / Path(source.path).name
    if output_path.suffix.lower() != ".mpp":
        raise MppError(f"MPP output must end with .mpp: {output_path}")

    request = Request(mpp_raw_url(source))
    if token and source.provider == "github":
        request.add_header("Authorization", f"Bearer {token}")

    try:
        with urlopen(request, timeout=60) as response:
            output_path.write_bytes(response.read())
    except HTTPError as exc:
        raise MppError(f"Failed to download MPP: HTTP {exc.code}") from exc
    except URLError as exc:
        raise MppError(f"Failed to download MPP: {exc.reason}") from exc

    return output_path


def resolve_mpp_identifier(source: MppSource, token: str | None = None) -> str:
    base = source.repository_label
    if source.path is not None:
        return f"{base}:{Path(source.path).name}@{source.ref}"
    asset = find_release_mpp_asset(source, token)
    return f"{base}:{asset['name']}@{source.release}"


def download_release_mpp(source: MppSource, output_dir: Path, token: str | None = None) -> Path:
    asset = find_release_mpp_asset(source, token)
    return download_release_mpp_asset(source, asset, output_dir, token)


def download_release_mpp_asset(
    source: MppSource,
    asset: dict,
    output_dir: Path,
    token: str | None = None,
) -> Path:
    asset_name = asset["name"]
    output_path = output_dir / asset_name
    download_url = asset["url"]
    output_dir.mkdir(parents=True, exist_ok=True)

    request = Request(
        download_url,
        headers=_mpp_download_headers(source),
    )
    if token and source.provider == "github":
        request.add_header("Authorization", f"Bearer {token}")

    try:
        with urlopen(request, timeout=120) as response:
            output_path.write_bytes(response.read())
    except HTTPError as exc:
        raise MppError(f"Failed to download MPP asset: HTTP {exc.code}") from exc
    except URLError as exc:
        raise MppError(f"Failed to download MPP asset: {exc.reason}") from exc

    return output_path


def list_release_mpp_assets(source: MppSource, token: str | None = None) -> tuple[dict, ...]:
    release = load_release(source, token)
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise MppError("Release response does not contain assets")

    download_field = "browser_download_url" if source.provider == "codeberg" else "url"
    candidates = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        download_url = asset.get(download_field)
        if (
            isinstance(name, str)
            and name.lower().endswith(".mpp")
            and isinstance(download_url, str)
        ):
            candidates.append({**asset, "url": download_url})
    if not candidates:
        raise MppError(
            f"No .mpp release asset found for {source.owner}/{source.repository}@{source.release}"
        )
    return tuple(candidates)


def find_release_mpp_asset(source: MppSource, token: str | None = None) -> dict:
    candidates = list(list_release_mpp_assets(source, token))
    if source.asset is not None:
        candidates = [asset for asset in candidates if asset["name"] == source.asset]

    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise MppError(f"No .mpp release asset found for {source.owner}/{source.repository}@{source.release}")

    versioned_candidates = [
        (version, asset)
        for asset in candidates
        if (version := _mpp_asset_version(asset["name"])) is not None
    ]
    if len(versioned_candidates) != len(candidates):
        names = ", ".join(asset["name"] for asset in candidates)
        raise MppError(
            f"Cannot determine the highest version among .mpp release assets for "
            f"{source.owner}/{source.repository}@{source.release}: {names}; "
            "set mpp.asset to choose one"
        )

    highest_version = max(version for version, _asset in versioned_candidates)
    highest_assets = [
        asset for version, asset in versioned_candidates if version == highest_version
    ]
    if len(highest_assets) == 1:
        return highest_assets[0]

    names = ", ".join(sorted(asset["name"] for asset in highest_assets))
    raise MppError(
        f"Multiple .mpp release assets share the highest version for "
        f"{source.owner}/{source.repository}@{source.release}: {names}; "
        "set mpp.asset to choose one"
    )


def _mpp_asset_version(
    name: str,
) -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]] | None:
    match = _MPP_VERSION_PATTERN.search(Path(name).stem)
    if match is None:
        return None

    numbers = [int(part) for part in match.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()

    prerelease = match.group(2)
    prerelease_key = (
        tuple(
            (0, int(part)) if part.isdigit() else (1, part.lower())
            for part in prerelease.split(".")
        )
        if prerelease
        else ()
    )
    return tuple(numbers), int(prerelease is None), prerelease_key


def is_newer_version(candidate: str, current: str) -> bool:
    candidate_version = version_key(candidate)
    current_version = version_key(current)
    return (
        candidate_version is not None
        and current_version is not None
        and candidate_version > current_version
    )


def version_key(version: str) -> tuple | None:
    match = _VERSION_NAME_PATTERN.search(version)
    if match is None:
        return None

    numbers = [int(part) for part in match.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()

    def suffix_key(value: str | None) -> tuple[tuple[int, int | str], ...]:
        if not value:
            return ()
        return tuple(
            (0, int(part)) if part.isdigit() else (1, part.lower())
            for part in value.split(".")
        )

    prerelease = match.group(2)
    build = match.group(3)
    return (
        tuple(numbers),
        int(prerelease is None),
        suffix_key(prerelease),
        suffix_key(build),
    )


def compatible_versions(
    morphe_cli_jar: Path,
    patches: Path,
    package_name: str,
) -> tuple[str, ...]:
    result = run_process(
        [
            "java",
            "-jar",
            str(morphe_cli_jar),
            "list-versions",
            "--patches",
            str(patches),
            "--filter-package-names",
            package_name,
        ]
    )
    return parse_compatible_versions(result.stdout)


def parse_compatible_versions(output: str) -> tuple[str, ...]:
    versions: list[str] = []
    in_versions = False
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "Most common compatible versions:":
            in_versions = True
            continue
        if line.startswith("INFO: Package name:"):
            in_versions = False
            continue
        if in_versions:
            version = line.split(" [versionCodes:", 1)[0].split(" (", 1)[0].strip()
            if version:
                versions.append(version)
    return tuple(versions)


def load_release(source: MppSource, token: str | None = None) -> dict:
    headers = _mpp_api_headers(source)
    request = Request(
        mpp_release_url(source),
        headers=headers,
    )
    if token and source.provider == "github":
        request.add_header("Authorization", f"Bearer {token}")

    try:
        with urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise MppError(
            f"Failed to inspect MPP release for "
            f"{source.repository_label}@{source.release}: HTTP {exc.code}"
        ) from exc
    except URLError as exc:
        raise MppError(
            f"Failed to inspect MPP release for "
            f"{source.repository_label}@{source.release}: {exc.reason}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise MppError(
            f"Failed to inspect MPP release for "
            f"{source.repository_label}@{source.release}: invalid JSON"
        ) from exc


def _mpp_api_headers(source: MppSource) -> dict[str, str]:
    headers = {"User-Agent": "APK-Forge"}
    if source.provider == "github":
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    else:
        headers["Accept"] = "application/json"
    return headers


def _mpp_download_headers(source: MppSource) -> dict[str, str]:
    headers = {"User-Agent": "APK-Forge"}
    if source.provider == "github":
        headers["Accept"] = "application/octet-stream"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    return headers
