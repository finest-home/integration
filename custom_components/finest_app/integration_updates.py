"""Download, install, and rollback Finest integration releases from dl.finest.rs."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import stats_settings as fstats
from .build_fingerprint import integration_version, manifest_version_at

_LOGGER = logging.getLogger(__name__)
DOMAIN = "finest_app"
DEFAULT_RELEASES_URL = "https://dl.finest.rs"
INTEGRATION_COMPONENT_DIR = "finest_integration"
ROLLBACK_DIR_NAME = ".finest_integration_rollback"
ROLLBACK_META_NAME = ".finest_integration_rollback.json"


def _live_manifest_version(hass) -> str:
    """Version on disk under custom_components (may differ until HA restarts)."""
    live = _installed_component_dir(hass)
    if live is None:
        return integration_version()
    return manifest_version_at(live) or integration_version()


def _custom_components_dir(hass) -> Path:
    return Path(hass.config.path("custom_components"))


def _live_dir(hass) -> Path:
    return _custom_components_dir(hass) / INTEGRATION_COMPONENT_DIR


def _installed_component_dir(hass) -> Path | None:
    live = _live_dir(hass)
    if live.is_dir():
        return live
    return None


def _rollback_dir(hass) -> Path:
    return _custom_components_dir(hass) / ROLLBACK_DIR_NAME


def _rollback_meta_path(hass) -> Path:
    return _custom_components_dir(hass) / ROLLBACK_META_NAME


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def _releases_base_url() -> str:
    """The release host is fixed.

    It used to be an optional argument on both list and download. No caller ever
    supplied one, so it did nothing except make "which host did this code come
    from" a question the call site could answer.
    """
    return DEFAULT_RELEASES_URL.strip().rstrip("/") or DEFAULT_RELEASES_URL


async def _require_stats_token(hass) -> tuple[str, dict[str, str] | None]:
    """The home token for dl.finest.rs. Needs the token only: turning stats
    reporting off must not stop updates. The
    error code keeps its old name so older apps still render it."""
    options = await fstats.get_from_global(hass)
    norm = fstats.normalize_stats_options(options)
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    if not token:
        return "", {"error": "stats_not_configured"}
    return token, None


def _installed_tree_sha256(hass) -> str:
    return str(hass.data.get(DOMAIN, {}).get("build_tree_sha256") or "").strip().lower()


def classify_installed_build(
    current_version: str,
    current_tree_sha256: str,
    releases: list,
) -> str:
    """Return ``clean``, ``modified``, ``unreleased``, or ``unknown``."""
    version = str(current_version or "").strip()
    digest = str(current_tree_sha256 or "").strip().lower()
    if not version:
        return "unknown"
    if not digest:
        return "unknown"
    match = None
    for row in releases:
        if not isinstance(row, dict):
            continue
        if str(row.get("version") or "").strip() == version:
            match = row
            break
    if match is None:
        return "unreleased"
    expected = str(match.get("tree_sha256") or "").strip().lower()
    if not expected:
        return "unknown"
    return "clean" if digest == expected else "modified"


async def async_list_releases(hass) -> dict[str, Any]:
    auth_token, err = await _require_stats_token(hass)
    if err:
        return err
    session = async_get_clientsession(hass)
    url = f"{_releases_base_url()}/api/v1/releases"
    try:
        async with session.get(
            url,
            headers=_headers(auth_token),
            timeout=60,
        ) as resp:
            body = await resp.text()
            if resp.status >= 400:
                _LOGGER.debug(
                    "Finest releases: list failed %s: %s", resp.status, body[:200]
                )
                return {
                    "error": "list_failed",
                    "message": "Could not get the list of Finest versions. Try again later.",
                }
            data = json.loads(body)
            releases = data.get("releases")
            if not isinstance(releases, list):
                return {
                    "error": "list_failed",
                    "message": "The list of Finest versions could not be read.",
                }
            current_version = await hass.async_add_executor_job(
                _live_manifest_version, hass
            )
            loaded_version = integration_version()
            current_tree_sha256 = _installed_tree_sha256(hass)
            return {
                "releases": releases,
                "current_version": current_version,
                "loaded_version": loaded_version,
                "restart_required": bool(
                    current_version
                    and loaded_version
                    and current_version != loaded_version
                ),
                "current_tree_sha256": current_tree_sha256,
                "current_build_status": classify_installed_build(
                    current_version, current_tree_sha256, releases
                ),
            }
    except Exception:
        _LOGGER.debug("Finest releases: list failed", exc_info=True)
        return {
            "error": "list_failed",
            "message": "Could not get the list of Finest versions. Check the "
            "internet connection and try again.",
        }


def _get_rollback_status_sync(hass) -> dict[str, Any]:
    rollback = _rollback_dir(hass)
    meta_path = _rollback_meta_path(hass)
    if not rollback.is_dir() or not any(rollback.iterdir()):
        return {"available": False}
    version = ""
    backed_up_at = ""
    build_status = ""
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            version = str(meta.get("version") or "").strip()
            backed_up_at = str(meta.get("backed_up_at") or "").strip()
            build_status = str(meta.get("build_status") or "").strip()
        except Exception:
            _LOGGER.debug("Finest releases: rollback metadata unreadable", exc_info=True)
    result: dict[str, Any] = {
        "available": True,
        "version": version,
        "backed_up_at": backed_up_at,
    }
    if build_status:
        result["build_status"] = build_status
    return result


async def async_get_rollback_status(hass) -> dict[str, Any]:
    return await hass.async_add_executor_job(_get_rollback_status_sync, hass)


def _write_rollback_meta(hass, version: str, build_status: str = "") -> None:
    payload: dict[str, Any] = {
        "version": version,
        "backed_up_at": datetime.now(timezone.utc).isoformat(),
    }
    status = str(build_status or "").strip()
    if status:
        payload["build_status"] = status
    _rollback_meta_path(hass).write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )


def _backup_current_for_rollback(hass, build_status: str = "") -> None:
    live = _installed_component_dir(hass)
    rollback = _rollback_dir(hass)
    meta = _rollback_meta_path(hass)
    if meta.is_file():
        meta.unlink()
    if rollback.exists():
        shutil.rmtree(rollback)
    if live is not None and live.is_dir():
        shutil.copytree(live, rollback)
        _write_rollback_meta(
            hass,
            manifest_version_at(live) or integration_version(),
            build_status=build_status,
        )


def _verify_zip_sha256(path: Path, expected: str) -> bool:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower() == str(expected or "").strip().lower()


def _extract_zip(zip_path: Path, extract_dir: Path) -> None:
    """Extract, refusing entries that would land outside ``extract_dir``.

    The archive is checksum-verified against the authenticated index by this point,
    so this is belt-and-braces; `extractall` follows absolute and `..` member names
    and there is no reason to leave that available.
    """
    root = extract_dir.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.namelist():
            target = (root / member).resolve()
            if target != root and root not in target.parents:
                raise ValueError(
                    f"The download contains an unsafe file ({member!r}) and was "
                    "not installed."
                )
        archive.extractall(root)


def _install_extracted_tree(hass, extracted_root: Path) -> None:
    source = extracted_root / INTEGRATION_COMPONENT_DIR
    if not source.is_dir():
        raise ValueError(
            "The download is incomplete and was not installed."
        )
    live = _live_dir(hass)
    if live.exists():
        shutil.rmtree(live)
    shutil.copytree(source, live)


async def async_download_release(
    hass,
    version: str,
    *,
    expected_sha256: str,
) -> dict[str, Any]:
    # Required, not optional. The checksum comes from the authenticated release
    # index; without one there is nothing to verify the download against, and a
    # release row that happens to omit `zip_sha256` should fail loudly rather than
    # quietly install unverified code.
    expected = str(expected_sha256 or "").strip().lower()
    if not expected:
        return {
            "error": "missing_checksum",
            "message": f"Finest {version} cannot be installed, because it "
            "cannot be checked for damage.",
        }
    auth_token, err = await _require_stats_token(hass)
    if err:
        return err
    session = async_get_clientsession(hass)
    url = f"{_releases_base_url()}/api/v1/releases/{version}/download"
    temp_dir = Path(
        await hass.async_add_executor_job(
            partial(tempfile.mkdtemp, prefix="finest_release_")
        )
    )
    zip_path = temp_dir / f"{version}.zip"
    try:
        async with session.get(
            url,
            headers=_headers(auth_token),
            timeout=300,
        ) as resp:
            if resp.status >= 400:
                body = await resp.text()
                _LOGGER.debug(
                    "Finest releases: download failed %s: %s", resp.status, body[:200]
                )
                return {
                    "error": "download_failed",
                    "message": f"Could not download Finest {version}. Try again later.",
                }
            # The `X-Release-Sha256` fallback is gone: it took the expected value
            # from the same response it was meant to validate.
            # Opening and writing run off the event loop: a multi-MB release
            # written inline stalls the hub for the whole download.
            handle = await hass.async_add_executor_job(zip_path.open, "wb")
            try:
                async for chunk in resp.content.iter_chunked(1024 * 1024):
                    await hass.async_add_executor_job(handle.write, chunk)
            finally:
                await hass.async_add_executor_job(handle.close)
        # Hashing and extracting a multi-MB release stalls the hub for as long as
        # they take, so both run off the event loop.
        if not await hass.async_add_executor_job(_verify_zip_sha256, zip_path, expected):
            return {
                "error": "checksum_mismatch",
                "message": "The download was damaged and was not installed. Try again.",
            }
        extract_dir = temp_dir / "extract"
        await hass.async_add_executor_job(
            partial(extract_dir.mkdir, parents=True, exist_ok=True)
        )
        await hass.async_add_executor_job(_extract_zip, zip_path, extract_dir)
        return {"ok": True, "extract_dir": str(extract_dir), "zip_path": str(zip_path)}
    except Exception:
        _LOGGER.debug("Finest releases: download failed", exc_info=True)
        return {
            "error": "download_failed",
            "message": f"Could not download Finest {version}. Check the internet "
            "connection and try again.",
        }
    finally:
        await hass.async_add_executor_job(
            partial(zip_path.unlink, missing_ok=True)
        )


async def async_install_release(hass, version: str) -> dict[str, Any]:
    listed = await async_list_releases(hass)
    if listed.get("error"):
        return listed
    releases = listed.get("releases") or []
    row = next(
        (item for item in releases if str(item.get("version") or "") == version),
        None,
    )
    if not row:
        return {"error": "release_not_found", "message": f"Finest {version} was not found."}
    rollback_before = await async_get_rollback_status(hass)
    previous_version = await hass.async_add_executor_job(_live_manifest_version, hass)
    previous_build_status = str(listed.get("current_build_status") or "").strip()
    downloaded = await async_download_release(
        hass,
        version,
        expected_sha256=str(row.get("zip_sha256") or ""),
    )
    if downloaded.get("error"):
        return downloaded
    extract_dir = Path(str(downloaded.get("extract_dir") or ""))
    try:

        def _install() -> None:
            _backup_current_for_rollback(hass, build_status=previous_build_status)
            _install_extracted_tree(hass, extract_dir)

        await hass.async_add_executor_job(_install)
    finally:
        await hass.async_add_executor_job(
            partial(shutil.rmtree, extract_dir.parent, ignore_errors=True)
        )
    rollback_after = await async_get_rollback_status(hass)
    return {
        "installed_version": version,
        "rollback_version": rollback_after.get("version") or previous_version,
        "rollback_replaced": bool(rollback_before.get("available")),
        "restart_required": True,
    }


async def async_restore_rollback(hass) -> dict[str, Any]:
    status = await async_get_rollback_status(hass)
    if not status.get("available"):
        return {"error": "rollback_unavailable", "message": "There is no earlier version to go back to."}

    restored_version = str(status.get("version") or "").strip()

    def _restore() -> None:
        live = _live_dir(hass)
        rollback = _rollback_dir(hass)
        if live.exists():
            shutil.rmtree(live)
        shutil.copytree(rollback, live)

    await hass.async_add_executor_job(_restore)
    return {
        "restored_version": restored_version,
        "restart_required": True,
    }
