from dataclasses import dataclass
import datetime
import json
import logging
import math
import os
import tempfile
from typing import Dict, List, Optional, Tuple

from speedview.config.config import BANDWIDTH_POLICIES_FILE
from speedview.models.firewall_app import (
    BandwidthPolicyState,
    build_qos_policy_name,
    canonical_identity_key,
    canonicalize_executable_path,
)


logger = logging.getLogger(__name__)

VALID_BANDWIDTH_UNITS = ("Kbps", "Mbps")
MIN_LIMIT_KBPS = 1
MAX_LIMIT_KBPS = 10_000_000  # 10 Gbps ceiling
BANDWIDTH_DIRECTION_OUTBOUND = "outbound"
BANDWIDTH_DIRECTION_INBOUND = "inbound"
BANDWIDTH_DIRECTION_BOTH = "both"
VALID_BANDWIDTH_DIRECTIONS = (
    BANDWIDTH_DIRECTION_BOTH,
    BANDWIDTH_DIRECTION_OUTBOUND,
    BANDWIDTH_DIRECTION_INBOUND,
)
BANDWIDTH_DIRECTION_LABEL = "Upload / Outbound"
POLICY_STORE_VERSION = 1


class BandwidthValidationError(ValueError):
    """Raised when bandwidth limit input or target executable path fails validation."""


def validate_bandwidth_limit(value, unit: str = "Mbps") -> Tuple[float, str, int, int]:
    """
    Validate a positive, finite per-app bandwidth limit without silent zero rounding or overflow.
    Returns (normalized_value, unit, limit_kbps, bits_per_second).
    """
    if unit not in VALID_BANDWIDTH_UNITS:
        raise BandwidthValidationError(f"Unsupported bandwidth unit {unit!r}; use {VALID_BANDWIDTH_UNITS}.")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BandwidthValidationError("Bandwidth limit must be a numeric value.")

    numeric = float(value)
    if not math.isfinite(numeric):
        raise BandwidthValidationError("Bandwidth limit must be finite (no NaN or Infinity).")
    if numeric <= 0.0:
        raise BandwidthValidationError("Bandwidth limit must be greater than zero.")

    kbps_exact = numeric if unit == "Kbps" else numeric * 1000.0
    if not math.isfinite(kbps_exact):
        raise BandwidthValidationError("Bandwidth limit value overflows finite limits.")
    if kbps_exact < float(MIN_LIMIT_KBPS):
        raise BandwidthValidationError(
            f"Bandwidth limit is too low; minimum supported limit is {MIN_LIMIT_KBPS} Kbps."
        )
    if kbps_exact > float(MAX_LIMIT_KBPS):
        raise BandwidthValidationError(
            f"Bandwidth limit exceeds maximum supported limit ({MAX_LIMIT_KBPS // 1000} Mbps)."
        )

    limit_kbps = int(round(kbps_exact))
    bits_per_second = int(round(kbps_exact * 1000.0))
    if limit_kbps < MIN_LIMIT_KBPS or bits_per_second < MIN_LIMIT_KBPS * 1000:
        raise BandwidthValidationError("Bandwidth limit converts below minimum 1 Kbps precision.")

    return numeric, unit, limit_kbps, bits_per_second


def format_bandwidth_limit(limit_kbps: Optional[int], limit_value: Optional[float] = None, limit_unit: Optional[str] = None) -> str:
    if limit_value is not None and limit_unit in VALID_BANDWIDTH_UNITS:
        val = float(limit_value)
        text = f"{int(val)}" if val.is_integer() else f"{val:.2f}".rstrip("0").rstrip(".")
        return f"{text} {limit_unit}"
    if limit_kbps is None:
        return "None"
    if limit_kbps >= 1000 and limit_kbps % 1000 == 0:
        return f"{limit_kbps // 1000} Mbps"
    if limit_kbps >= 1000:
        return f"{limit_kbps / 1000.0:.2f} Mbps"
    return f"{int(limit_kbps)} Kbps"


@dataclass
class BandwidthPolicy:
    policy_id: str
    executable_path: str
    display_name: str
    limit_value: float
    limit_unit: str
    limit_kbps: int
    bits_per_second: int
    direction: str = BANDWIDTH_DIRECTION_BOTH
    enabled: bool = True
    state: BandwidthPolicyState = BandwidthPolicyState.CONFIGURED
    last_error: Optional[str] = None
    updated_at: str = ""
    upload_bits_per_second: Optional[int] = None
    download_bits_per_second: Optional[int] = None
    backend: str = "auto"

    def effective_rates_bps(self) -> Tuple[int, int]:
        """Return (download_bps, upload_bps) where 0 means unthrottled in that direction."""
        if not self.enabled:
            return 0, 0
        base = max(0, int(self.bits_per_second or 0))
        if self.direction == BANDWIDTH_DIRECTION_OUTBOUND:
            up = int(self.upload_bits_per_second) if self.upload_bits_per_second is not None else base
            return 0, max(0, up)
        if self.direction == BANDWIDTH_DIRECTION_INBOUND:
            down = int(self.download_bits_per_second) if self.download_bits_per_second is not None else base
            return max(0, down), 0
        down = int(self.download_bits_per_second) if self.download_bits_per_second is not None else base
        up = int(self.upload_bits_per_second) if self.upload_bits_per_second is not None else base
        return max(0, down), max(0, up)

    @classmethod
    def create(
        cls,
        executable_path: str,
        display_name: str,
        limit_value,
        limit_unit: str = "Mbps",
        enabled: bool = True,
        state: BandwidthPolicyState = BandwidthPolicyState.CONFIGURED,
        direction: str = BANDWIDTH_DIRECTION_BOTH,
        upload_bits_per_second: Optional[int] = None,
        download_bits_per_second: Optional[int] = None,
        backend: str = "auto",
    ) -> "BandwidthPolicy":
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise BandwidthValidationError("A canonical executable path is required before creating a bandwidth policy.")
        val, unit, limit_kbps, bps = validate_bandwidth_limit(limit_value, limit_unit)
        norm_dir = direction if direction in VALID_BANDWIDTH_DIRECTIONS else BANDWIDTH_DIRECTION_OUTBOUND
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return cls(
            policy_id=build_qos_policy_name(canon),
            executable_path=canon,
            display_name=(display_name or os.path.basename(canon)).strip(),
            limit_value=val,
            limit_unit=unit,
            limit_kbps=limit_kbps,
            bits_per_second=bps,
            direction=norm_dir,
            enabled=bool(enabled),
            state=state,
            updated_at=now_iso,
            upload_bits_per_second=int(upload_bits_per_second) if upload_bits_per_second is not None else None,
            download_bits_per_second=int(download_bits_per_second) if download_bits_per_second is not None else None,
            backend=str(backend or "auto"),
        )

    def to_dict(self) -> dict:
        return {
            "policy_id": self.policy_id,
            "executable_path": self.executable_path,
            "display_name": self.display_name,
            "limit_value": self.limit_value,
            "limit_unit": self.limit_unit,
            "limit_kbps": int(self.limit_kbps),
            "bits_per_second": int(self.bits_per_second),
            "direction": self.direction,
            "enabled": bool(self.enabled),
            "state": self.state.value if isinstance(self.state, BandwidthPolicyState) else str(self.state),
            "last_error": self.last_error,
            "updated_at": self.updated_at,
            "upload_bits_per_second": self.upload_bits_per_second,
            "download_bits_per_second": self.download_bits_per_second,
            "backend": self.backend,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> Optional["BandwidthPolicy"]:
        if not isinstance(raw, dict):
            return None
        canon = canonicalize_executable_path(raw.get("executable_path"))
        if not canon:
            return None
        try:
            val, unit, limit_kbps, bps = validate_bandwidth_limit(
                raw.get("limit_value"),
                raw.get("limit_unit", "Mbps"),
            )
        except BandwidthValidationError:
            return None

        raw_state = str(raw.get("state", BandwidthPolicyState.CONFIGURED.value))
        try:
            state = BandwidthPolicyState(raw_state)
        except ValueError:
            state = BandwidthPolicyState.CONFIGURED

        raw_direction = str(raw.get("direction") or BANDWIDTH_DIRECTION_OUTBOUND)
        if raw_direction not in VALID_BANDWIDTH_DIRECTIONS:
            raw_direction = BANDWIDTH_DIRECTION_OUTBOUND
        policy_id = str(raw.get("policy_id") or build_qos_policy_name(canon))
        up_raw = raw.get("upload_bits_per_second")
        down_raw = raw.get("download_bits_per_second")
        return cls(
            policy_id=policy_id,
            executable_path=canon,
            display_name=str(raw.get("display_name") or os.path.basename(canon)),
            limit_value=val,
            limit_unit=unit,
            limit_kbps=limit_kbps,
            bits_per_second=bps,
            direction=raw_direction,
            enabled=bool(raw.get("enabled", True)),
            state=state,
            last_error=raw.get("last_error"),
            updated_at=str(raw.get("updated_at") or ""),
            upload_bits_per_second=int(up_raw) if up_raw is not None else None,
            download_bits_per_second=int(down_raw) if down_raw is not None else None,
            backend=str(raw.get("backend") or "auto"),
        )


class BandwidthPolicyStore:
    """Atomic JSON store for SpeedView per-application bandwidth policies."""

    def __init__(self, store_file: Optional[str] = None):
        self.store_file = store_file or BANDWIDTH_POLICIES_FILE

    def load(self) -> Dict[str, BandwidthPolicy]:
        if not self.store_file or not os.path.isfile(self.store_file):
            return {}
        try:
            with open(self.store_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.warning("Could not read bandwidth policy store %s: %s", self.store_file, exc)
            return {}

        if not isinstance(data, dict):
            return {}
        items = data.get("policies", [])
        if not isinstance(items, list):
            return {}

        policies: Dict[str, BandwidthPolicy] = {}
        for item in items:
            pol = BandwidthPolicy.from_dict(item)
            if pol is not None:
                policies[canonical_identity_key(pol.executable_path)] = pol
        return policies

    def save(self, policies: Dict[str, BandwidthPolicy]) -> bool:
        parent = os.path.dirname(os.path.abspath(self.store_file))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        payload = {
            "version": POLICY_STORE_VERSION,
            "policies": [pol.to_dict() for pol in policies.values()],
        }
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".bw_policies_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self.store_file)
            tmp_path = None
            return True
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def get(self, executable_path: str) -> Optional[BandwidthPolicy]:
        key = canonical_identity_key(executable_path)
        return self.load().get(key)

    def upsert(self, policy: BandwidthPolicy) -> BandwidthPolicy:
        policies = self.load()
        policies[canonical_identity_key(policy.executable_path)] = policy
        self.save(policies)
        return policy

    def remove(self, executable_path: str) -> bool:
        key = canonical_identity_key(executable_path)
        policies = self.load()
        if key not in policies:
            return False
        policies.pop(key)
        self.save(policies)
        return True

    def clear(self) -> None:
        self.save({})

    def all(self) -> List[BandwidthPolicy]:
        return list(self.load().values())
