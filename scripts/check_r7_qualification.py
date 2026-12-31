"""Independent exits for Phase 6 rehearsals. No test can authorize a release."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "restore_limits_r7.py", "clean_recovery_r7.py", "recovery_observer_r7.py",
    "reader_corpus_r7.py", "owned_music_limits_r7.py", "workspace_sync_v1.py",
    "participant_memory_sync.py", "participants-section5.mjs", "voice_speaker_context.py",
    "local_voice_v041.py", "voice_profile_execution_v235.py",
)


def main():
    suites = list(SUITES)
    # The separate HTTP acceptance requires a specific Cloud checkout and
    # PHP runtime. Never infer a counterpart from main or a sibling folder.
    if os.environ.get("VP3_CLOUD_SOURCE"):
        suites.append("workspace_sync_http.py")
    else:
        print("R7 separate HTTP test pending: no pinned VP3_CLOUD_SOURCE", flush=True)
    results = []
    for test in suites:
        with tempfile.TemporaryDirectory(prefix="r7-qualification-") as profile:
            env = dict(os.environ, HOME=profile, LOCALAPPDATA=profile, USERPROFILE=profile,
                       HOMESERVER_DATA_DIR=str(Path(profile)/"isolated"), PYTHONIOENCODING="utf-8")
            env.pop("R7_OBSERVER_OUTPUT", None)
            env.pop("PYTHONOPTIMIZE", None)
            command = [sys.executable, "-B"] if test.endswith(".py") else ["node"]
            started = time.monotonic()
            print("Starting", test, flush=True)
            try:
                child = subprocess.run(command + [str(ROOT/"tests"/test)], cwd=ROOT,
                                       env=env, timeout=420)
                status = child.returncode
            except subprocess.TimeoutExpired:
                status = "timeout"
            except OSError:
                status = "launch_failed"
            result = dict(test=test, exit=status, elapsed_ms=round(1000*(time.monotonic()-started)),
                          physical=False, passed=status == 0)
            results.append(result)
            print("R7 result", json.dumps(result), flush=True)
    failed = [item["test"] for item in results if not item["passed"]]
    print("R7 qualification", len(results)-len(failed), "/", len(results), "failures", failed)
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
