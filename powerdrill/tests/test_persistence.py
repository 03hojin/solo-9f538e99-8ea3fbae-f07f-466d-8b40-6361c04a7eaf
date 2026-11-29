"""Restart / interruption-drill tests for the duty-desk controller.

These tests reproduce "值班台进程单独重启" without killing the pytest process:

* a real PDU simulator runs in a background thread and is *never* restarted
  between controller "restarts", so its memory (the authoritative breaker
  state) survives exactly as in production;
* the hard-exit seam ``Drill._crash_exit`` is redirected to raise
  ``InterruptExit`` (production uses ``os._exit``);
* a "restarted" controller is a brand-new ``Drill`` pointed at the same
  on-disk state file and the same simulator URL -- it restores its round from
  disk and reconciles it over HTTP, exactly like a gunicorn worker respawn.
"""

from __future__ import annotations

import pytest

from powerdrill.drill import (
    INTERRUPT_AFTER_CLOSE,
    INTERRUPT_BEFORE_CLOSE,
    InterruptExit,
    ROUND_DETACHED,
    ROUND_LIVE,
    ROUND_UNKNOWN,
    SimulatorClient,
)
from powerdrill.drill import Drill
from powerdrill.engine import HostSpec, PENDING, STARTING
from powerdrill.persistence import StateStore
from powerdrill.tests.test_drill import HOSTS, configure, sim_server


@pytest.fixture()
def state_path(tmp_path):
    return str(tmp_path / "drill-state.json")


def make_drill(url: str, state_path: str, *, exit_on_crash: bool = False) -> Drill:
    drill = Drill(
        SimulatorClient(url),
        StateStore(state_path),
        exit_on_crash=exit_on_crash,
    )
    if not exit_on_crash:
        # Test seam: raising keeps the state file on disk and lets us build a
        # fresh controller to emulate the restarted process.
        drill._crash_exit = lambda where, code=77: (_ for _ in ()).throw(
            InterruptExit(where)
        )
    return drill


def specs():
    return [HostSpec(h["name"], h["start_w"], h["start_s"], h["steady_w"])
            for h in HOSTS]


def host_map(snap):
    return {h["name"]: h for h in snap["hosts"]}


def planned_closes(d: Drill) -> dict:
    """Absolute switch-on seconds still outstanding for pending hosts."""
    return {
        h["name"]: h["planned_on_at"]
        for h in d.snapshot()["hosts"]
        if h["planned_on_at"] is not None and h["on_at"] is None
    }


# Feasible but stagger-forcing setup: three identical 600W/5s/100W hosts under
# an 1100W cap -- two surges (1200W) would trip it, so the plan must be
# a@0, b@5, c@10 (all ready by 15s, inside a 30s deadline).
STAGGERED = [
    {"name": "a", "start_w": 600, "start_s": 5, "steady_w": 100},
    {"name": "b", "start_w": 600, "start_s": 5, "steady_w": 100},
    {"name": "c", "start_w": 600, "start_s": 5, "steady_w": 100},
]
STAGGER_CAP = 1100
STAGGER_DEADLINE = 30


def configure_staggered(d: Drill) -> None:
    configure(d, cap=STAGGER_CAP, deadline=STAGGER_DEADLINE, hosts=STAGGERED)


# ---------------------------------------------------------------------------
# interruption point A: process exits before the next breaker request
# ---------------------------------------------------------------------------

def test_crash_before_close_then_resume_skips_walked_seconds(sim_server, state_path):
    # Tight cap forces staggered closes: a@0, b@5, c@10.
    d = make_drill(sim_server, state_path)
    configure_staggered(d)
    d.start()
    plan = planned_closes(d)
    late_host = max(plan, key=lambda n: plan[n])
    late_at = plan[late_host]
    assert late_at == 10  # a breaker really is due inside a later 5s window

    # Advance to one second before the next due breaker, then ask for +5s with
    # the "before the next breaker request" interruption point.
    d.tick(late_at - 1)
    sim_before = d.sim.state()
    assert all(
        h["name"] != late_host or not h["on"] for h in sim_before["hosts"]
    )

    with pytest.raises(InterruptExit):
        d.tick(5, interrupt=INTERRUPT_BEFORE_CLOSE)

    # The PDU never received the interrupted breaker.
    sim_after_crash = d.sim.state()
    late_sim = next(h for h in sim_after_crash["hosts"] if h["name"] == late_host)
    assert late_sim["on"] is False

    # ---- restart the controller process ----
    d2 = make_drill(sim_server, state_path)
    snap = d2.snapshot()
    assert snap["now"] == late_at  # walked seconds persisted
    assert snap["round_status"] == ROUND_LIVE
    assert snap["pending_tick"]["target_now"] == late_at - 1 + 5
    late_local = host_map(snap)[late_host]
    assert late_local["phase"] == PENDING and late_local["on_at"] is None

    # Resume to the original target second; the missed breaker is now sent
    # exactly once, at its originally scheduled second.
    resumed = d2.resume_tick()
    assert resumed["now"] == late_at - 1 + 5
    assert resumed["pending_tick"] is None
    late_sim2 = next(h for h in d2.sim.state()["hosts"] if h["name"] == late_host)
    assert late_sim2["on"] is True
    assert late_sim2["on_at"] == late_at
    late_local2 = host_map(resumed)[late_host]
    assert late_local2["on_at"] == late_at

    # Finish the drill and confirm everything still converges on time.
    for _ in range(STAGGER_DEADLINE + 5):
        snap = d2.tick(1)
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    assert all(h["ready_actual"] is not None for h in snap["hosts"])
    assert snap["now"] <= STAGGER_DEADLINE
    assert snap["sim"]["refused"] == 0


def test_before_close_crash_state_file_is_complete(sim_server, state_path):
    d = make_drill(sim_server, state_path)
    configure_staggered(d)
    d.start()
    d.tick(2)
    with pytest.raises(InterruptExit):
        d.tick(5, interrupt=INTERRUPT_BEFORE_CLOSE)
    # A fresh store can read the file without any repair.
    payload = StateStore(state_path).load()
    assert payload["version"] == 2
    assert payload["now"] >= 3
    assert payload["sim_round_id"]
    assert {h["spec"]["name"] for h in payload["hosts"]} == {h["name"] for h in STAGGERED}


# ---------------------------------------------------------------------------
# interruption point B: PDU already closed, local booking not yet written
# ---------------------------------------------------------------------------

def test_crash_after_close_backfills_actual_time_and_never_resends(
    sim_server, state_path
):
    d = make_drill(sim_server, state_path)
    configure_staggered(d)
    d.start()
    plan = planned_closes(d)
    late_host = max(plan, key=lambda n: plan[n])
    late_at = plan[late_host]
    assert late_at == 10

    d.tick(late_at - 1)
    with pytest.raises(InterruptExit):
        d.tick(5, interrupt=INTERRUPT_AFTER_CLOSE)

    # The breaker physically happened at the PDU ...
    sim_state = d.sim.state()
    late_sim = next(h for h in sim_state["hosts"] if h["name"] == late_host)
    assert late_sim["on"] is True
    assert late_sim["on_at"] == late_at

    # ---- restart: the close must be back-filled, never re-requested ----
    d2 = make_drill(sim_server, state_path)
    snap = d2.snapshot()
    assert snap["now"] == late_at
    late_local = host_map(snap)[late_host]
    assert late_local["phase"] == STARTING
    assert late_local["on_at"] == late_at  # actual time back-filled
    assert "补记" in late_local["note"]
    kinds = {e["kind"] for e in snap["events"]}
    assert "恢复" in kinds

    # The PDU still shows exactly one close for that host (re-closing would
    # have raised its refused counter and logged a 409).
    sim_state2 = d2.sim.state()
    assert sim_state2["refused"] == 0
    late_sim2 = next(h for h in sim_state2["hosts"] if h["name"] == late_host)
    assert late_sim2["on_at"] == late_at

    # Continue to the original target and then the full deadline.
    resumed = d2.resume_tick()
    assert resumed["now"] == late_at - 1 + 5
    assert resumed["pending_tick"] is None
    for _ in range(STAGGER_DEADLINE + 5):
        snap = d2.tick(1)
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    assert all(h["ready_actual"] is not None for h in snap["hosts"])
    assert snap["now"] <= STAGGER_DEADLINE
    assert snap["sim"]["refused"] == 0


def test_restart_without_crash_keeps_round_identical(sim_server, state_path):
    # A plain controller restart (no pending tick) must restore clock, plan,
    # host phases and peak byte-for-byte from disk.
    d = make_drill(sim_server, state_path)
    configure(d, cap=2400, deadline=40)
    d.start()
    before = d.tick(7)
    d2 = make_drill(sim_server, state_path)
    after = d2.snapshot()
    assert after["now"] == before["now"] == 7
    assert after["closed"] is True
    assert after["peak_w"] == before["peak_w"]
    assert after["round_status"] == ROUND_LIVE
    assert after["pending_tick"] is None
    for a, b in zip(after["hosts"], before["hosts"]):
        assert a["phase"] == b["phase"]
        assert a["on_at"] == b["on_at"]
        assert a["ready_at"] == b["ready_at"]
    # And the round keeps running normally afterwards.
    snap = d2.tick(3)
    assert snap["now"] == 10


# ---------------------------------------------------------------------------
# PDU-side reset / restart: same configuration, but old round is view-only
# ---------------------------------------------------------------------------

def test_simulator_reset_freezes_old_round_as_view_only(sim_server, state_path):
    d = make_drill(sim_server, state_path)
    configure(d, cap=2400, deadline=40)
    d.start()
    snap = d.tick(5)
    old_round = snap["sim_round_id"]
    assert old_round

    # The PDU process restarts (or is reset): a brand-new round id appears,
    # even though nothing in the configuration changes.
    d.sim.reset(
        cap_w=2400,
        hosts=[{"name": h["name"], "start_w": h["start_w"],
                "start_s": h["start_s"], "steady_w": h["steady_w"]} for h in HOSTS],
    )

    d2 = make_drill(sim_server, state_path)
    snap2 = d2.snapshot()
    assert snap2["round_status"] == ROUND_DETACHED
    assert snap2["view_only"] is True
    # The old round is still fully visible ...
    assert snap2["now"] == 5
    assert {h["name"] for h in snap2["hosts"]} == {h["name"] for h in HOSTS}
    # ... but cannot be driven any more.
    with pytest.raises(ValueError, match="只供查看"):
        d2.tick(1)
    with pytest.raises(ValueError, match="只供查看"):
        d2.resume_tick()
    with pytest.raises(ValueError, match="只供查看"):
        d2.delay(HOSTS[0]["name"], 3)
    with pytest.raises(ValueError, match="只供查看"):
        d2.test_request()

    # A new configuration opens a fresh live round.
    configure(d2, cap=2400, deadline=40)
    snap3 = d2.snapshot()
    assert snap3["round_status"] == ROUND_LIVE
    assert snap3["view_only"] is False
    assert snap3["sim_round_id"] != old_round


def test_live_round_detected_on_sync_after_pdu_wipe(sim_server, state_path):
    d = make_drill(sim_server, state_path)
    configure(d, cap=2400, deadline=40)
    d.start()
    d.tick(3)
    d.sim.reset(cap_w=2400, hosts=[
        {"name": h["name"], "start_w": h["start_w"], "start_s": h["start_s"],
         "steady_w": h["steady_w"]} for h in HOSTS])
    # No restart yet: the next sync must itself notice the new round id.
    d._sync_sim()
    assert d.round_status == ROUND_DETACHED
    assert d.view_only is True
    snap = d.snapshot()
    assert snap["view_only"] is True


def test_detected_on_poll_without_operator_action(sim_server, state_path):
    # A PDU reset out of band must surface on a plain state read (the page's
    # 2s poll), not only after an operator action.
    d = make_drill(sim_server, state_path)
    configure(d, cap=2400, deadline=40)
    d.start()
    d.tick(2)
    d.sim.reset(cap_w=2400, hosts=[
        {"name": h["name"], "start_w": h["start_w"], "start_s": h["start_s"],
         "steady_w": h["steady_w"]} for h in HOSTS])
    # Reset the throttle so the next snapshot reconciles immediately.
    d._last_reconcile_ts = 0.0
    snap = d.snapshot()
    assert snap["round_status"] == ROUND_DETACHED
    assert snap["view_only"] is True


def test_boot_with_simulator_down_marks_unknown_then_detached(sim_server, state_path):
    from powerdrill import simulator as sim_module

    d = make_drill(sim_server, state_path)
    configure(d, cap=2400, deadline=40)
    d.start()
    d.tick(3)
    old_round = d.sim_round_id

    # Tear the simulator down, then start a controller against the dead port:
    # it must restore from disk but refuse to act (round unverifiable).
    dead = make_drill("http://127.0.0.1:1", state_path)  # nothing listens here
    snap = dead.snapshot()
    assert snap["now"] == 3  # disk state still shown
    assert snap["round_status"] == ROUND_UNKNOWN
    assert snap["view_only"] is True
    with pytest.raises(ValueError, match="轮次"):
        dead.tick(1)

    # A genuine PDU *process* restart rebuilds its in-memory State, minting a
    # new round id.  In-process we reproduce exactly that object replacement.
    sim_module.STATE = sim_module.State()
    revived = make_drill(sim_server, state_path)
    snap2 = revived.snapshot()
    assert snap2["round_status"] == ROUND_DETACHED
    assert snap2["sim_round_id"] == old_round  # old id retained for display
    assert snap2["view_only"] is True
    with pytest.raises(ValueError, match="只供查看"):
        revived.tick(1)


def test_double_crash_resume_never_resends_and_converges(sim_server, tmp_path):
    """Two crashes in one multi-second window, the second with a pending close.

    Regression guard: after back-filling a close that landed one second later
    than the stale plan, pending hosts must be re-planned against the real
    committed load -- otherwise the controller sends a breaker early and the
    PDU answers 409.
    """
    state_file = str(tmp_path / "double.json")
    four = [
        {"name": n, "start_w": 600, "start_s": 5, "steady_w": 100}
        for n in ("a", "b", "c", "d")
    ]

    d = make_drill(sim_server, state_file)
    configure(d, cap=1100, deadline=40, hosts=four)
    d.start()
    d.tick(9)
    # crash #1: point A, before c's breaker request
    with pytest.raises(InterruptExit):
        d.tick(5, interrupt=INTERRUPT_BEFORE_CLOSE)
    d2 = make_drill(sim_server, state_file)
    # crash #2: point B, after c physically closed at the PDU; d still pending
    with pytest.raises(InterruptExit):
        d2.tick(5, interrupt=INTERRUPT_AFTER_CLOSE)

    d3 = make_drill(sim_server, state_file)
    snap = d3.resume_tick()
    # The resumed tick always lands on the original target, walked seconds
    # never repeated.
    assert snap["now"] == 15 and snap["pending_tick"] is None
    assert d3.sim.state()["refused"] == 0

    # Walk the rest: one close per host, all distinct, everyone ready in time.
    for _ in range(40):
        s = d3.tick(1)
        if all(h["ready_actual"] is not None for h in s["hosts"]):
            break
    assert all(h["ready_actual"] is not None for h in s["hosts"])
    assert s["now"] <= 40
    sim = d3.sim.state()
    ons = [h["on_at"] for h in sim["hosts"]]
    assert len(ons) == 4 and len(set(ons)) == 4
    assert sim["refused"] == 0


# ---------------------------------------------------------------------------
# restarted run equals an uninterrupted baseline end-to-end
# ---------------------------------------------------------------------------

def test_restarted_run_matches_uninterrupted_baseline(sim_server, tmp_path):
    base_file = str(tmp_path / "baseline.json")
    crash_file = str(tmp_path / "crash.json")

    base = make_drill(sim_server, base_file)
    configure_staggered(base)
    base.start()
    plan = planned_closes(base)
    crash_at = max(plan.values())
    for _ in range(crash_at - 1):
        base.tick(1)
    # baseline keeps walking without a crash
    base.tick(1 + 5)
    for _ in range(STAGGER_DEADLINE + 5):
        b = base.tick(1)
        if all(h["ready_actual"] is not None for h in b["hosts"]):
            break

    # crash run on a fresh simulator round: reset first so both runs start equal
    base.sim.reset(cap_w=STAGGER_CAP, hosts=[
        {"name": h["name"], "start_w": h["start_w"], "start_s": h["start_s"],
         "steady_w": h["steady_w"]} for h in STAGGERED])
    d = make_drill(sim_server, crash_file)
    configure_staggered(d)
    d.start()
    d.tick(crash_at - 1)
    with pytest.raises(InterruptExit):
        d.tick(5, interrupt=INTERRUPT_AFTER_CLOSE)
    d2 = make_drill(sim_server, crash_file)
    d2.resume_tick()
    for _ in range(STAGGER_DEADLINE + 5):
        c = d2.tick(1)
        if all(h["ready_actual"] is not None for h in c["hosts"]):
            break

    b_hosts = host_map(base.snapshot())
    c_hosts = host_map(d2.snapshot())
    assert set(b_hosts) == set(c_hosts)
    for name in b_hosts:
        assert c_hosts[name]["on_at"] == b_hosts[name]["on_at"]
        assert c_hosts[name]["ready_actual"] == b_hosts[name]["ready_actual"]
    assert abs(d2.snapshot()["peak_w"] - base.snapshot()["peak_w"]) < 1e-9
    assert d2.sim.state()["refused"] == 0
