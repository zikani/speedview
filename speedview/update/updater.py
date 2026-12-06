import base64
import fnmatch
import hashlib
import json
import logging
import os
import platform
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import webbrowser
import zipfile

import requests
from packaging import version

from ..config.config import (
    APP_VERSION,
    DEFAULT_RELEASES_API_URL,
    DEFAULT_RELEASES_PAGE_URL,
    DEFAULT_UPDATE_URL,
    MAX_UPDATE_COMPRESSION_RATIO,
    MAX_UPDATE_DOWNLOAD_BYTES,
    MAX_UPDATE_ENTRY_BYTES,
    MAX_UPDATE_UNCOMPRESSED_BYTES,
    MAX_UPDATE_ZIP_ENTRIES,
    RELEASE_HISTORY,
    RELEASE_SIGNING_PUBLIC_KEY_PEM,
    RELEASES_CACHE_FILE,
    TRUSTED_UPDATE_HOSTS,
    UPDATE_CHECK_INTERVAL_SECONDS,
    UPDATE_DIAGNOSTIC_LOG,
)


logger = logging.getLogger(__name__)

ALLOWED_DOWNLOAD_EXTENSIONS = (".zip", ".tar.gz", ".exe", ".dmg", ".appimage", ".deb")
ALLOWED_AUX_EXTENSIONS = (".sha256", ".sig")
_SAFE_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_SAFE_TAG_RE = re.compile(r"^v?\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9._-]+)?$")
_SHA256_LINE_RE = re.compile(r"^([A-Fa-f0-9]{64})\s+\*?([^\r\n]+)$")
_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_SIGNATURE_BYTES = 4096


class UpdateError(Exception):
    """Base typed exception for SpeedView updater failures."""


class UpdateSecurityError(UpdateError):
    """Security policy violation detected during update handling."""


class UntrustedOriginError(UpdateSecurityError):
    """Raised when an update URL or redirect points outside trusted HTTPS origins."""


class UnsafeAssetPathError(UpdateSecurityError):
    """Raised when an asset filename or path attempts directory traversal or uses disallowed characters."""


class SignatureVerificationError(UpdateSecurityError):
    """Raised when release manifest signature is missing, unconfigured, or invalid."""


class ChecksumMismatchError(UpdateSecurityError):
    """Raised when downloaded archive digest does not match the signed manifest."""


class DownloadSizeExceededError(UpdateError):
    """Raised when remote asset exceeds maximum permitted download size."""


class ArchiveQuotaError(UpdateError):
    """Raised when archive exceeds entry count, size, or compression ratio limits."""


class ArchiveFormatError(UpdateError):
    """Raised when archive is corrupted, encrypted, contains symlinks, or unsupported entries."""


class ReleaseValidationError(UpdateError):
    """Raised when remote release JSON payload fails schema validation."""


class UpdateInstallError(UpdateError):
    """Raised when staged payload validation or transactional replacement fails."""


def _safe_parse_version(ver_str):
    cleaned = str(ver_str or "").lstrip("v").strip()
    if not cleaned:
        return version.Version("0.0.0")
    try:
        return version.parse(cleaned)
    except Exception:
        return version.Version("0.0.0")


def validate_update_url(
    url,
    trusted_hosts=None,
    allow_insecure_http=False,
):
    """Validate that url uses HTTPS (or HTTP only when explicitly enabled for tests) and a trusted hostname."""
    if not isinstance(url, str) or not url.strip():
        raise UntrustedOriginError("Update URL must be a non-empty string.")
    if any(ord(ch) < 32 or ch in ("\r", "\n", "\x00") for ch in url):
        raise UntrustedOriginError("Update URL contains invalid control characters.")

    parsed = urllib.parse.urlparse(url.strip())
    allowed_schemes = ("https", "http") if allow_insecure_http else ("https",)
    if parsed.scheme.lower() not in allowed_schemes:
        raise UntrustedOriginError(f"Disallowed URL scheme '{parsed.scheme}'; HTTPS is required.")
    if parsed.username or parsed.password:
        raise UntrustedOriginError("Credentials embedded in update URL are not allowed.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise UntrustedOriginError("Update URL has no hostname.")

    allowed = tuple(h.lower() for h in (trusted_hosts if trusted_hosts is not None else TRUSTED_UPDATE_HOSTS))
    if not allowed or host not in allowed:
        raise UntrustedOriginError(f"Untrusted update host: '{host}'.")
    return url.strip()


def _validate_asset_filename(name, allow_aux=False):
    """Strictly validate a remote release asset name so it cannot traverse or inject path components."""
    if not isinstance(name, str) or not name or name != name.strip():
        raise UnsafeAssetPathError("Asset filename must be a non-empty trimmed string.")
    if "\x00" in name or "/" in name or "\\" in name or ":" in name:
        raise UnsafeAssetPathError(f"Asset filename contains forbidden path separators or drive prefix: {name!r}")
    if name in (".", "..") or ".." in name:
        raise UnsafeAssetPathError(f"Asset filename contains forbidden relative segments: {name!r}")
    if os.path.basename(name) != name or not _SAFE_ASSET_NAME_RE.match(name):
        raise UnsafeAssetPathError(f"Asset filename contains unsafe characters: {name!r}")

    low = name.lower()
    valid_exts = ALLOWED_DOWNLOAD_EXTENSIONS + (ALLOWED_AUX_EXTENSIONS if allow_aux else ())
    if not any(low.endswith(ext) for ext in valid_exts):
        raise UnsafeAssetPathError(f"Disallowed asset extension for {name!r}")
    return name


def _extract_archive_extension(filename):
    low = filename.lower()
    for ext in (".tar.gz",) + ALLOWED_DOWNLOAD_EXTENSIONS:
        if low.endswith(ext):
            return ext
    raise UnsafeAssetPathError(f"Unsupported archive extension: {filename!r}")


def _verify_ed25519_signature(public_key_pem, message_bytes, signature_bytes):
    """Verify an Ed25519 signature over message_bytes using cryptography."""
    if not public_key_pem or not isinstance(public_key_pem, str) or not public_key_pem.strip():
        raise SignatureVerificationError("Release signing public key is not configured.")
    if not signature_bytes:
        raise SignatureVerificationError("Empty signature payload.")

    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError as exc:
        raise SignatureVerificationError(f"cryptography package unavailable for signature verification: {exc}")

    try:
        key = load_pem_public_key(public_key_pem.encode("utf-8"))
        if not isinstance(key, Ed25519PublicKey):
            raise SignatureVerificationError("Configured public key is not an Ed25519 key.")
    except SignatureVerificationError:
        raise
    except Exception as exc:
        raise SignatureVerificationError(f"Invalid public key PEM: {exc}")

    sig_raw = signature_bytes
    if len(sig_raw) != 64:
        # Also support ASCII/base64 encoded signature files
        try:
            decoded = base64.b64decode(signature_bytes.strip(), validate=True)
            if len(decoded) == 64:
                sig_raw = decoded
        except Exception:
            pass

    if len(sig_raw) != 64:
        raise SignatureVerificationError(f"Invalid Ed25519 signature length: {len(sig_raw)} bytes.")

    try:
        key.verify(sig_raw, message_bytes)
    except InvalidSignature:
        raise SignatureVerificationError("Release manifest Ed25519 signature verification failed.")


def parse_sha256_manifest(manifest_bytes):
    """Parse standard sha256sum manifest bytes into {filename: lowercase_hex_digest}."""
    try:
        text = manifest_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SignatureVerificationError(f"Checksum manifest is not valid UTF-8: {exc}")

    mapping = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            raise SignatureVerificationError(f"Malformed checksum manifest line: {line!r}")
        digest, fname = match.group(1).lower(), os.path.basename(match.group(2).strip())
        if not fname:
            raise SignatureVerificationError("Checksum manifest entry missing filename.")
        mapping[fname] = digest
    if not mapping:
        raise SignatureVerificationError("Checksum manifest contained no entries.")
    return mapping


class UpdateChecker:
    """
    Cross-platform GitHub Release auto-updater (Windows, macOS, Linux).

    Enforces a 3-day check cooldown via settings.last_update_check, restricts URLs
    and HTTP redirects to trusted HTTPS origins, verifies signed SHA-256 manifests
    before extraction, bounds download & ZIP decompression quotas, and executes
    transactional update replacement with backup/rollback.
    """

    def __init__(
        self,
        settings=None,
        check_interval=UPDATE_CHECK_INTERVAL_SECONDS,
        releases_cache_file=None,
        trusted_hosts=None,
        trusted_public_key_pem=None,
        require_signature=True,
        allow_insecure_http=False,
        max_download_bytes=MAX_UPDATE_DOWNLOAD_BYTES,
        max_zip_entries=MAX_UPDATE_ZIP_ENTRIES,
        max_entry_bytes=MAX_UPDATE_ENTRY_BYTES,
        max_uncompressed_bytes=MAX_UPDATE_UNCOMPRESSED_BYTES,
        max_compression_ratio=MAX_UPDATE_COMPRESSION_RATIO,
    ):
        self.settings = settings
        self.check_interval = int(check_interval)
        self.current_version = APP_VERSION
        self.trusted_hosts = tuple(trusted_hosts) if trusted_hosts is not None else TRUSTED_UPDATE_HOSTS
        self.trusted_public_key_pem = (
            RELEASE_SIGNING_PUBLIC_KEY_PEM if trusted_public_key_pem is None else trusted_public_key_pem
        )
        self.require_signature = bool(require_signature)
        self.allow_insecure_http = bool(allow_insecure_http)

        self.max_download_bytes = int(max_download_bytes)
        self.max_zip_entries = int(max_zip_entries)
        self.max_entry_bytes = int(max_entry_bytes)
        self.max_uncompressed_bytes = int(max_uncompressed_bytes)
        self.max_compression_ratio = int(max_compression_ratio)

        raw_url = getattr(settings, "update_url", None) if settings else None
        candidate_url = raw_url or DEFAULT_UPDATE_URL
        try:
            self.github_api_url = validate_update_url(
                candidate_url,
                trusted_hosts=self.trusted_hosts,
                allow_insecure_http=self.allow_insecure_http,
            )
        except UntrustedOriginError:
            logger.warning("Configured update_url %r rejected by origin policy; falling back to default.", candidate_url)
            self.github_api_url = DEFAULT_UPDATE_URL

        self.releases_api_url = self._derive_releases_api_url(self.github_api_url)
        self.releases_cache_file = releases_cache_file or RELEASES_CACHE_FILE

        self.update_available = False
        self.latest_version = None
        self.release_notes = None
        self.download_url = None
        self.asset_name = None
        self.manifest_url = None
        self.signature_url = None
        self.release_page_url = DEFAULT_RELEASES_PAGE_URL
        self.source_zip_url = None
        self.all_releases = []
        self.staged_dir = None
        self.extracted_dir = None
        self.last_helper_script = None
        self.last_helper_process = None
        self.last_error = None

    @staticmethod
    def _derive_releases_api_url(api_url):
        url = (api_url or DEFAULT_UPDATE_URL).rstrip("/")
        if url.endswith("/releases/latest"):
            return url[:-len("/latest")]
        if url.endswith("/releases"):
            return url
        if url == DEFAULT_UPDATE_URL.rstrip("/"):
            return DEFAULT_RELEASES_API_URL
        return None

    def _validate_url(self, url):
        return validate_update_url(
            url,
            trusted_hosts=self.trusted_hosts,
            allow_insecure_http=self.allow_insecure_http,
        )

    def _safe_get(self, url, stream=False, timeout=10, headers=None, max_redirects=5):
        """Perform HTTP GET with explicit per-hop redirect validation against trusted hosts."""
        current_url = self._validate_url(url)
        visited = set()
        for _ in range(max_redirects + 1):
            if current_url in visited:
                raise UpdateSecurityError("Redirect loop detected while fetching update.")
            visited.add(current_url)
            resp = requests.get(
                current_url,
                stream=stream,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                resp.close()
                if not location:
                    raise UntrustedOriginError("Redirect response missing Location header.")
                next_url = urllib.parse.urljoin(current_url, location)
                current_url = self._validate_url(next_url)
                continue

            if getattr(resp, "url", None):
                self._validate_url(resp.url)
            return resp
        raise UntrustedOriginError(f"Exceeded maximum redirect limit ({max_redirects}).")

    def should_check_for_updates(self, force=False):
        """Return True when forced or when >= 3 days elapsed since last check."""
        if force:
            return True
        if self.settings is None:
            return True
        last_check = float(getattr(self.settings, "last_update_check", 0.0) or 0.0)
        if last_check <= 0:
            return True
        return (time.time() - last_check) >= self.check_interval

    def _record_check_timestamp(self):
        """Persist the latest GitHub API check timestamp cleanly."""
        if self.settings is None:
            return
        try:
            self.settings.last_update_check = time.time()
            if hasattr(self.settings, "save"):
                self.settings.save()
        except Exception as e:
            logger.warning("Could not persist last_update_check timestamp: %s", e)

    def _load_cached_releases(self):
        """Load previously fetched GitHub releases from disk cache."""
        if not self.releases_cache_file or not os.path.isfile(self.releases_cache_file):
            return []
        try:
            with open(self.releases_cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict) and item.get("version")]
        except Exception:
            pass
        return []

    def _save_cached_releases(self, releases):
        """Persist normalized GitHub release records atomically for offline changelog viewing."""
        if not self.releases_cache_file:
            return
        try:
            cache_dir = os.path.dirname(self.releases_cache_file)
            if cache_dir:
                os.makedirs(cache_dir, exist_ok=True)
            fd, tmp_file = tempfile.mkstemp(dir=cache_dir or None, prefix=".releases_cache_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(releases, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_file, self.releases_cache_file)
        except Exception as e:
            logger.warning("Could not save releases cache: %s", e)

    @staticmethod
    def _normalize_github_release(item):
        if not isinstance(item, dict):
            return None
        tag = str(item.get("tag_name") or item.get("version") or "").lstrip("v").strip()
        if not tag:
            return None
        published_at = str(item.get("published_at") or item.get("date") or "")
        date_str = published_at[:10] if len(published_at) >= 10 else published_at
        return {
            "version": tag,
            "date": date_str,
            "title": str(item.get("name") or "").strip(),
            "body": str(item.get("body") or "").strip(),
            "html_url": item.get("html_url") or DEFAULT_RELEASES_PAGE_URL,
            "zipball_url": item.get("zipball_url"),
            "assets": item.get("assets") or [],
            "features": list(item.get("features") or []),
            "changes": list(item.get("changes") or []),
        }

    def _validate_release_payload(self, data):
        """Validate remote GitHub release JSON shape, version tag, and asset metadata."""
        if not isinstance(data, dict):
            raise ReleaseValidationError("Release metadata must be a JSON object.")
        tag = data.get("tag_name")
        if not isinstance(tag, str) or not _SAFE_TAG_RE.match(tag.strip()):
            raise ReleaseValidationError(f"Invalid release tag_name: {tag!r}")

        html_url = data.get("html_url")
        if html_url is not None:
            if not isinstance(html_url, str):
                raise ReleaseValidationError("Invalid html_url type in release metadata.")
            self._validate_url(html_url)

        zipball_url = data.get("zipball_url")
        if zipball_url is not None:
            if not isinstance(zipball_url, str):
                raise ReleaseValidationError("Invalid zipball_url type in release metadata.")
            self._validate_url(zipball_url)

        assets = data.get("assets", [])
        if assets is not None:
            if not isinstance(assets, list):
                raise ReleaseValidationError("Release assets field must be a list.")
            for asset in assets:
                if not isinstance(asset, dict):
                    raise ReleaseValidationError("Each release asset entry must be an object.")
                name = asset.get("name")
                dl_url = asset.get("browser_download_url")
                _validate_asset_filename(name, allow_aux=True)
                if not isinstance(dl_url, str) or not dl_url:
                    raise ReleaseValidationError(f"Asset {name!r} missing browser_download_url.")
                self._validate_url(dl_url)
        return data

    def _merge_releases(self, remote_releases=None, include_builtin=True):
        """Merge remote/cached releases with built-in RELEASE_HISTORY newest-first without losing detail."""
        merged = {}

        if include_builtin:
            for entry in RELEASE_HISTORY:
                ver = str(entry.get("version", "")).lstrip("v").strip()
                if not ver:
                    continue
                merged[ver] = {
                    "version": ver,
                    "date": entry.get("date", ""),
                    "title": entry.get("title", ""),
                    "features": list(entry.get("features") or []),
                    "changes": list(entry.get("changes") or []),
                    "body": "",
                    "html_url": DEFAULT_RELEASES_PAGE_URL,
                }

        for source_list in (self._load_cached_releases(), remote_releases or []):
            for raw in source_list:
                norm = self._normalize_github_release(raw)
                if not norm:
                    continue
                ver = norm["version"]
                existing = merged.get(ver)
                if existing:
                    if norm.get("date") and not existing.get("date"):
                        existing["date"] = norm["date"]
                    if norm.get("title"):
                        existing["title"] = norm["title"]
                    if norm.get("body"):
                        existing["body"] = norm["body"]
                    if norm.get("features"):
                        existing["features"] = norm["features"]
                    if norm.get("changes"):
                        existing["changes"] = norm["changes"]
                    if norm.get("html_url"):
                        existing["html_url"] = norm["html_url"]
                else:
                    merged[ver] = norm

        return sorted(
            merged.values(),
            key=lambda item: _safe_parse_version(item.get("version")),
            reverse=True,
        )

    @staticmethod
    def format_release_entry_markdown(entry):
        """Format one release record (features + changelog / release notes) as clean Markdown."""
        ver = str(entry.get("version", "")).lstrip("v").strip()
        title = str(entry.get("title") or "").strip()
        date_str = str(entry.get("date") or "").strip()
        heading = f"## v{ver}"
        if title and title.lower() not in (f"v{ver}".lower(), ver.lower()):
            heading += f" — {title}"
        if date_str:
            heading += f" ({date_str})"

        lines = [heading]
        features = entry.get("features") or []
        changes = entry.get("changes") or []
        body = (entry.get("body") or "").strip()

        if features:
            lines.append("### Features")
            lines.extend(f"- {feat}" for feat in features)

        if changes:
            lines.append("### Changelog")
            lines.extend(f"- {chg}" for chg in changes)
        elif body:
            lines.append(body)
        elif not features:
            lines.append("- Maintenance and stability improvements")

        return "\n".join(lines)

    def get_all_changelogs_markdown(self, since_version=None, include_builtin=True, releases=None):
        """Return combined Markdown of all released versions' features and changelogs."""
        records = self._merge_releases(releases, include_builtin=include_builtin)
        if since_version:
            base_ver = _safe_parse_version(since_version)
            records = [r for r in records if _safe_parse_version(r.get("version")) > base_ver]
        if not records:
            return "No release changelog entries available."
        return "\n\n".join(self.format_release_entry_markdown(r) for r in records)

    def fetch_all_releases(self, force=False):
        """Fetch all GitHub releases (or cached/fallback single release) and cache them."""
        cached = self._load_cached_releases()
        if not self.should_check_for_updates(force=force) and cached:
            self.all_releases = self._merge_releases(cached, include_builtin=True)
            return self.all_releases

        headers = {
            "User-Agent": f"SpeedView/{self.current_version}",
            "Accept": "application/vnd.github+json",
        }
        fetched_raw = []
        endpoints = []
        if self.releases_api_url:
            sep = "&" if "?" in self.releases_api_url else "?"
            endpoints.append(f"{self.releases_api_url}{sep}per_page=30")
        if self.github_api_url and self.github_api_url not in endpoints:
            endpoints.append(self.github_api_url)

        for url in endpoints:
            try:
                with self._safe_get(url, headers=headers, timeout=10) as resp:
                    if resp.status_code == 404:
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                if isinstance(payload, list):
                    fetched_raw = [r for r in payload if isinstance(r, dict) and not r.get("draft")]
                    break
                if isinstance(payload, dict) and payload.get("tag_name"):
                    fetched_raw = [payload]
                    break
            except Exception as e:
                logger.warning("Release history fetch failed for %s: %s", url, e)

        if fetched_raw:
            normalized = []
            for item in fetched_raw:
                norm = self._normalize_github_release(item)
                if norm:
                    normalized.append(norm)
            if normalized:
                self._save_cached_releases(normalized)
                self.all_releases = self._merge_releases(normalized, include_builtin=True)
                return self.all_releases

        self.all_releases = self._merge_releases(cached, include_builtin=True)
        return self.all_releases

    def _select_asset_for_platform(self, assets, system_name=None):
        """Pick best release asset (preferring OS-matching .zip archive) from validated GitHub assets list."""
        system = (system_name or platform.system()).lower()
        normalized = []
        for asset in assets or []:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name", "")
            url = asset.get("browser_download_url")
            if not url or not isinstance(name, str):
                continue
            try:
                _validate_asset_filename(name, allow_aux=True)
                self._validate_url(url)
            except UpdateSecurityError:
                continue
            low = name.lower()
            if low.endswith((".sha256", ".sig")):
                continue
            normalized.append((low, name, url))

        if not normalized:
            return None, None

        if system == "windows":
            priorities = [
                lambda n: n.endswith(".zip") and ("win" in n or "windows" in n),
                lambda n: n.endswith(".zip") and not any(k in n for k in ("linux", "mac", "darwin", "osx")),
                lambda n: n.endswith(".exe"),
            ]
        elif system == "darwin":
            priorities = [
                lambda n: n.endswith(".zip") and any(k in n for k in ("mac", "darwin", "osx")),
                lambda n: n.endswith((".tar.gz", ".dmg")) and any(k in n for k in ("mac", "darwin", "osx")),
                lambda n: n.endswith(".zip") and not any(k in n for k in ("win", "linux")),
            ]
        else:
            priorities = [
                lambda n: n.endswith(".zip") and "linux" in n,
                lambda n: n.endswith((".tar.gz", ".appimage", ".deb")) and "linux" in n,
                lambda n: n.endswith(".zip") and not any(k in n for k in ("win", "mac", "darwin", "osx")),
                lambda n: "linux" in n,
            ]

        for pred in priorities:
            for low_name, orig_name, url in normalized:
                if pred(low_name):
                    return url, orig_name
        return None, None

    def _select_verification_assets(self, assets, selected_asset_name=None, system_name=None):
        """Find matching signed SHA-256 manifest and signature asset URLs."""
        by_name = {}
        for asset in assets or []:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name")
            url = asset.get("browser_download_url")
            if isinstance(name, str) and isinstance(url, str):
                try:
                    _validate_asset_filename(name, allow_aux=True)
                    self._validate_url(url)
                    by_name[name] = url
                except UpdateSecurityError:
                    continue

        candidate_manifests = []
        if "SpeedView-checksums.sha256" in by_name:
            candidate_manifests.append("SpeedView-checksums.sha256")
        if selected_asset_name:
            for mname in (f"{selected_asset_name}.sha256",):
                if mname in by_name and mname not in candidate_manifests:
                    candidate_manifests.append(mname)
        system = (system_name or platform.system()).lower()
        plat_token = "windows" if system == "windows" else ("macos" if system == "darwin" else "linux")
        for name in sorted(by_name):
            if name.endswith(".sha256") and plat_token in name.lower() and name not in candidate_manifests:
                candidate_manifests.append(name)
        for name in sorted(by_name):
            if name.endswith(".sha256") and name not in candidate_manifests:
                candidate_manifests.append(name)

        for manifest_name in candidate_manifests:
            sig_name = f"{manifest_name}.sig"
            if sig_name in by_name:
                return by_name[manifest_name], by_name[sig_name]
        # Return unsigned manifest if present without sig so verification explicitly fails closed
        if candidate_manifests:
            return by_name[candidate_manifests[0]], None
        return None, None

    def check_for_updates(self, force=False):
        """Query GitHub Releases API (at most once every 3 days unless forced)."""
        if not self.should_check_for_updates(force=force):
            return False

        self.update_available = False
        self.download_url = None
        self.asset_name = None
        self.manifest_url = None
        self.signature_url = None
        self.last_error = None

        headers = {
            "User-Agent": f"SpeedView/{self.current_version}",
            "Accept": "application/vnd.github+json",
        }

        try:
            with self._safe_get(self.github_api_url, headers=headers, timeout=10) as response:
                self._record_check_timestamp()
                try:
                    response.raise_for_status()
                except requests.exceptions.HTTPError as http_err:
                    logger.warning("Update check HTTP error: %s", http_err)
                    self.last_error = str(http_err)
                    self.all_releases = self._merge_releases(include_builtin=True)
                    if not self.release_notes:
                        self.release_notes = self.get_all_changelogs_markdown(include_builtin=True)
                    return False

                raw_json = response.json()

            raw_list = []
            latest_data = None

            if isinstance(raw_json, list):
                raw_list = [r for r in raw_json if isinstance(r, dict) and not r.get("draft")]
                if raw_list:
                    raw_list.sort(key=lambda r: _safe_parse_version(r.get("tag_name")), reverse=True)
                    latest_data = raw_list[0]
            elif isinstance(raw_json, dict):
                latest_data = raw_json
                raw_list = [raw_json]
                if self.releases_api_url and self.releases_api_url != self.github_api_url.rstrip("/"):
                    try:
                        sep = "&" if "?" in self.releases_api_url else "?"
                        with self._safe_get(
                            f"{self.releases_api_url}{sep}per_page=30",
                            headers=headers,
                            timeout=8,
                        ) as hist_resp:
                            if hist_resp.ok:
                                hist_json = hist_resp.json()
                                if isinstance(hist_json, list):
                                    hist_items = [r for r in hist_json if isinstance(r, dict) and not r.get("draft")]
                                    if hist_items:
                                        raw_list = hist_items
                    except Exception:
                        pass
            else:
                raise ReleaseValidationError("Unexpected response JSON type from release API.")

            if not latest_data:
                self.all_releases = self._merge_releases(include_builtin=True)
                self.release_notes = self.get_all_changelogs_markdown(include_builtin=True)
                return False

            self._validate_release_payload(latest_data)

            normalized_remote = [
                n for n in (self._normalize_github_release(item) for item in raw_list) if n is not None
            ]
            if normalized_remote:
                self._save_cached_releases(normalized_remote)

            self.all_releases = self._merge_releases(normalized_remote, include_builtin=True)
            self.latest_version = str(latest_data.get("tag_name", "")).lstrip("v").strip()
            self.release_page_url = latest_data.get("html_url") or DEFAULT_RELEASES_PAGE_URL
            self.source_zip_url = latest_data.get("zipball_url")

            if self.latest_version and _safe_parse_version(self.latest_version) > _safe_parse_version(self.current_version):
                newer_notes = self.get_all_changelogs_markdown(
                    since_version=self.current_version,
                    include_builtin=False,
                    releases=normalized_remote,
                )
                if newer_notes and "No release changelog" not in newer_notes:
                    self.release_notes = newer_notes
                else:
                    self.release_notes = latest_data.get("body") or "No release notes available"

                assets = latest_data.get("assets", []) or []
                asset_url, asset_name = self._select_asset_for_platform(assets)
                if asset_url and asset_name:
                    self.download_url = asset_url
                    self.asset_name = asset_name
                    self.manifest_url, self.signature_url = self._select_verification_assets(
                        assets, selected_asset_name=asset_name
                    )
                elif not getattr(sys, "frozen", False) and self.source_zip_url:
                    self.download_url = self.source_zip_url
                    self.asset_name = f"SpeedView-{self.latest_version}-source.zip"
                    self.manifest_url, self.signature_url = self._select_verification_assets(
                        assets, selected_asset_name=self.asset_name
                    )
                else:
                    self.download_url = self.release_page_url
                    self.asset_name = None

                self.update_available = True
            else:
                self.release_notes = self.get_all_changelogs_markdown(
                    include_builtin=True,
                    releases=normalized_remote,
                )
            return self.update_available
        except Exception as e:
            logger.warning("Update check failed: %s", e)
            self.last_error = str(e)
            self.all_releases = self._merge_releases(include_builtin=True)
            if not self.release_notes:
                self.release_notes = self.get_all_changelogs_markdown(include_builtin=True)
            return False

    def open_release_page(self):
        """Open the validated GitHub release page in the system web browser."""
        target = self.release_page_url or DEFAULT_RELEASES_PAGE_URL
        try:
            validated = validate_update_url(target, trusted_hosts=self.trusted_hosts, allow_insecure_http=False)
            return webbrowser.open(validated)
        except UntrustedOriginError:
            return webbrowser.open(DEFAULT_RELEASES_PAGE_URL)

    def _download_small_trusted_bytes(self, url, max_bytes, label):
        headers = {"User-Agent": f"SpeedView/{self.current_version}"}
        with self._safe_get(url, stream=True, timeout=15, headers=headers) as resp:
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    raise DownloadSizeExceededError(f"{label} exceeded maximum allowed size ({max_bytes} bytes).")
                buf.extend(chunk)
            return bytes(buf)

    def _verify_downloaded_artifact(self, dest_path, asset_sha256, expected_asset_name):
        """Verify downloaded artifact against a signed Ed25519 SHA-256 manifest."""
        if not self.require_signature:
            return
        if not self.manifest_url or not self.signature_url:
            raise SignatureVerificationError(
                "Release does not provide a signed checksum manifest (.sha256 + .sha256.sig)."
            )

        manifest_bytes = self._download_small_trusted_bytes(
            self.manifest_url, _MAX_MANIFEST_BYTES, "Checksum manifest"
        )
        sig_bytes = self._download_small_trusted_bytes(
            self.signature_url, _MAX_SIGNATURE_BYTES, "Signature file"
        )
        _verify_ed25519_signature(self.trusted_public_key_pem, manifest_bytes, sig_bytes)

        manifest_hashes = parse_sha256_manifest(manifest_bytes)
        expected_hash = manifest_hashes.get(expected_asset_name)
        if not expected_hash:
            raise ChecksumMismatchError(
                f"Signed manifest does not contain an entry for asset '{expected_asset_name}'."
            )
        if asset_sha256.lower() != expected_hash.lower():
            raise ChecksumMismatchError(
                f"SHA-256 verification failed for '{expected_asset_name}': expected {expected_hash}, got {asset_sha256}."
            )

    @staticmethod
    def _safe_extract_zip(
        zip_path,
        extract_dir,
        max_entries=MAX_UPDATE_ZIP_ENTRIES,
        max_entry_bytes=MAX_UPDATE_ENTRY_BYTES,
        max_uncompressed_bytes=MAX_UPDATE_UNCOMPRESSED_BYTES,
        max_compression_ratio=MAX_UPDATE_COMPRESSION_RATIO,
    ):
        """Extract .zip safely enforcing traversal guards, entry/byte quotas, symlink checks, and ratio caps."""
        if not os.path.isfile(zip_path):
            raise ArchiveFormatError(f"Archive file does not exist: {zip_path}")

        os.makedirs(extract_dir, exist_ok=True)
        real_root = os.path.realpath(extract_dir)
        seen_paths = set()
        total_uncompressed = 0

        try:
            zf_ctx = zipfile.ZipFile(zip_path, "r")
        except zipfile.BadZipFile as exc:
            raise ArchiveFormatError(f"Invalid or corrupted ZIP archive: {exc}") from exc

        with zf_ctx as zf:
            infos = zf.infolist()
            if len(infos) > int(max_entries):
                raise ArchiveQuotaError(f"Archive entry count ({len(infos)}) exceeds quota ({max_entries}).")

            for member in infos:
                raw_name = member.filename
                if not raw_name or "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/"):
                    raise UnsafeAssetPathError(f"Unsafe zip entry path: {raw_name!r}")
                if ":" in raw_name.split("/", 1)[0]:
                    raise UnsafeAssetPathError(f"Unsafe drive prefix in zip entry path: {raw_name!r}")

                if member.flag_bits & 0x1:
                    raise ArchiveFormatError(f"Encrypted ZIP entries are not supported: {raw_name!r}")

                unix_mode = (member.external_attr >> 16) & 0o170000
                if unix_mode and any(
                    check(unix_mode)
                    for check in (stat.S_ISLNK, stat.S_ISFIFO, stat.S_ISSOCK, stat.S_ISCHR, stat.S_ISBLK)
                ):
                    raise ArchiveFormatError(f"Unsupported special file/symlink in ZIP archive: {raw_name!r}")

                trimmed = raw_name.rstrip("/")
                parts = [p for p in trimmed.split("/") if p]
                if any(part in (".", "..") for part in parts):
                    raise UnsafeAssetPathError(f"Traversal segment in zip entry path: {raw_name!r}")

                norm_rel = posixpath.normpath(trimmed)
                if not member.is_dir():
                    if not parts or norm_rel in (".", "..") or norm_rel.startswith("../"):
                        raise UnsafeAssetPathError(f"Invalid zip file path: {raw_name!r}")
                    if norm_rel in seen_paths:
                        raise ArchiveFormatError(f"Duplicate archive entry: {raw_name!r}")
                    seen_paths.add(norm_rel)

                dest = os.path.realpath(os.path.join(real_root, *parts)) if parts else real_root
                if not (dest == real_root or dest.startswith(real_root + os.sep)):
                    raise UnsafeAssetPathError(f"Zip entry escapes extraction root: {raw_name!r}")

                if member.is_dir():
                    os.makedirs(dest, exist_ok=True)
                    continue

                if member.file_size < 0 or member.file_size > int(max_entry_bytes):
                    raise ArchiveQuotaError(
                        f"Zip entry {raw_name!r} declared size ({member.file_size}) exceeds limit ({max_entry_bytes})."
                    )
                if member.file_size > 10240:
                    ratio = member.file_size / max(1, member.compress_size)
                    if ratio > int(max_compression_ratio):
                        raise ArchiveQuotaError(
                            f"Zip entry {raw_name!r} compression ratio ({ratio:.1f}:1) exceeds limit ({max_compression_ratio}:1)."
                        )

                os.makedirs(os.path.dirname(dest), exist_ok=True)
                actual_entry_bytes = 0
                with zf.open(member, "r") as src, open(dest, "wb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        actual_entry_bytes += len(chunk)
                        total_uncompressed += len(chunk)
                        if actual_entry_bytes > int(max_entry_bytes):
                            raise ArchiveQuotaError(
                                f"Zip entry {raw_name!r} actual size exceeds limit ({max_entry_bytes})."
                            )
                        if total_uncompressed > int(max_uncompressed_bytes):
                            raise ArchiveQuotaError(
                                f"Total uncompressed archive size exceeds limit ({max_uncompressed_bytes})."
                            )
                        if actual_entry_bytes > member.file_size and member.file_size > 10240:
                            actual_ratio = actual_entry_bytes / max(1, member.compress_size)
                            if actual_ratio > int(max_compression_ratio):
                                raise ArchiveQuotaError(
                                    f"Zip entry {raw_name!r} actual ratio exceeds limit ({max_compression_ratio}:1)."
                                )
                        out.write(chunk)

                perm = (member.external_attr >> 16) & 0o777
                if perm:
                    try:
                        # Restrict writable bits cleanly; keep execute permission if present
                        safe_perm = perm & 0o755
                        os.chmod(dest, safe_perm or 0o644)
                    except OSError:
                        pass

        return extract_dir

    def _cleanup_staging(self):
        if self.staged_dir and os.path.exists(self.staged_dir):
            shutil.rmtree(self.staged_dir, ignore_errors=True)
        self.staged_dir = None
        self.extracted_dir = None

    def download_update(self, progress_callback=None, bytes_callback=None):
        """Download, verify signature/SHA-256, and extract release asset inside an isolated temp staging directory."""
        if not self.download_url or self.download_url == self.release_page_url:
            raise UpdateError("No downloadable update package URL available.")

        self.last_error = None
        self._cleanup_staging()

        try:
            self._validate_url(self.download_url)
            remote_name = self.asset_name or os.path.basename(urllib.parse.urlparse(self.download_url).path)
            validated_remote_name = _validate_asset_filename(remote_name, allow_aux=False)
            ext = _extract_archive_extension(validated_remote_name)

            self.staged_dir = tempfile.mkdtemp(prefix="speedview_update_")
            real_stage = os.path.realpath(self.staged_dir)
            safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", str(self.latest_version or "latest"))
            local_filename = f"speedview-update-{safe_ver}{ext}"
            dest_path = os.path.realpath(os.path.join(real_stage, local_filename))
            if not dest_path.startswith(real_stage + os.sep):
                raise UnsafeAssetPathError("Resolved staging destination escaped staging root.")

            headers = {"User-Agent": f"SpeedView/{self.current_version}"}
            digest = hashlib.sha256()
            with self._safe_get(self.download_url, stream=True, headers=headers, timeout=60) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                total_size = 0
                if content_length is not None:
                    try:
                        total_size = int(content_length)
                    except ValueError:
                        total_size = 0
                if total_size > self.max_download_bytes:
                    raise DownloadSizeExceededError(
                        f"Update size ({total_size} bytes) exceeds limit ({self.max_download_bytes} bytes)."
                    )

                downloaded = 0
                with open(dest_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=16384):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > self.max_download_bytes:
                            raise DownloadSizeExceededError(
                                f"Downloaded bytes exceeded limit ({self.max_download_bytes} bytes)."
                            )
                        digest.update(chunk)
                        f.write(chunk)
                        if bytes_callback:
                            bytes_callback(downloaded, total_size)
                        if progress_callback:
                            if total_size > 0:
                                progress_callback(min(100.0, (downloaded / total_size) * 100.0))
                            else:
                                progress_callback(-1.0)

            if downloaded <= 0:
                raise DownloadSizeExceededError("Downloaded update archive was empty.")

            self._verify_downloaded_artifact(dest_path, digest.hexdigest(), validated_remote_name)

            if progress_callback:
                progress_callback(100.0)

            self.extracted_dir = None
            if dest_path.lower().endswith(".zip"):
                extract_dir = os.path.join(real_stage, "extracted")
                self._safe_extract_zip(
                    dest_path,
                    extract_dir,
                    max_entries=self.max_zip_entries,
                    max_entry_bytes=self.max_entry_bytes,
                    max_uncompressed_bytes=self.max_uncompressed_bytes,
                    max_compression_ratio=self.max_compression_ratio,
                )
                self.extracted_dir = extract_dir

            return dest_path
        except Exception as e:
            self.last_error = str(e)
            logger.error("Download/verification failed: %s", e)
            self._cleanup_staging()
            raise

    def _resolve_payload(self, update_path):
        """Return (payload_dir, cleanable_staged_root, is_extracted) from a downloaded zip, dir, or binary."""
        abs_update = os.path.abspath(update_path)
        if os.path.isdir(abs_update):
            owned_stage = (
                self.staged_dir
                and os.path.realpath(abs_update) == os.path.realpath(self.staged_dir)
            )
            return abs_update, (abs_update if owned_stage else ""), True

        if abs_update.lower().endswith(".zip"):
            parent_dir = os.path.dirname(abs_update)
            owned_stage = (
                self.staged_dir
                and os.path.realpath(parent_dir) == os.path.realpath(self.staged_dir)
            )
            if owned_stage:
                staged_root = self.staged_dir
                extract_dir = os.path.join(staged_root, "extracted")
                if not os.path.isdir(extract_dir) or not os.listdir(extract_dir):
                    self._safe_extract_zip(abs_update, extract_dir)
                return extract_dir, staged_root, True

            isolated_stage = tempfile.mkdtemp(prefix="speedview_update_")
            extract_dir = os.path.join(isolated_stage, "extracted")
            self._safe_extract_zip(abs_update, extract_dir)
            return extract_dir, isolated_stage, True

        parent_dir = os.path.dirname(abs_update)
        owned_stage = (
            self.staged_dir
            and os.path.realpath(parent_dir) == os.path.realpath(self.staged_dir)
        )
        return abs_update, (parent_dir if owned_stage else ""), False

    @staticmethod
    def _find_app_bundle_or_binary(path):
        """For macOS .app bundles, find the *.app bundle root; otherwise return the file/dir."""
        norm = os.path.abspath(path)
        parts = norm.split(os.sep)
        for i, part in enumerate(parts):
            if part.endswith(".app"):
                return os.sep.join(parts[: i + 1]) or os.sep
        return norm

    @staticmethod
    def _get_project_root():
        return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

    @staticmethod
    def _contains_source_entrypoint(path):
        if not path or not os.path.isdir(path):
            return False
        if os.path.isfile(os.path.join(path, "main.py")) and os.path.isdir(os.path.join(path, "speedview")):
            return True
        entries = os.listdir(path)
        if len(entries) == 1:
            inner = os.path.join(path, entries[0])
            return os.path.isfile(os.path.join(inner, "main.py")) and os.path.isdir(os.path.join(inner, "speedview"))
        return False

    @staticmethod
    def _is_onedir_bundle(path):
        """Return True when directory holds a PyInstaller onedir layout (exe + _internal/libs)."""
        if not path or not os.path.isdir(path):
            return False
        entries = os.listdir(path)
        if "_internal" in entries and os.path.isdir(os.path.join(path, "_internal")):
            return True
        has_binary = any(
            name.endswith(".exe") or name in ("SpeedView", "SpeedView-linux-x64")
            for name in entries
        )
        return has_binary and len(entries) > 1

    @staticmethod
    def _validate_payload_layout(src_entry, target_abs, source_run=False):
        """Verify staged payload contains the expected SpeedView entrypoint before swapping."""
        if not src_entry or not os.path.exists(src_entry):
            raise UpdateInstallError(f"Staged payload source missing: {src_entry}")

        if target_abs.endswith(".app") or src_entry.endswith(".app"):
            if not os.path.isdir(src_entry) or not os.path.isdir(os.path.join(src_entry, "Contents")):
                raise UpdateInstallError(f"Invalid macOS .app payload bundle: {src_entry}")
            return

        if os.path.isdir(src_entry):
            if source_run:
                if not os.path.isfile(os.path.join(src_entry, "main.py")):
                    raise UpdateInstallError("Source update archive does not contain main.py.")
                return
            expected_names = ("SpeedView.exe", "SpeedView", "SpeedView-linux-x64", os.path.basename(target_abs), "main.py")
            if not any(os.path.isfile(os.path.join(src_entry, name)) for name in expected_names):
                raise UpdateInstallError(f"Staged bundle does not contain a SpeedView executable: {src_entry}")
            return

        if os.path.getsize(src_entry) <= 0:
            raise UpdateInstallError(f"Staged executable payload is empty: {src_entry}")

        src_base = os.path.basename(src_entry)
        target_base = os.path.basename(target_abs)
        allowed_names = {target_base, "SpeedView.exe", "SpeedView", "SpeedView-linux-x64"}
        if src_base not in allowed_names and not src_base.lower().endswith((".exe", ".appimage", ".deb")):
            raise UpdateInstallError(
                f"Staged single-file payload {src_base!r} does not match an expected executable."
            )

    def can_self_replace(self, target_path=None):
        """Return True when a valid frozen executable, explicit target, or source checkout can be updated."""
        if target_path or getattr(sys, "frozen", False):
            return True
        return os.path.isfile(os.path.join(self._get_project_root(), "main.py"))

    @staticmethod
    def _resolve_python_executable():
        """Return a Python interpreter executable suitable for launching the updater subprocess."""
        if not getattr(sys, "frozen", False) and sys.executable:
            return sys.executable
        return shutil.which("python3") or shutil.which("python")

    @staticmethod
    def _is_dir_writable(path):
        target_dir = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(target_dir):
            return True
        return os.access(target_dir, os.W_OK)

    @staticmethod
    def _launch_elevated_windows(executable, arguments=""):
        """Prompt UAC elevation on Windows when updating protected directories like Program Files."""
        try:
            import ctypes
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", executable, arguments, None, 1)
            return int(rc) > 32
        except Exception as e:
            logger.error("Windows elevated updater launch failed: %s", e)
            return False

    def install_update(self, update_file, target_path=None, restart=True, launch_script=True, wait_pid=None):
        """
        Launch a transactional helper that waits for PID exit, validates payload,
        backs up existing installation, performs full bundle swap (removing stale files),
        restores backup on failure, and cleans staging only on success.
        """
        self.last_error = None
        try:
            if not update_file or not os.path.exists(update_file):
                raise FileNotFoundError(f"Update artifact not found: {update_file}")

            if not self.can_self_replace(target_path):
                raise UpdateInstallError("Self-replacement is not available in this environment.")

            payload_path, staged_root, _ = self._resolve_payload(update_file)
            is_source_run = not target_path and not getattr(sys, "frozen", False)
            if target_path:
                resolved_target = target_path
            elif getattr(sys, "frozen", False):
                resolved_target = sys.executable
            else:
                resolved_target = self._get_project_root()

            target_bundle = self._find_app_bundle_or_binary(resolved_target)
            target_abs = os.path.abspath(target_bundle)
            target_name = os.path.basename(target_abs)
            src_entry = self._pick_source_entry(payload_path, target_name)
            self._validate_payload_layout(src_entry, target_abs, source_run=is_source_run)

            pid_to_wait = os.getpid() if wait_pid is None else int(wait_pid)
            python_exe = self._resolve_python_executable()
            system = platform.system()
            needs_windows_elevation = (
                system == "Windows"
                and launch_script
                and not self._is_dir_writable(resolved_target)
            )

            if python_exe:
                script_path = self._create_python_updater_script(
                    payload_path=payload_path,
                    staged_root=staged_root,
                    target_path=resolved_target,
                    pid=pid_to_wait,
                    restart=restart,
                    source_run=is_source_run,
                )
                self.last_helper_script = script_path
                if launch_script:
                    if needs_windows_elevation:
                        return self._launch_elevated_windows(python_exe, f'"{script_path}"')
                    kwargs = {"close_fds": True}
                    if system == "Windows":
                        kwargs["creationflags"] = (
                            getattr(subprocess, "CREATE_NO_WINDOW", 0)
                            | getattr(subprocess, "DETACHED_PROCESS", 0)
                            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        )
                    else:
                        kwargs["start_new_session"] = True
                        kwargs["stdin"] = subprocess.DEVNULL
                        kwargs["stdout"] = subprocess.DEVNULL
                        kwargs["stderr"] = subprocess.DEVNULL
                    self.last_helper_process = subprocess.Popen([python_exe, script_path], **kwargs)
                return True

            if system == "Windows":
                script_path = self._create_windows_updater_script(
                    payload_path=payload_path,
                    staged_root=staged_root,
                    target_path=resolved_target,
                    pid=pid_to_wait,
                    restart=restart,
                    source_run=is_source_run,
                )
                self.last_helper_script = script_path
                if launch_script:
                    if needs_windows_elevation:
                        return self._launch_elevated_windows("cmd.exe", f'/c "{script_path}"')
                    flags = (
                        getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        | getattr(subprocess, "DETACHED_PROCESS", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                    self.last_helper_process = subprocess.Popen(
                        ["cmd", "/c", script_path],
                        creationflags=flags,
                        close_fds=True,
                    )
                return True

            script_path = self._create_posix_updater_script(
                payload_path=payload_path,
                staged_root=staged_root,
                target_path=resolved_target,
                pid=pid_to_wait,
                restart=restart,
                source_run=is_source_run,
            )
            self.last_helper_script = script_path
            if launch_script:
                self.last_helper_process = subprocess.Popen(
                    ["/bin/sh", script_path],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
            return True
        except Exception as e:
            self.last_error = str(e)
            logger.error("Installation failed: %s", e)
            return False

    @staticmethod
    def _find_relaunch_binary(dest_dir, preferred_name):
        for candidate in (preferred_name, "SpeedView.exe", "SpeedView", "SpeedView-linux-x64"):
            if not candidate:
                continue
            full = os.path.join(dest_dir, candidate)
            if os.path.isfile(full):
                return full
        return os.path.join(dest_dir, preferred_name) if preferred_name else dest_dir

    def _create_python_updater_script(
        self,
        payload_path,
        staged_root,
        target_path,
        pid,
        restart=True,
        source_run=False,
        wait_timeout=20.0,
        diagnostic_log=None,
        helper_path=None,
    ):
        """Create a transactional Python helper script with PID wait deadline, atomic swap, and rollback."""
        target_bundle = self._find_app_bundle_or_binary(target_path)
        target_abs = os.path.abspath(target_bundle)
        target_name = os.path.basename(target_abs)
        src_entry = self._pick_source_entry(payload_path, target_name)

        is_app_bundle = False
        is_source_payload = bool(
            source_run
            or (
                os.path.isdir(src_entry)
                and os.path.isfile(os.path.join(src_entry, "main.py"))
                and os.path.isdir(os.path.join(src_entry, "speedview"))
            )
        )
        if (target_abs.endswith(".app") and src_entry.endswith(".app")) or (
            os.path.isdir(src_entry) and src_entry.endswith(".app")
        ):
            is_app_bundle = True
            dest_path = target_abs if target_abs.endswith(".app") else os.path.join(target_abs, os.path.basename(src_entry))
            relaunch_args = ["open", "-n", dest_path] if restart else []
            expected_entries = ["Contents"]
        elif os.path.isdir(src_entry):
            dest_path = target_abs if os.path.isdir(target_abs) else os.path.dirname(target_abs)
            if is_source_payload and os.path.isfile(os.path.join(src_entry, "main.py")):
                relaunch_args = [sys.executable, os.path.join(dest_path, "main.py")] if restart else []
                expected_entries = ["main.py"]
            else:
                relaunch_target = (
                    target_abs
                    if os.path.isfile(target_abs)
                    else self._find_relaunch_binary(dest_path, target_name)
                )
                relaunch_args = [relaunch_target] if restart else []
                expected_entries = [os.path.basename(relaunch_target), "SpeedView.exe", "SpeedView", "SpeedView-linux-x64"]
        else:
            dest_path = (
                os.path.join(target_abs, os.path.basename(src_entry))
                if os.path.isdir(target_abs)
                else target_abs
            )
            relaunch_args = [dest_path] if restart else []
            expected_entries = [os.path.basename(dest_path)]

        log_path = diagnostic_log or UPDATE_DIAGNOSTIC_LOG
        staged_abs = os.path.abspath(staged_root) if staged_root else ""
        script_body = f'''import fnmatch
import os
import shutil
import stat
import subprocess
import sys
import time

PID = {int(pid)}
SRC_ENTRY = {repr(os.path.abspath(src_entry))}
DEST_PATH = {repr(dest_path)}
STAGED_ROOT = {repr(staged_abs)}
RELAUNCH_ARGS = {repr(relaunch_args)}
IS_APP_BUNDLE = {repr(is_app_bundle)}
EXPECTED_ENTRIES = {repr(expected_entries)}
LOG_PATH = {repr(log_path)}
IS_WINDOWS = os.name == 'nt'
WAIT_TIMEOUT_SECS = {float(wait_timeout)}
PRESERVE_PATTERNS = ('unins*.exe', 'unins*.dat', '.speedview-manifest.json')


def write_diag(msg):
    try:
        log_dir = os.path.dirname(LOG_PATH)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as lf:
            lf.write(f"[{{time.strftime('%Y-%m-%d %H:%M:%S')}}] {{msg}}\\n")
    except OSError:
        pass


def is_pid_alive(pid):
    if pid <= 0:
        return False
    if IS_WINDOWS:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    stat_file = f"/proc/{{pid}}/stat"
    if os.path.isfile(stat_file):
        try:
            with open(stat_file, 'r', encoding='utf-8', errors='ignore') as sf:
                raw = sf.read()
            rparen = raw.rfind(')')
            if rparen != -1 and len(raw) > rparen + 2 and raw[rparen + 2] == 'Z':
                return False
        except OSError:
            pass
    return True


def wait_for_exit(pid, timeout_secs):
    if pid <= 0:
        return True
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.15)
    return not is_pid_alive(pid)


def copy_dir_preserved(src_dir, next_dir, old_dir):
    if os.path.exists(next_dir):
        shutil.rmtree(next_dir)
    shutil.copytree(src_dir, next_dir, copy_function=shutil.copy2)
    if old_dir and os.path.isdir(old_dir):
        for fname in os.listdir(old_dir):
            if any(fnmatch.fnmatch(fname.lower(), pat) for pat in PRESERVE_PATTERNS):
                src_p = os.path.join(old_dir, fname)
                dst_p = os.path.join(next_dir, fname)
                if os.path.isfile(src_p) and not os.path.exists(dst_p):
                    shutil.copy2(src_p, dst_p)
    if not IS_WINDOWS:
        for root, _dirs, files in os.walk(next_dir):
            for fname in files:
                if fname in ('SpeedView', 'SpeedView-linux-x64'):
                    fpath = os.path.join(root, fname)
                    os.chmod(fpath, os.stat(fpath).st_mode | stat.S_IXUSR)


def verify_dest():
    if os.path.isdir(SRC_ENTRY):
        if not os.path.isdir(DEST_PATH):
            return False
        return any(os.path.exists(os.path.join(DEST_PATH, name)) for name in EXPECTED_ENTRIES if name)
    return os.path.isfile(DEST_PATH) and os.path.getsize(DEST_PATH) > 0


def main():
    if not wait_for_exit(PID, WAIT_TIMEOUT_SECS):
        write_diag(f"Aborted update: target PID {{PID}} remained active after {{WAIT_TIMEOUT_SECS}}s.")
        return 2

    parent_dir = os.path.dirname(os.path.abspath(DEST_PATH))
    os.makedirs(parent_dir, exist_ok=True)
    suffix = f"{{os.getpid()}}_{{int(time.time())}}"
    next_path = f"{{DEST_PATH}}.new_{{suffix}}"
    backup_path = f"{{DEST_PATH}}.bak_{{suffix}}"
    had_existing = os.path.exists(DEST_PATH)

    try:
        if os.path.isdir(SRC_ENTRY):
            copy_dir_preserved(SRC_ENTRY, next_path, DEST_PATH if had_existing else None)
        else:
            shutil.copy2(SRC_ENTRY, next_path)
            if not IS_WINDOWS:
                os.chmod(next_path, os.stat(next_path).st_mode | stat.S_IXUSR)

        if had_existing:
            if os.path.exists(backup_path):
                if os.path.isdir(backup_path):
                    shutil.rmtree(backup_path)
                else:
                    os.remove(backup_path)
            os.replace(DEST_PATH, backup_path) if os.path.isfile(DEST_PATH) else shutil.move(DEST_PATH, backup_path)

        try:
            shutil.move(next_path, DEST_PATH)
            if not verify_dest():
                raise RuntimeError("Replaced installation failed entrypoint verification.")
        except Exception as swap_exc:
            write_diag(f"Swap failed ({{swap_exc}}); rolling back.")
            if os.path.exists(DEST_PATH):
                try:
                    if os.path.isdir(DEST_PATH):
                        shutil.rmtree(DEST_PATH)
                    else:
                        os.remove(DEST_PATH)
                except OSError:
                    pass
            if had_existing and os.path.exists(backup_path):
                shutil.move(backup_path, DEST_PATH)
            raise
    except Exception as exc:
        write_diag(f"Transactional update failed: {{exc}}")
        if os.path.exists(next_path):
            try:
                if os.path.isdir(next_path):
                    shutil.rmtree(next_path, ignore_errors=True)
                else:
                    os.remove(next_path)
            except OSError:
                pass
        return 3

    if os.path.exists(backup_path):
        try:
            if os.path.isdir(backup_path):
                shutil.rmtree(backup_path, ignore_errors=True)
            else:
                os.remove(backup_path)
        except OSError:
            pass

    if STAGED_ROOT and os.path.exists(STAGED_ROOT):
        real_stage = os.path.realpath(STAGED_ROOT)
        real_dest = os.path.realpath(DEST_PATH)
        try:
            if os.path.commonpath([real_dest, real_stage]) != real_stage:
                shutil.rmtree(real_stage, ignore_errors=True)
        except ValueError:
            shutil.rmtree(real_stage, ignore_errors=True)

    if RELAUNCH_ARGS:
        kwargs = {{'close_fds': True}}
        if IS_WINDOWS:
            kwargs['creationflags'] = (
                getattr(subprocess, 'DETACHED_PROCESS', 0)
                | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            )
        else:
            kwargs['start_new_session'] = True
            kwargs['stdin'] = subprocess.DEVNULL
            kwargs['stdout'] = subprocess.DEVNULL
            kwargs['stderr'] = subprocess.DEVNULL
        subprocess.Popen(RELAUNCH_ARGS, **kwargs)

    try:
        os.remove(__file__)
    except OSError:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
'''

        if helper_path:
            with open(helper_path, "w", encoding="utf-8") as f:
                f.write(script_body)
            return helper_path
        fd, script_path = tempfile.mkstemp(prefix="speedview_updater_", suffix=".py")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(script_body)
        return script_path

    @staticmethod
    def _pick_source_entry(payload_path, target_basename):
        """Pick the matching file, onedir directory, .app, or unwrapped root inside extracted payload."""
        if os.path.isfile(payload_path):
            return payload_path
        entries = os.listdir(payload_path)
        if not entries:
            return payload_path

        if len(entries) == 1:
            only_path = os.path.join(payload_path, entries[0])
            return only_path

        if UpdateChecker._is_onedir_bundle(payload_path):
            return payload_path

        for name in entries:
            if name == target_basename:
                return os.path.join(payload_path, name)
        for name in entries:
            if name.endswith((".exe", ".app")):
                return os.path.join(payload_path, name)
        return payload_path

    def _create_windows_updater_script(
        self, payload_path, staged_root, target_path, pid, restart=True, source_run=False
    ):
        """PowerShell transactional updater fallback when external Python is unavailable on Windows."""
        target_abs = os.path.abspath(target_path)
        target_dir = target_abs if os.path.isdir(target_abs) else os.path.dirname(target_abs)
        target_name = os.path.basename(target_abs)
        src_entry = self._pick_source_entry(payload_path, target_name)

        is_dir = os.path.isdir(src_entry)
        if is_dir:
            dest_path = target_dir
            if source_run and os.path.isfile(os.path.join(src_entry, "main.py")):
                relaunch_exe = sys.executable
                relaunch_arg = os.path.join(target_dir, "main.py")
            else:
                relaunch_exe = target_abs if os.path.isfile(target_abs) else self._find_relaunch_binary(target_dir, target_name)
                relaunch_arg = ""
        else:
            dest_path = target_abs if not os.path.isdir(target_abs) else os.path.join(target_dir, os.path.basename(src_entry))
            relaunch_exe = dest_path
            relaunch_arg = ""

        # Use base64-encoded JSON payload so special characters/spaces never interpolate into batch/PowerShell code
        plan_json = json.dumps(
            {
                "pid": int(pid),
                "src": os.path.abspath(src_entry),
                "dest": os.path.abspath(dest_path),
                "staged": os.path.abspath(staged_root) if staged_root else "",
                "is_dir": is_dir,
                "restart": bool(restart),
                "relaunch_exe": relaunch_exe,
                "relaunch_arg": relaunch_arg,
            }
        )
        plan_b64 = base64.b64encode(plan_json.encode("utf-8")).decode("ascii")
        ps_code = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$cfg = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{plan_b64}')) | ConvertFrom-Json\n"
            "if ($cfg.pid -gt 0) {\n"
            "  $deadline = (Get-Date).AddSeconds(20)\n"
            "  while ((Get-Date) -lt $deadline) {\n"
            "    if (-not (Get-Process -Id $cfg.pid -ErrorAction SilentlyContinue)) { break }\n"
            "    Start-Sleep -Milliseconds 200\n"
            "  }\n"
            "  if (Get-Process -Id $cfg.pid -ErrorAction SilentlyContinue) { exit 2 }\n"
            "}\n"
            "$bak = $cfg.dest + '.bak_' + $PID\n"
            "$new = $cfg.dest + '.new_' + $PID\n"
            "if ($cfg.is_dir) { Copy-Item -LiteralPath $cfg.src -Destination $new -Recurse -Force } else { Copy-Item -LiteralPath $cfg.src -Destination $new -Force }\n"
            "$had = Test-Path -LiteralPath $cfg.dest\n"
            "if ($had) { Move-Item -LiteralPath $cfg.dest -Destination $bak -Force }\n"
            "try { Move-Item -LiteralPath $new -Destination $cfg.dest -Force } catch { if ($had -and (Test-Path -LiteralPath $bak)) { Move-Item -LiteralPath $bak -Destination $cfg.dest -Force }; throw }\n"
            "if (Test-Path -LiteralPath $bak) { Remove-Item -LiteralPath $bak -Recurse -Force -ErrorAction SilentlyContinue }\n"
            "if ($cfg.staged -and (Test-Path -LiteralPath $cfg.staged)) { Remove-Item -LiteralPath $cfg.staged -Recurse -Force -ErrorAction SilentlyContinue }\n"
            "if ($cfg.restart -and $cfg.relaunch_exe) {\n"
            "  if ($cfg.relaunch_arg) { Start-Process -FilePath $cfg.relaunch_exe -ArgumentList @($cfg.relaunch_arg) } else { Start-Process -FilePath $cfg.relaunch_exe }\n"
            "}\n"
        )
        encoded_cmd = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
        fd, script_path = tempfile.mkstemp(prefix="speedview_updater_", suffix=".bat")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(
                "@echo off\r\n"
                f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded_cmd}\r\n"
                "set RC=%ERRORLEVEL%\r\n"
                '(goto) 2>nul & del "%~f0"\r\n'
                "exit /b %RC%\r\n"
            )
        return script_path

    def _create_posix_updater_script(
        self, payload_path, staged_root, target_path, pid, restart=True, source_run=False
    ):
        """POSIX shell transactional updater fallback with strict PID deadline and backup/rollback."""
        target_bundle = self._find_app_bundle_or_binary(target_path)
        target_name = os.path.basename(target_bundle)
        src_entry = self._pick_source_entry(payload_path, target_name)

        def q(p):
            return "'" + str(p).replace("'", "'\"'\"'") + "'"

        is_dir = os.path.isdir(src_entry)
        if target_bundle.endswith(".app") and src_entry.endswith(".app"):
            dest_path = target_bundle
            relaunch_cmd = f"open -n {q(dest_path)}" if restart else ""
        elif is_dir and src_entry.endswith(".app"):
            dest_path = target_bundle if target_bundle.endswith(".app") else os.path.join(target_bundle, os.path.basename(src_entry))
            relaunch_cmd = f"open -n {q(dest_path)}" if restart else ""
        elif is_dir:
            dest_path = target_bundle if os.path.isdir(target_bundle) else os.path.dirname(target_bundle)
            if not restart:
                relaunch_cmd = ""
            elif source_run and os.path.isfile(os.path.join(src_entry, "main.py")):
                relaunch_cmd = f"nohup {q(sys.executable)} {q(os.path.join(dest_path, 'main.py'))} >/dev/null 2>&1 &"
            else:
                relaunch_target = (
                    target_bundle
                    if os.path.isfile(target_bundle)
                    else self._find_relaunch_binary(dest_path, target_name)
                )
                relaunch_cmd = f"nohup {q(relaunch_target)} >/dev/null 2>&1 &"
        else:
            dest_path = (
                os.path.join(target_bundle, os.path.basename(src_entry))
                if os.path.isdir(target_bundle)
                else target_bundle
            )
            relaunch_cmd = f"nohup {q(dest_path)} >/dev/null 2>&1 &" if restart else ""

        wait_block = ""
        if int(pid) > 0:
            wait_block = (
                f"PID={int(pid)}\n"
                "TRIES=0\n"
                "while kill -0 \"$PID\" 2>/dev/null && [ \"$TRIES\" -lt 100 ]; do\n"
                "  sleep 0.2\n"
                "  TRIES=$((TRIES + 1))\n"
                "done\n"
                "if kill -0 \"$PID\" 2>/dev/null; then\n"
                "  exit 2\n"
                "fi\n"
            )

        q_src = q(os.path.abspath(src_entry))
        q_dest = q(os.path.abspath(dest_path))
        q_next = q(os.path.abspath(dest_path) + ".new_$$")
        q_bak = q(os.path.abspath(dest_path) + ".bak_$$")
        cleanup_staged_cmd = f"rm -rf {q(os.path.abspath(staged_root))}" if staged_root else ":"

        if is_dir:
            stage_cmd = (
                f"rm -rf {q_next} && cp -R {q_src} {q_next}\n"
                f"for f in {q_next}/SpeedView {q_next}/SpeedView-linux-x64; do [ -f \"$f\" ] && chmod +x \"$f\" || true; done\n"
            )
        else:
            stage_cmd = f"cp -f {q_src} {q_next} && chmod +x {q_next}\n"

        script_content = (
            "#!/bin/sh\n"
            "set -eu\n"
            f"{wait_block}"
            f"mkdir -p {q(os.path.dirname(os.path.abspath(dest_path)))}\n"
            f"{stage_cmd}"
            f"HAD_DEST=0\n"
            f"if [ -e {q_dest} ]; then\n"
            f"  HAD_DEST=1\n"
            f"  rm -rf {q_bak}\n"
            f"  mv {q_dest} {q_bak}\n"
            "fi\n"
            f"if ! mv {q_next} {q_dest}; then\n"
            f"  if [ \"$HAD_DEST\" -eq 1 ] && [ -e {q_bak} ]; then mv {q_bak} {q_dest} || true; fi\n"
            f"  rm -rf {q_next}\n"
            "  exit 3\n"
            "fi\n"
            f"rm -rf {q_bak}\n"
            f"{cleanup_staged_cmd}\n"
            f"{relaunch_cmd}\n"
            "rm -f \"$0\"\n"
        )
        fd, script_path = tempfile.mkstemp(prefix="speedview_updater_", suffix=".sh")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(script_content)
        os.chmod(script_path, os.stat(script_path).st_mode | stat.S_IXUSR)
        return script_path