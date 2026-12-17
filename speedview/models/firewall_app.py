from dataclasses import dataclass, field
from enum import Enum
import hashlib
import ntpath
import os
import re
from typing import Iterable, List, Optional


class FirewallRuleState(str, Enum):
    ALLOWED = "Allowed"
    BLOCKED = "Blocked"
    UNMANAGED = "No SpeedView rule / System-managed"
    AMBIGUOUS = "Path unresolved"
    UNAVAILABLE = "Service unavailable"


class BandwidthPolicyState(str, Enum):
    NONE = "No limit"
    CONFIGURED = "Configured (not applied)"
    ACTIVE = "Active"
    DEGRADED = "Degraded"
    MISSING = "Missing from OS"
    FAILED = "Failed"
    UNSUPPORTED = "Unsupported"


_WINDOWS_DRIVE_OR_UNC_RE = re.compile(r"^(?:\\\\\?\\)?(?:[A-Za-z]:[\\/]|\\\\[^\\/\r\n]+\\[^\\/\r\n]+)")
_FORBIDDEN_CONTROL_CHARS = ("\x00", "\r", "\n", "\t")
_FORBIDDEN_SHELL_CHARS = ('"', "*", "<", ">", "|", ";", "&", "`")


def is_windows_style_path(path: str) -> bool:
    """Return True when path uses Windows drive-letter, verbatim \\\\?\\, or UNC syntax."""
    return bool(path and _WINDOWS_DRIVE_OR_UNC_RE.match(path))


def canonicalize_executable_path(raw_path: Optional[str]) -> Optional[str]:
    """
    Validate and canonicalize an executable path without trusting shell-quoted strings or relative blobs.
    Supports spaces, Unicode characters, and Windows \\\\?\\ long paths while rejecting control/shell chars.
    Returns None when empty, malformed, relative, or unresolvable.
    """
    if not raw_path or not isinstance(raw_path, str):
        return None
    candidate = raw_path.strip()
    if not candidate:
        return None

    # Strip one pair of surrounding double quotes if present cleanly
    if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
        candidate = candidate[1:-1].strip()
    if not candidate:
        return None

    if any(ch in candidate for ch in _FORBIDDEN_CONTROL_CHARS):
        return None
    if any(ch in candidate for ch in _FORBIDDEN_SHELL_CHARS):
        return None

    # Allow '?' only as part of Windows verbatim prefix \\?\
    q_check = candidate[4:] if candidate.startswith("\\\\?\\") else candidate
    if "?" in q_check:
        return None

    if is_windows_style_path(candidate):
        prefix = ""
        rest = candidate
        if candidate.startswith("\\\\?\\"):
            prefix = "\\\\?\\"
            rest = candidate[4:]
        if not (re.match(r"^[A-Za-z]:[\\/]", rest) or rest.startswith("\\\\")):
            return None
        norm = ntpath.normpath(rest)
        if len(norm) >= 2 and norm[1] == ":":
            norm = norm[0].upper() + norm[1:]
        full = f"{prefix}{norm}"
        low = full.lower()
        # Reject directory-only or bare drive roots
        if norm.endswith("\\") or re.match(r"^[A-Za-z]:\\?$", norm):
            return None
        if not low.endswith((".exe", ".com", ".bat", ".cmd")) and "." not in ntpath.basename(norm):
            return None
        return full

    # POSIX absolute path
    if not os.path.isabs(candidate):
        return None
    resolved = os.path.realpath(os.path.abspath(candidate))
    if resolved == os.sep or os.path.isdir(resolved):
        return None
    return resolved


def canonical_identity_key(canonical_exe_path: Optional[str], display_name: str = "") -> str:
    """Return stable cross-window identity key (canonical path normalized for OS case)."""
    canon = canonicalize_executable_path(canonical_exe_path)
    if canon:
        if is_windows_style_path(canon):
            stripped = canon[4:] if canon.startswith("\\\\?\\") else canon
            return stripped.lower()
        return os.path.normcase(canon)
    clean_name = (display_name or "unknown").strip().lower()
    return f"unresolved:{clean_name}"


def build_app_rule_prefix(canonical_exe_path: str) -> str:
    """Build deterministic SpeedView Windows Firewall rule prefix from canonical exe path."""
    key = canonical_identity_key(canonical_exe_path)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"SpeedView_App_{digest}"


def build_qos_policy_name(canonical_exe_path: str) -> str:
    """Build deterministic SpeedView Windows QoS policy identifier from canonical exe path."""
    key = canonical_identity_key(canonical_exe_path)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"SpeedView_QoS_{digest}"


@dataclass
class ApplicationIdentity:
    """Shared canonical identity model used by both Firewall UI and Data Usage bandwidth controls."""

    display_name: str
    executable_path: Optional[str] = None
    raw_path: Optional[str] = None
    icon_path: Optional[str] = None
    publisher: Optional[str] = None
    product_name: Optional[str] = None
    discovery_source: str = "unknown"
    discovery_sources: List[str] = field(default_factory=list)
    pids: List[int] = field(default_factory=list)
    firewall_state: FirewallRuleState = FirewallRuleState.UNMANAGED
    firewall_rule_names: List[str] = field(default_factory=list)
    has_external_rules: bool = False
    external_rule_summary: str = ""
    bandwidth_state: BandwidthPolicyState = BandwidthPolicyState.NONE
    bandwidth_policy_id: Optional[str] = None
    bandwidth_limit_kbps: Optional[int] = None
    bandwidth_direction: str = ""
    wfp_blocked: bool = False
    terminated_connections: int = 0
    external_rules_overridden: int = 0
    last_error: Optional[str] = None

    def __post_init__(self):
        canon = canonicalize_executable_path(self.executable_path)
        if self.executable_path and canon is None and not self.raw_path:
            self.raw_path = self.executable_path
        self.executable_path = canon
        if self.discovery_source and self.discovery_source not in self.discovery_sources:
            self.discovery_sources.append(self.discovery_source)
        if not self.is_resolvable and self.firewall_state == FirewallRuleState.UNMANAGED:
            self.firewall_state = FirewallRuleState.AMBIGUOUS

    @property
    def is_resolvable(self) -> bool:
        return bool(self.executable_path)

    @property
    def pid(self) -> Optional[int]:
        return self.pids[0] if self.pids else None

    @property
    def identity_key(self) -> str:
        return canonical_identity_key(self.executable_path, self.display_name)


def _prefer_display_name(existing_name: str, new_name: str) -> str:
    a = (existing_name or "").strip()
    b = (new_name or "").strip()
    if not a:
        return b
    if not b:
        return a
    a_is_exe = a.lower().endswith(".exe")
    b_is_exe = b.lower().endswith(".exe")
    if a_is_exe and not b_is_exe:
        return b
    if b_is_exe and not a_is_exe:
        return a
    return a if len(a) >= len(b) else b


def merge_application_records(records: Iterable[ApplicationIdentity]) -> List[ApplicationIdentity]:
    """De-duplicate ApplicationIdentity entries strictly by canonical executable path."""
    by_key = {}
    order = []
    for rec in records:
        key = rec.identity_key
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = rec
            order.append(key)
            continue

        existing.display_name = _prefer_display_name(existing.display_name, rec.display_name)
        if not existing.icon_path and rec.icon_path:
            existing.icon_path = rec.icon_path
        if not existing.publisher and rec.publisher:
            existing.publisher = rec.publisher
        if not existing.product_name and rec.product_name:
            existing.product_name = rec.product_name
        if not existing.raw_path and rec.raw_path:
            existing.raw_path = rec.raw_path
        for src in rec.discovery_sources:
            if src and src not in existing.discovery_sources:
                existing.discovery_sources.append(src)
        for p in rec.pids:
            if p not in existing.pids:
                existing.pids.append(p)
        if existing.discovery_source == "unknown" and rec.discovery_source:
            existing.discovery_source = rec.discovery_source

    result = [by_key[k] for k in order]
    result.sort(key=lambda item: (not item.is_resolvable, item.display_name.lower(), item.identity_key))
    return result
