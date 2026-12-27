"""What a ticket cost, who may read it, and whose slot it took.

Measured on the live loop on 2026-12-26: the conductor answered the autopilot 403, so nothing had been
refunded since 2026-09-11; a job left in "fixing" by a restart on 2026-08-30 had swallowed every canary
ticket since; two broken-on-purpose fixtures and two components nobody enabled for patches filled all
eight daily slots; and the alert for "the fixer refuses everything" stayed silent through two weeks of it.
The autopilot talks to the real conductor app here: each side alone looked correct the whole time.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from skopos.remediation import a2a_ingress
from skopos.remediation import autopilot as ap
from skopos.remediation.conductor import Conductor, RemediationConfig
from skopos.remediation.health import (
    FLAG_ALREADY_CORRECT, FLAG_BRANCH_VERIFIED, FLAG_FIXER_REFUSED, FLAG_OPERATOR_NEEDED, FLAG_OUT_OF_SCOPE, FLAG_PATCH_RECEIVED,
)
from skopos.remediation.jobs import Job, JobState

READER = "reader-token"
DAY = 86400


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv(ap.ENABLED_ENV, "1")
    for name in ("AUTOPILOT_POLICY", "AUTOPILOT_MAX_PER_DAY", "AUTOPILOT_MAX_PER_COMPONENT_PER_DAY",
                 "AUTOPILOT_MAX_PRACTICE_PER_DAY", "AUTOPILOT_COOLDOWN_S", "AUTOPILOT_STALE_AFTER_S",
                 "SKOPOS_OPERATOR_TOKEN", "SKOPOS_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SKOPOS_A2A_TOKEN", "peer-token")
    monkeypatch.setenv("SKOPOS_READER_TOKEN", READER)
    monkeypatch.setenv("AUTOPILOT_CONDUCTOR_TOKEN", READER)


@pytest.fixture
def conductor(tmp_path, monkeypatch):
    c = Conductor(RemediationConfig(data_dir=str(tmp_path / "rem"),
                                    conductor_key_path=str(tmp_path / "rem" / "key"), dry_run=True))
    client = TestClient(a2a_ingress.build_app(c))
    monkeypatch.setattr(ap.httpx, "get", lambda url, headers=None, timeout=None, **_kw: client.get(
        url.split("9402", 1)[1], headers=headers or {}))
    return c


def _pilot(tmp_path):
    return ap.Autopilot(conductor_url="http://conductor:9402", state_path=str(tmp_path / "sent.jsonl"))


def _put(conductor, *, finding_id="mom-1", component="code:scripts", state=JobState.ESCALATED, flags=(),
         attempts=1, note="cannot request a fix: no patch scope", at=None, result=None):
    job = Job(finding_id=finding_id, component=component, probe="p", severity="high", route="auto")
    job.transition(state, note)
    job.attempts, job.flags, job.result = attempts, list(flags), dict(result or {})
    if at is not None:
        job.updated_at = job.history[-1]["ts"] = ap._iso_utc(at)
    conductor.store.upsert(job)
    return job


def _sent(at, finding_id="mom-1", component="hub"):
    return {"at": at, "finding_id": finding_id, "component": component, "severity": "high", "dispatched": True}


def _finding(finding_id="mom-1", component="hub", now=None):
    return {"finding_id": finding_id, "target": component, "severity": "high", "seen_count": 9,
            "last_seen_at": ap._iso_utc((now or time.time()) - 30)}


def _ticket(finding_id="mom-1", component="oracle-family"):
    return {"finding_id": finding_id, "component": component, "probe": "p", "severity": "high"}


# ── the read ─────────────────────────────────────────────────────────────────
def test_the_autopilot_can_read_the_conductors_answer(tmp_path, conductor):
    _put(conductor)
    assert _pilot(tmp_path)._job_state("mom-1") == "escalated"
    assert _pilot(tmp_path)._job_moved_after("mom-1", time.time()) is True


def test_a_finding_the_conductor_never_heard_of_is_refunded(tmp_path, conductor):
    """It answers 200 `unknown_job`, not 404; that read as "cannot tell"."""
    now = time.time()
    out = _pilot(tmp_path).reconcile([_sent(now - 3600)], now=now)
    assert ap.Autopilot.effective(out) == []


def test_a_refused_read_refunds_nothing_and_says_so(tmp_path, conductor, monkeypatch, caplog):
    monkeypatch.setenv("AUTOPILOT_CONDUCTOR_TOKEN", "")
    now = time.time()
    history = [_sent(now - 3600), _sent(now - 3500, "mom-2")]
    assert _pilot(tmp_path).reconcile(history, now=now) == history
    said = [r for r in caplog.records if "refuses to show job state" in r.getMessage()]
    assert len(said) == 1 and "AUTOPILOT_CONDUCTOR_TOKEN" in said[0].getMessage()


def test_the_reader_token_only_reads(conductor):
    client = TestClient(a2a_ingress.build_app(conductor))
    assert client.get("/remediation/jobs", headers={"X-Skopos-Reader": READER}).status_code == 200
    assert client.get("/remediation/jobs", headers={"X-Skopos-Reader": "wrong"}).status_code == 403
    assert client.get("/remediation/jobs").status_code == 403
    for name in ("X-A2A-Token", "X-Skopos-Reader"):
        assert client.post("/a2a/tasks", json={"skill": "remediate", "input": {"ticket": _ticket()}},
                           headers={name: READER}).status_code == 403
    for name in ("X-Skopos-Operator", "X-Skopos-Reader"):
        assert client.post("/remediation/breaker/clear", headers={name: READER}).status_code in (403, 503)


# ── the refund, and the pause that keeps it from becoming a flood ────────────
def test_a_refusal_before_any_work_gives_the_slot_back_and_waits_a_day(tmp_path, conductor):
    now = time.time()
    _put(conductor, flags=[FLAG_OPERATOR_NEEDED, FLAG_OUT_OF_SCOPE], at=now - 3595)
    pilot = _pilot(tmp_path)
    journal = pilot.reconcile([_sent(now - 3600)], now=now)
    history = pilot.effective(journal)
    assert history == []

    def ask(at):
        return pilot.decide(_finding(now=at), history=history, now=at, parked=pilot.parked, journal=journal)
    held = ask(now)
    assert not held.dispatch and "waiting for a person" in held.reason and "no patch scope" in held.reason
    assert ask(now + DAY).dispatch


def test_a_refusal_after_a_patch_was_written_is_not_free(tmp_path, conductor):
    now = time.time()
    _put(conductor, flags=[FLAG_OPERATOR_NEEDED, FLAG_PATCH_RECEIVED], attempts=2, at=now - 3590)
    history = [_sent(now - 3600)]
    assert _pilot(tmp_path).reconcile(history, now=now) == history


def test_a_verified_branch_waits_for_review_without_a_ticket_every_pass(tmp_path, conductor):
    now = time.time()
    _put(conductor, state=JobState.DONE, flags=[FLAG_BRANCH_VERIFIED], at=now - 30 * DAY,
         result={"fix_branch": "momus/fix-mom-1-1"})
    pilot = _pilot(tmp_path)
    journal = pilot.reconcile([_sent(now - 3600)], now=now)
    held = pilot.decide(_finding(now=now), history=pilot.effective(journal), now=now, parked=pilot.parked,
                        journal=journal)
    assert not held.dispatch and "momus/fix-mom-1-1" in held.reason


def test_a_whole_pass_holds_a_parked_job_and_sends_a_real_finding(tmp_path, conductor, monkeypatch):
    now = time.time()
    _put(conductor, flags=[FLAG_OPERATOR_NEEDED], at=now - 3595)
    pilot, sent = _pilot(tmp_path), []
    (tmp_path / "sent.jsonl").write_text(json.dumps(_sent(now - 3600)) + "\n")
    monkeypatch.setenv("AUTOPILOT_POLICY", json.dumps({"hub": {"severities": ["high"], "min_sightings": 2}}))
    monkeypatch.setattr(pilot, "scan", lambda t: {})
    monkeypatch.setattr(pilot, "report_skopos_findings", lambda: [])
    monkeypatch.setattr(pilot, "findings", lambda limit=50: [_finding(), _finding("mom-new")])
    monkeypatch.setattr(pilot, "dispatch", lambda fid: sent.append(fid) or {"status": 200, "body": {}})
    for _ in range(3):
        pilot.tick()
    assert sent == ["mom-new"]


def test_a_ticket_that_never_takes_hold_is_not_sent_for_ever(tmp_path, conductor, monkeypatch):
    """The conductor never gets a job for it, so every one would be refunded and sent again."""
    clock, sent = [time.time()], []
    pilot = _pilot(tmp_path)
    monkeypatch.setattr(ap.time, "time", lambda: clock[0])
    monkeypatch.setattr(pilot, "scan", lambda t: {})
    monkeypatch.setattr(pilot, "report_skopos_findings", lambda: [])
    monkeypatch.setattr(pilot, "findings", lambda limit=50: [_finding(now=clock[0])])
    monkeypatch.setattr(pilot, "dispatch", lambda fid: sent.append(fid) or {"status": 200, "body": {}})
    for _ in range(24 * 4 - 1):
        pilot.tick()
        clock[0] += 900
    assert 3 <= len(sent) <= 4


# ── practice targets have a cap of their own ─────────────────────────────────
def test_drills_do_not_take_the_slots_of_real_findings(tmp_path):
    now = time.time()
    drills = [_sent(now - 100, f"d-{i}", c) for i, c in enumerate(["canary", "praxis"] * 4)]
    assert _pilot(tmp_path).decide(_finding(now=now), history=drills, now=now).dispatch


def test_real_findings_do_not_take_the_slots_of_drills(tmp_path):
    now = time.time()
    real = [_sent(now - 100, f"r-{i}", "gaia") for i in range(4)]
    pilot = _pilot(tmp_path)
    assert pilot.decide(_finding(component="praxis", now=now), history=real, now=now).dispatch
    assert not pilot.decide(_finding(now=now), history=real, now=now).dispatch


def test_drills_are_capped_together(tmp_path):
    now = time.time()
    drills = [_sent(now - 100, "a", "canary"), _sent(now - 100, "b", "canary"), _sent(now - 100, "c", "praxis")]
    d = _pilot(tmp_path).decide(_finding(component="praxis", now=now), history=drills, now=now)
    assert not d.dispatch and "practice targets" in d.reason


# ── a job whose process is gone ──────────────────────────────────────────────
@pytest.mark.parametrize("state", [JobState.FIXING, JobState.PUSHING, JobState.BUILDING, JobState.RETESTING,
                                   JobState.DEPLOYING, JobState.VERIFYING])
def test_a_run_cut_off_by_a_restart_is_picked_up_again(tmp_path, conductor, monkeypatch, state):
    _put(conductor, component="oracle-family", state=state, attempts=3, note="was working")
    restarted = Conductor(conductor.cfg)

    async def fixed(finding_id, **_):
        return {"finding_id": finding_id, "fixed": True, "outcome": "fixed", "signature": {}}
    monkeypatch.setattr(restarted.momus, "retest", fixed)
    job = asyncio.run(restarted.handle_ticket(_ticket()))
    assert job.state == JobState.DONE.value and job.attempts == 1
    assert any(f"left it in '{state.value}' was cut off" in h["note"] for h in job.history)


def test_a_second_ticket_does_not_start_a_second_run(conductor, monkeypatch):
    asked = []

    async def slow_fix(ticket, **_):
        asked.append(ticket["finding_id"])
        await asyncio.sleep(0.05)
        return {"ok": False, "config_error": True, "error": "no"}
    monkeypatch.setattr(conductor.factory, "request_fix", slow_fix)

    async def both():
        await asyncio.gather(*(conductor.handle_ticket(_ticket()) for _ in range(3)))
    asyncio.run(both())
    assert asked == ["mom-1"] and conductor._running == set()


# ── the alert ────────────────────────────────────────────────────────────────
def _refuse(conductor, monkeypatch, **answer):
    async def refuse(ticket, **_):
        return {"ok": False, "config_error": True, "error": "no", **answer}
    monkeypatch.setattr(conductor.factory, "request_fix", refuse)
    return asyncio.run(conductor.handle_ticket(_ticket()))


def test_a_patch_from_the_autumn_does_not_silence_the_alert(conductor, monkeypatch):
    job = _put(conductor, component="oracle-family", state=JobState.FAILED, flags=[FLAG_PATCH_RECEIVED])
    job.history = [{"ts": ap._iso_utc(time.time() - 14 * DAY), "state": "pushing", "note": "n"}]
    conductor.store.upsert(job)
    _refuse(conductor, monkeypatch)
    snap = conductor.health.snapshot()
    assert snap["fixer"] == {"refused_jobs": 1, "patched_jobs": 0}
    assert snap["needs_attention"]["fixer_refuses_everything"] == 1


def test_a_patch_from_today_still_counts(conductor, monkeypatch):
    _put(conductor, component="oracle-family", state=JobState.FAILED, flags=[FLAG_PATCH_RECEIVED],
         result={"last_patch_at": ap._iso_utc(time.time() - 7200)})
    _refuse(conductor, monkeypatch)
    assert conductor.health.snapshot()["fixer"]["patched_jobs"] == 1


def test_a_component_nobody_enabled_is_not_a_broken_fixer(conductor, monkeypatch):
    job = _refuse(conductor, monkeypatch, code="no_scope")
    assert FLAG_OUT_OF_SCOPE in job.flags and FLAG_OPERATOR_NEEDED in job.flags
    assert FLAG_FIXER_REFUSED not in job.flags
    assert conductor.health.snapshot()["fixer"]["refused_jobs"] == 0


def test_the_next_run_starts_without_the_last_ones_refusal(conductor, monkeypatch):
    _refuse(conductor, monkeypatch, code="no_scope")

    async def fix(ticket, **_):
        return {"ok": True, "patch": {"summary": "s", "image": "i"}}

    async def fixed(finding_id, **_):
        return {"finding_id": finding_id, "fixed": True, "outcome": "fixed", "signature": {}}
    monkeypatch.setattr(conductor.factory, "request_fix", fix)
    monkeypatch.setattr(conductor.momus, "retest", fixed)
    job = asyncio.run(conductor.handle_ticket(_ticket()))
    assert job.state == JobState.DONE.value
    assert not {FLAG_OPERATOR_NEEDED, FLAG_OUT_OF_SCOPE} & set(job.flags)
    assert job.result["last_patch_at"]


# ── "the source is already right" ─────────────────────────────────────────────
def test_already_right_goes_to_a_person_after_one_question(conductor, monkeypatch):
    asked = []

    async def answer(ticket, **_):
        asked.append(1)
        return {"ok": False, "config_error": False, "code": "already_correct", "error": "a.py already does it"}
    monkeypatch.setattr(conductor.factory, "request_fix", answer)
    monkeypatch.setattr(conductor, "_push_and_build", lambda *_a: pytest.fail("there is nothing to build"))
    job = asyncio.run(conductor.handle_ticket(_ticket()))
    assert len(asked) == 1 and job.state == JobState.ESCALATED.value       # not DONE: the bug still runs
    assert FLAG_ALREADY_CORRECT in job.flags
    assert not {FLAG_FIXER_REFUSED, FLAG_PATCH_RECEIVED, FLAG_OPERATOR_NEEDED} & set(job.flags)
    assert "a.py already does it" in job.history[-1]["note"] and "needs a rollout" in job.history[-1]["note"]
    assert conductor.health.snapshot()["needs_attention"]["fixer_refuses_everything"] == 0


def test_already_right_does_not_count_as_a_failed_repair(conductor):
    for n in range(4):
        _put(conductor, finding_id=f"mom-{n}", component="hub", flags=[FLAG_ALREADY_CORRECT])
    assert conductor.health.consecutive_failures("hub") == 0
    _put(conductor, finding_id="mom-9", component="hub", state=JobState.FAILED)
    assert conductor.health.consecutive_failures("hub") == 1


def test_already_right_is_asked_again_once_a_day_and_was_paid_for(tmp_path, conductor):
    now = time.time()
    _put(conductor, flags=[FLAG_ALREADY_CORRECT], at=now - 7 * 3600, note="nothing to patch: a.py already does it")
    pilot, sent = _pilot(tmp_path), [_sent(now - 7 * 3600)]
    assert pilot.reconcile(sent, now=now) == sent                          # a model answered: no refund
    held = pilot.decide(_finding(now=now), history=sent, now=now, job_state=pilot._job_state, parked=pilot.parked)
    assert not held.dispatch and "nothing to patch" in held.reason
    old = [_sent(now - DAY - 60)]
    assert pilot.decide(_finding(now=now), history=old, now=now, job_state=pilot._job_state,
                        parked=pilot.parked).dispatch


def test_the_next_run_forgets_that_answer(conductor, monkeypatch):
    _refuse(conductor, monkeypatch, code="already_correct", config_error=False)
    assert FLAG_ALREADY_CORRECT not in _refuse(conductor, monkeypatch, code="no_scope").flags


# ── the canary stays broken ──────────────────────────────────────────────────
@pytest.mark.parametrize("component, merged", [("canary", False), ("momus-canary", False), ("hub", True)])
def test_a_canary_branch_is_never_merged(tmp_path, monkeypatch, component, merged):
    from skopos.remediation.git_push import PushResult
    c = Conductor(RemediationConfig(data_dir=str(tmp_path / "r"), conductor_key_path=str(tmp_path / "r" / "k"),
                                    dry_run=False))
    asked = []
    monkeypatch.setattr(c.git, "merge_to_main", lambda **kw: asked.append(kw["branch"]) or PushResult(True))
    job = Job(finding_id="mom-1", component=component, probe="p", severity="high", route="auto")
    job.transition(JobState.DONE, "fixed, deployed and verified in place")
    job.result = {"fix_branch": "momus/fix-mom-1-1"}
    asyncio.run(c._merge_if_enabled(job))
    assert bool(asked) is merged
