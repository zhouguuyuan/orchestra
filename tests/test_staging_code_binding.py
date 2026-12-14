"""Release evidence binds executed first-party code; run temporary script copies only."""
import pytest

from test_staging_promote import promote, refresh_code_receipts, stage_code_sha
from test_staging_promote import staging as staging  # noqa: F401


@pytest.mark.parametrize("changed", [
    "package", "channel_page", "stage_python", "stage_shell", "release_script", "entrypoint",
    "linked_helper", "removed_helper", "added_helper",
])
def test_changed_release_code_rejects_old_receipts(staging, changed):
    script, results, live, gw, _ = staging
    root = script.parent.parent
    helper = script.parent / "synthetic_helper.py"
    helper.write_text("# synthetic, never executed\n")
    shell = script.parent / "synthetic_helper.sh"
    shell.write_text("# synthetic shell, never executed\n")
    target = root / "synthetic_target.py"
    target.write_text("# synthetic linked code\n")
    (script.parent / "linked_helper.py").symlink_to(target)
    page = root / "orchestra" / "web" / "channels.html"
    page.parent.mkdir()
    page.write_text('<!doctype html><title>Original channel page</title>')
    before_hash = refresh_code_receipts(staging)
    if changed == "channel_page":
        page.write_text('<!doctype html><title>Modified channel page</title>')
    elif changed == "package":
        (root / "orchestra" / "stub.py").write_text("# changed\n")
    elif changed == "stage_python":
        helper.write_text("# changed\n")
    elif changed == "stage_shell":
        shell.write_text("# changed\n")
    elif changed == "release_script":
        script.write_text(script.read_text() + "\n# changed release script\n")
    elif changed == "entrypoint":
        gw.write_text("#!/bin/sh\n# changed\nexit 0\n")
    elif changed == "linked_helper":
        target.write_text("# changed linked code\n")
    elif changed == "removed_helper":
        helper.unlink()
    else:
        (script.parent / "new_helper.py").write_text("# added\n")
    result = promote(staging, "--approved-degraded")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "old code" in result.stderr
    assert live.read_text() == "original\n"
    assert not list(results.glob("promotion-*.txt"))
    assert stage_code_sha(script) != before_hash


def test_results_runtime_data_and_test_files_do_not_change_runtime_fingerprint(staging):
    script, results, live, _, _ = staging
    root = script.parent.parent
    before = stage_code_sha(script)
    (results / "synthetic-result.py").write_text("not source code\n")
    (script.parent / "runtime.json").write_text('{"synthetic": true}\n')
    (script.parent / "ledger.db").write_bytes(b"synthetic-not-a-real-ledger")
    tests = root / "tests"
    tests.mkdir()
    (tests / "synthetic_test.py").write_text("# not runtime code\n")
    assert stage_code_sha(script) == before
    result = promote(staging, "--approved-degraded")
    assert result.returncode == 0, result.stdout + result.stderr
    assert live.read_text() == "candidate\n"


def test_fingerprint_is_stable_and_binds_unusual_helper_names(staging):
    script = staging[0]
    helper = script.parent / "synthetic helper\nname.py"
    helper.write_text("# synthetic\n")
    before = stage_code_sha(script)
    assert stage_code_sha(script) == before
    helper.rename(helper.with_name("renamed helper.py"))
    assert stage_code_sha(script) != before


def test_hash_command_failure_cannot_reuse_plausible_output(staging):
    script = staging[0]
    binary = script.parent.parent / "bin" / "sha256sum"
    binary.write_text('#!/bin/sh\n/usr/bin/sha256sum "$@"\nexit 9\n')
    binary.chmod(0o700)
    result = promote(staging, "--approved-degraded")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "fingerprint failed" in result.stderr
    assert staging[2].read_text() == "original\n"
