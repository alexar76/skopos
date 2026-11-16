"""Code findings (MOMUS's `code` target): fix -> branch -> MOMUS gates the branch -> DONE, nothing built or deployed.

A source finding has no container to rebuild. The loop's artifact is the branch, the gate is MOMUS re-running the
finding's rule on that branch, and a person merges it. Three things must hold: no build/deploy/merge is attempted,
a duplicate ticket while main still has the bug does not push a new branch per scan, and the security core still
goes to a human."""

from __future__ import annotations

import json

import pytest

from oracle_core.signing import Signer

from skopos.remediation.conductor import Conductor, RemediationConfig, is_code_component
from skopos.remediation.git_push import PushResult
from skopos.remediation.health import FLAG_BRANCH_VERIFIED, FLAG_DEPLOYED
from skopos.remediation.jobs import JobState

TICKET = {"finding_id": "mom-code-1", "component": "code:ai-service-mesh", "target": "aicom-code",
          "probe": "code.vulnetix_classes", "severity": "medium", "route": "auto",
          "reproducer": "python3 scripts/vulnetix_class_scan.py ai-service-mesh/backend/x.py"}


def _verdict(signer: Signer, finding_id: str, fixed: bool) -> dict:
    v = {"finding_id": finding_id, "target": "aicom-code-candidate", "probe": "code.vulnetix_classes",
         "fixed": fixed, "outcome": "no_finding" if fixed else "finding", "detail": "d", "gated": "candidate",
         "checked_at": "2026-11-16T00:00:00Z", "verifier_pubkey": signer.public_key_b64,
         "artifact_digest": "c" * 40}
    v["signature"] = signer.sign_payload(json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    return v


@pytest.fixture()
def wired(tmp_path, monkeypatch):
    cfg = RemediationConfig(data_dir=str(tmp_path / "rem"), conductor_key_path=str(tmp_path / "rem" / "c.key"),
                            dry_run=False, max_attempts=2)
    conductor = Conductor(cfg)
    momus = Signer(str(tmp_path / "momus.key"))
    calls = {"fix": 0, "push": [], "retest": [], "build": 0, "merge": 0, "provenance": 0}
    state = {"fixed": [True]}

    monkeypatch.setattr(conductor, "_verify_ticket", lambda t: (True, "test"))

    async def request_fix(ticket, **_):
        calls["fix"] += 1
        return {"ok": True, "patch": {"diff": "--- a\n+++ b\n", "summary": "check the peer first"}}

    def push_patch(*, attempt, finding_id, component, diff, summary):
        branch = f"momus/fix-{finding_id}-{attempt}"
        calls["push"].append((branch, component))
        return PushResult(True, branch=branch, commit_sha="c" * 40)

    async def retest(finding_id, candidate=False):
        calls["retest"].append(candidate)
        fixed = state["fixed"].pop(0) if state["fixed"] else True
        return _verdict(momus, finding_id, fixed)

    async def no_build(*a, **k):
        calls["build"] += 1
        raise AssertionError("a code fix must not be built")

    def merge(**k):
        calls["merge"] += 1
        raise AssertionError("a code fix must not be merged by the loop")

    def provenance(**k):
        calls["provenance"] += 1
        return PushResult(True, branch="x", commit_sha="d" * 40)

    monkeypatch.setattr(conductor.factory, "request_fix", request_fix)
    monkeypatch.setattr(conductor.git, "push_patch", push_patch)
    monkeypatch.setattr(conductor.git, "merge_to_main", merge, raising=False)
    monkeypatch.setattr(conductor.git, "push_provenance", provenance, raising=False)
    monkeypatch.setattr(conductor.momus, "retest", retest)
    monkeypatch.setattr(conductor, "_build", no_build)
    return conductor, calls, state


def test_a_code_component_is_recognised():
    assert is_code_component("code:ai-service-mesh") and not is_code_component("oracle-family")


@pytest.mark.asyncio
async def test_a_verified_code_fix_ends_done_on_its_branch_without_build_deploy_or_merge(wired):
    conductor, calls, _ = wired
    job = await conductor.handle_ticket(dict(TICKET))
    assert job.state == JobState.DONE.value, job.history[-3:] if hasattr(job, "history") else job
    assert FLAG_BRANCH_VERIFIED in job.flags and FLAG_DEPLOYED not in job.flags
    assert calls["push"] == [("momus/fix-mom-code-1-1", "code:ai-service-mesh")]
    assert calls["retest"] == [True]            # the candidate = the fix branch
    assert calls["build"] == 0 and calls["merge"] == 0
    assert job.result["fix_branch"] == "momus/fix-mom-code-1-1"


@pytest.mark.asyncio
async def test_a_branch_that_still_reproduces_is_told_why_and_retried(wired):
    conductor, calls, state = wired
    state["fixed"] = [False, True]
    job = await conductor.handle_ticket(dict(TICKET))
    assert job.state == JobState.DONE.value and calls["fix"] == 2 and len(calls["push"]) == 2


@pytest.mark.asyncio
async def test_a_duplicate_ticket_while_main_still_has_the_bug_does_not_push_again(wired):
    conductor, calls, _ = wired
    await conductor.handle_ticket(dict(TICKET))
    again = await conductor.handle_ticket({**TICKET, "last_seen_at": "2099-01-01T00:00:00Z"})
    assert again.state == JobState.DONE.value and len(calls["push"]) == 1 and calls["fix"] == 1


@pytest.mark.asyncio
async def test_a_code_finding_in_the_security_core_goes_to_a_human(wired):
    conductor, calls, _ = wired
    job = await conductor.handle_ticket({**TICKET, "finding_id": "mom-code-2", "component": "code:skopos"})
    assert job.state == JobState.ESCALATED.value and calls["fix"] == 0 and not calls["push"]


@pytest.mark.asyncio
async def test_a_verified_branch_the_current_gate_rejects_is_reopened(wired):
    """The verdict on a waiting branch is re-asked of the current gate when a ticket arrives."""
    conductor, calls, state = wired
    await conductor.handle_ticket(dict(TICKET))                     # verified on branch -1
    state["fixed"] = [False, True]                                  # the stricter gate rejects it, then a new fix passes
    job = await conductor.handle_ticket(dict(TICKET))
    assert job.state == JobState.DONE.value and FLAG_BRANCH_VERIFIED in job.flags
    assert len(calls["push"]) == 2                                  # a second branch, not a re-used one
    assert calls["retest"] == [True, True, True]                    # gate, recheck, gate


@pytest.mark.asyncio
async def test_a_verified_branch_the_gate_still_accepts_is_left_alone(wired):
    conductor, calls, _ = wired
    await conductor.handle_ticket(dict(TICKET))
    await conductor.handle_ticket(dict(TICKET))
    assert len(calls["push"]) == 1 and calls["retest"] == [True, True]
