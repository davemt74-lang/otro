"""CI-G1: guard staged verification against weakening final release gates."""
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
BROAD = {
    "homeserver-pr-core.yml": "core",
    "homeserver-v24-release.yml": "acceptance",
    "homeserver-v24-data-continuity.yml": "federation",
    "homeserver-apps-v100.yml": "apps-foundation",
    "native-workspaces.yml": "acceptance",
}
for filename, job in BROAD.items():
    source = (WORKFLOWS / filename).read_text(encoding="utf-8")
    assert "pull_request:" in source, filename
    assert "types: [opened, reopened, synchronize, ready_for_review]" in source, filename
    assert f"  {job}:\n" in source, filename
    assert "if: ${{ github.event_name != 'pull_request' || github.event.pull_request.draft == false }}" in source, filename
    assert "cancel-in-progress: false" not in source or filename != "homeserver-pr-core.yml", filename
for filename in ("homeserver-v24-release.yml", "homeserver-v24-data-continuity.yml"):
    source = (WORKFLOWS / filename).read_text(encoding="utf-8")
    assert "  push:\n    branches:\n      - main" in source, filename
    assert "  workflow_dispatch:" in source, filename
ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
assert "branches: [main]" in ci
# Superseded PR candidates cancel; merged-main certification is never cancelled.
assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in ci
assert "HomeServer-Windows" in ci
assert "!cancelled() && needs.certified-build.result != 'failure'" in ci, 'Superseded Windows jobs must remain cancellable'
for test in ('vrss_v1.py','vrss_v1_hosting.py','vrss_v2b.py','vrss_v2c.py','vrss_v2c_tls.py','vrss_v2d.py','vrss_v2d_tls.py','vrss_shutdown.py','vrss_v2e.py','vrss_v2e_tls.py','vrss_v2f.py','vrss_v2f_tls.py','vrss_v2g.py'):
    assert ('python tests/'+test+'\n          if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }') in ci, 'Windows must propagate each VRSS test failure'

assert "Verify binaries, browser certification and source provenance" in ci
for linked in ('linked_release_v1.py', 'linked_release_producer_v1.py', 'linked_release_bridge_v1.py'):
    assert 'python tests/'+linked in ci and 'python tests/'+linked in (WORKFLOWS / 'homeserver-v24-release.yml').read_text(), 'Linked-release acceptance remains mandatory'
assert "$env:HOMESERVER_LINKED_PACKAGED_REQUIRED = '1'" in ci
assert '$result.linked_initial_verified -ne $true -or $result.linked_restarted_verified -ne $true' in ci, 'Actual frozen identity must qualify before and after restart'
assert 'scripts/prepare_linked_release_v1.py' in ci and 'scripts/linked_release_evidence_v1.py' in ci
stonefellow = (WORKFLOWS / "stonefellow-native-84b7.yml").read_text(encoding="utf-8")
assert "pull_request:" in stonefellow and "push:" in stonefellow
assert "stonefellow_native_84b7.py" in stonefellow and "windows-latest" in stonefellow
mission = (WORKFLOWS / "agent-mission-tools-a5c.yml").read_text(encoding="utf-8")
assert "      - 'app/**'" not in mission
assert "app/services/agent_mission*.py" in mission
legacy = (WORKFLOWS / "homeserver-v23-release.yml").read_text(encoding="utf-8")
assert "app/services/local_voice.py" in legacy and "installer/**" in legacy
assert "  workflow_dispatch:" in legacy

# The PR Core smoke must stay available on every draft/non-draft PR.
core = (WORKFLOWS / "homeserver-pr-core.yml").read_text(encoding="utf-8")
assert "  smoke:\n    if: github.event_name == 'pull_request'" in core
assert "scripts/ci_pr_smoke.py" in core
assert "fetch-depth: 0" in core
import importlib.util
from unittest.mock import patch
spec = importlib.util.spec_from_file_location("ci_pr_smoke", ROOT / "scripts/ci_pr_smoke.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
with patch("pathlib.Path.is_file", return_value=True):
    smoke = module.checks(["file.py", "file.js", "file.mjs", "data.json", "README.md"])
assert len(smoke) == 4, smoke
assert any(cmd[-1] == "file.py" for cmd in smoke)
assert any(cmd[:2] == ["node", "--check"] for cmd in smoke)
for unsafe in ("../secret.py", "/tmp/evil.js"):
    try:
        module.checks([unsafe])
    except ValueError:
        pass
    else:
        raise AssertionError("CI smoke did not reject path traversal: " + unsafe)
try:
    module.diff_files("wrong-revision")
except ValueError:
    pass
else:
    raise AssertionError("Missing PR base must fail closed")
print("CI-G1: staged PR gates, focused triggers and complete main certification verified")
