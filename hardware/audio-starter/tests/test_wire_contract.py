#!/usr/bin/env python3
"""Run the actual C controller tests and validate its wire output with the host.

Requires a native C compiler, Bash, and IDF_PATH's pinned cJSON checkout.
No serial port is opened and no physical operation is performed.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys


def main() -> int:
    test_dir = Path(__file__).resolve().parent
    repository = test_dir.parents[2]
    spec = importlib.util.spec_from_file_location(
        "bench_protocol", repository / "tools" / "audio-starter" / "bench_protocol.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to locate the host protocol implementation")
    protocol = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = protocol
    spec.loader.exec_module(protocol)

    result = subprocess.run(
        ["bash", str(test_dir / "run_native.sh"), "--emit-wire"],
        cwd=repository,
        capture_output=True,
        check=False,
    )
    sys.stderr.buffer.write(result.stderr)
    if result.returncode:
        return result.returncode
    lines = result.stdout.splitlines()
    if not lines:
        raise AssertionError("The firmware controller emitted no protocol evidence")
    observed_events: set[str] = set()
    response_count = 0
    for number, line in enumerate(lines, 1):
        if not line or len(line) > protocol.MAX_REPLY_BYTES:
            raise AssertionError(f"Firmware envelope {number} exceeded framing bounds")
        try:
            message = protocol.validate_message(protocol.strict_json(line))
        except Exception as exc:
            raise AssertionError(f"Firmware envelope {number} failed the host contract: {exc}") from exc
        if message["type"] == "event":
            observed_events.add(message["event"])
        else:
            response_count += 1
    expected_events = {"started", "completed", "stopped", "cancelled", "error"}
    if observed_events != expected_events or response_count == 0:
        raise AssertionError("Wire evidence omitted a required response/event scenario")
    print(f"Host/firmware contract: {len(lines)} C-generated envelopes passed strict host validation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
