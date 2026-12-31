"""Bounded official build metadata for the existing authenticated Cloud pairing.

A paired report identifies the reporting binary; it is not remote attestation,
installer signature verification or a runtime-health certificate.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from .runtime_build import runtime_build_id


def contract(raw: Any, product: str | None = None) -> dict[str, Any]:
    keys = {"contract", "product", "provides", "peer", "requires"}
    if (not isinstance(raw, dict) or set(raw) != keys
            or raw["contract"] != "vp3.linked-release.v1"
            or raw["product"] not in {"cloud", "homeserver"}
            or product is not None and raw["product"] != product
            or raw["peer"] != ("homeserver" if raw["product"] == "cloud" else "cloud")):
        raise ValueError("Invalid linked-release product contract")
    out = dict(raw)
    for field in ("provides", "requires"):
        values = raw[field]
        if not isinstance(values, dict) or not 1 <= len(values) <= 8:
            raise ValueError("Explicit bounded protocol declarations are required")
        for key, value in values.items():
            if not isinstance(key, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key) is None:
                raise ValueError("Invalid protocol name")
            if field == "provides":
                if type(value) is not int or not 1 <= value <= 1_000_000:
                    raise ValueError("Invalid provided protocol version")
            elif (not isinstance(value, dict) or set(value) != {"min", "max"}
                    or type(value["min"]) is not int or type(value["max"]) is not int
                    or not 1 <= value["min"] <= value["max"] <= 1_000_000):
                raise ValueError("Invalid peer protocol range")
        out[field] = {name: values[name] for name in sorted(values)}
    return out


def policy_digest(raw: Any) -> str:
    return hashlib.sha256(json.dumps(contract(raw), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def compatibility(cloud: Any, homeserver: Any) -> dict[str, Any]:
    if cloud is None or homeserver is None:
        return {"state": "unverified", "compatible": False, "reasons": ["contract_missing"]}
    try:
        cloud, homeserver = contract(cloud, "cloud"), contract(homeserver, "homeserver")
    except (ValueError, TypeError):
        return {"state": "unverified", "compatible": False, "reasons": ["contract_invalid"]}
    issues = []
    for client, server in ((cloud, homeserver), (homeserver, cloud)):
        for name, bounds in client["requires"].items():
            provided = server["provides"].get(name)
            reason = ("missing" if provided is None else
                      "unsupported" if not bounds["min"] <= provided <= bounds["max"] else "")
            if reason:
                issues.append(f"{client['product']}:{name}:{reason}")
    return {"state": "incompatible" if issues else "declared_compatible",
            "compatible": not issues, "reasons": issues, "runtime_health_verified": False}


def schema_version() -> int | None:
    """Read migration state without creating a database or running a migration."""
    try:
        from ..config import settings
        path = Path(settings.db_path).resolve()
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as connection:
            row = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0]) if row and type(row[0]) is int and 0 < row[0] <= 1_000_000 else None
    except Exception:
        return None


def report() -> dict[str, Any]:
    """No Git access, network, private paths, account identifiers or environment secrets."""
    try:
        root = Path(__file__).resolve().parents[2]
        policy_path, identity_path = root / "VP3_LINKED_RELEASE.json", root / "VP3_RELEASE_IDENTITY.json"
        if (policy_path.is_symlink() or identity_path.is_symlink()
                or policy_path.stat().st_size > 8192 or identity_path.stat().st_size > 8192):
            raise ValueError("Unsupported identity file")
        policy_raw = policy_path.read_bytes()
        policy = contract(json.loads(policy_raw), "homeserver")
        identity = json.loads(identity_path.read_bytes())
        if (not isinstance(identity, dict)
                or set(identity) != {"contract", "product", "commit", "tree_sha", "policy_sha256"}
                or identity["contract"] != "vp3.release.identity.v1"
                or identity["product"] != "homeserver"
                or any(not isinstance(identity.get(k), str) or re.fullmatch(r"[a-f0-9]{40}", identity[k]) is None for k in ("commit", "tree_sha"))
                or identity["policy_sha256"] != policy_digest(policy)):
            raise ValueError("Unbound identity")
        frozen = bool(getattr(sys, "frozen", False))
        return {"state": "reported" if frozen else "development_build", "identity": identity,
                "protocols": policy, "mode": "frozen" if frozen else "source",
                "running_build_sha256": runtime_build_id(), "schema_version": schema_version(), "provenance": "paired_device_report",
                "signature_verified": False, "runtime_health_verified": False}
    except Exception:
        # Optional identity failure must never interrupt pairing or normal heartbeats.
        return {"state": "unverified", "reason": "build_identity_unavailable",
                "provenance": "paired_device_report", "signature_verified": False,
                "runtime_health_verified": False}
