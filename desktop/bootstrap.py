from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import MutableMapping

from desktop.inventory import InventoryError, inspect_installation, legacy_data_dir, preferred_windows_data_dir


_LOOPBACK_PROXY_BYPASS = ("127.0.0.1", "localhost", "::1")


def ensure_loopback_proxy_bypass(environ: MutableMapping[str, str] | None = None) -> str:
    """Keep HomeServer's loopback traffic out of ambient HTTP/WebSocket proxies."""
    env = environ if environ is not None else os.environ
    values: list[str] = []
    seen: set[str] = set()

    for key in ("NO_PROXY", "no_proxy"):
        for raw in str(env.get(key) or "").split(","):
            value = raw.strip()
            normalized = value.lower()
            if value and normalized not in seen:
                values.append(value)
                seen.add(normalized)

    for value in _LOOPBACK_PROXY_BYPASS:
        normalized = value.lower()
        if normalized not in seen:
            values.append(value)
            seen.add(normalized)

    merged = ",".join(values)
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    return merged


def prepare_data_directory(
    *,
    platform_name: str | None = None,
    home: str | Path | None = None,
    local_app_data: str | Path | None = None,
    environ: MutableMapping[str, str] | None = None,
    allow_new: bool = True,
) -> dict:
    """Choose exactly one root before importing HomeServer. Never migrate it."""
    env = environ if environ is not None else os.environ
    report = inspect_installation(platform_name=platform_name, home=home, local_app_data=local_app_data,
                                  environ=env, details=False)
    if report["blockers"]:
        raise InventoryError(" ".join(report["blockers"]))
    chosen = Path(report["data_dir"])
    row = next(r for r in report["roots"] if Path(r["path"]) == chosen)
    if report["decision"] == "initialize":
        if not allow_new:
            raise InventoryError("Restart cannot create a new installation. Verify the original data location.")
        if row["state"] == "missing":
            chosen.mkdir(parents=True, mode=0o700, exist_ok=False)
    info = chosen.stat()
    if info.st_dev != row["volume"] or info.st_ino != row.get("directory_id", info.st_ino):
        raise InventoryError("The selected installation changed during inspection.")
    env["HOMESERVER_DATA_DIR"] = str(chosen)
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "mode": report["mode"],
        "data_dir": str(chosen),
        "volume": info.st_dev,
        "directory_id": info.st_ino,
        "pin": report["pin"],
        "migration": "not_applicable",
        "warning": None,
    }


def confirm_data_directory(state: dict) -> None:
    """Recheck the selected root under the instance lock, then pin it externally."""
    root = Path(state["data_dir"])
    info = root.stat()
    if (info.st_dev, info.st_ino) != (state["volume"], state["directory_id"]):
        raise InventoryError("The data location changed while waiting for exclusive access.")
    identity = {"path": str(root), "volume": info.st_dev, "directory_id": info.st_ino}
    pin = Path(state["pin"])
    pin.parent.mkdir(parents=True, exist_ok=True)
    try:
        with pin.open("x", encoding="utf-8") as stream:
            json.dump(identity, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if json.loads(pin.read_text(encoding="utf-8")) != identity:
            raise InventoryError("The active installation no longer matches the saved location.")


def record_started(state: dict) -> None:
    """Only publish normal startup diagnostics after a successful restore decision."""
    runtime_dir = Path(state["data_dir"]) / "runtime"
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        target = runtime_dir / "bootstrap-state.json"
        with tempfile.NamedTemporaryFile(mode="w", dir=runtime_dir, delete=False, encoding="utf-8") as stream:
            json.dump({k: v for k, v in state.items() if k != "pin"}, stream, indent=2)
        os.replace(stream.name, target)
    except OSError:
        # This diagnostic is not the installation identity or commit record.
        pass
