from __future__ import annotations

import pickle

import pytest

from simulator import (
    MAX_OPERATIONS,
    MAX_SLOTS,
    OperationUnavailableError,
    Simulator,
)


def live(sim: Simulator) -> list:
    return [p for p in sim.pods if p.state in ("running", "terminating")]


def pod_for(sim: Simulator, index: int):
    matches = [p for p in sim.pods if p.index == index and p.state in ("running", "terminating")]
    assert len(matches) == 1, [p.id for p in matches]
    return matches[0]


def churn_cycles(sim: Simulator, cycles: int, deliver: bool = True) -> None:
    """Exit live pods (optionally delivering first) to grow history."""
    for _ in range(cycles):
        running = [p for p in sim.pods if p.state == "running"]
        if not running:
            return
        pod = sorted(running, key=lambda p: p.index)[0]
        if deliver:
            sim.deliver(pod.id)
        sim.request_exit(pod.id)
        sim.finish_exit(pod.id)


# ----------------------------------------------------------- operation records


def test_every_successful_mutation_is_listed_with_label_and_checkpoint():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    sim.request_exit(pod_for(sim, 0).id)
    sim.finish_exit([p for p in sim.pods if p.index == 0][-1].id)

    ops = sim.operations
    assert [op["kind"] for op in ops] == ["deliver", "exit", "finish_exit"]
    assert all(op["id"].startswith("op-") for op in ops)
    newest = sim.list_operations()
    assert [op["seq"] for op in newest] == [3, 2, 1], "newest first"
    assert all("checkpoint" not in op for op in newest), "snapshot/public form hides memento"
    assert all(op["checkpoint"] is not None for op in ops), "stored record keeps memento"


def test_rejected_operations_are_not_recorded():
    sim = Simulator(total=2)
    before = len(sim.operations)
    pod = pod_for(sim, 0)
    sim.request_exit(pod.id)
    rejected = sim.deliver(pod.id)  # terminating -> rejected
    assert rejected.ok is False
    sim.finish_exit(pod.id)
    sim.finish_exit(pod.id)  # already exited -> ok False
    kinds = [op["kind"] for op in sim.operations]
    assert kinds == ["exit", "finish_exit"]
    assert len(sim.operations) == before + 2


def test_operation_list_capped_at_20_and_evicts_oldest():
    sim = Simulator(total=10)
    first_recorded = sim._record_operation  # noqa: SLF001 - deliberate direct seed
    # 8 cycles * 3 successful ops = 24
    churn_cycles(sim, 8)
    assert len(sim.operations) == MAX_OPERATIONS == 20
    seqs = [op["seq"] for op in sim.operations]
    assert seqs == list(range(seqs[0], seqs[0] + 20))
    assert seqs[-1] == 24
    with pytest.raises(OperationUnavailableError):
        sim.get_operation_record(1)
    # Oldest retained point still forks.
    fork = sim.fork_at(sim.operations[0]["id"])
    assert fork.scene == "rehearsal"


def test_reset_clears_points_but_keeps_monotonic_non_reused_ids():
    sim = Simulator(total=4)
    old_id = sim.operations[-1]["id"] if sim.operations else None
    sim.deliver(pod_for(sim, 0).id)
    stale_id = sim.operations[-1]["id"]

    result = sim.reset(6)
    assert result.ok
    assert len(sim.operations) == 1
    reset_op = sim.operations[0]
    assert reset_op["kind"] == "reset"
    assert reset_op["seq"] >= 2
    assert reset_op["id"] != stale_id and old_id != reset_op["id"]

    with pytest.raises(OperationUnavailableError) as info:
        sim.fork_at(stale_id)
    assert "重新选择" in str(info.value)


# ----------------------------------------------------------- compact checkpoint


def test_checkpoint_keeps_only_live_pods_and_no_logs():
    sim = Simulator(total=4)
    # Grow a large exited-pod history and a full event log.
    churn_cycles(sim, 40, deliver=False)
    assert len(sim.pods) > 40
    assert len(sim.events) <= 300

    sim.request_exit(pod_for(sim, 0).id)
    op = sim.operations[-1]
    cp = op["checkpoint"]

    assert len(cp.live_pods) <= MAX_SLOTS
    assert {p.id for p in cp.live_pods} == set(sim._live)  # noqa: SLF001
    # Memento has no event-log / revoked-history payload at all.
    assert not hasattr(cp, "events")
    assert cp.total == sim.total
    assert len(cp.tiles) == len(sim.tiles)


def test_checkpoint_size_does_not_grow_with_exited_pods_or_log_count():
    def checkpoint_blob(cycles: int) -> int:
        sim = Simulator(total=2)
        churn_cycles(sim, cycles, deliver=False)
        sim._record_operation("probe", __import__("simulator").ActionResult(True, "x"))  # noqa: SLF001
        return len(pickle.dumps(sim.operations[-1]["checkpoint"])), len(sim.pods)

    small_blob, small_pods = checkpoint_blob(20)
    big_blob, big_pods = checkpoint_blob(800)
    assert big_pods > small_pods * 20
    # The memento stays the same order of magnitude (attempt digit counts may
    # add a few bytes) despite 40x more exited pods.
    assert big_blob < small_blob * 3 + 400, (small_blob, big_blob)


# ----------------------------------------------------------- fork continuation


def test_fork_at_terminating_pod_and_try_another_exit_order():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id, "m0.png")
    pod0 = pod_for(sim, 0)
    sim.request_exit(pod0.id)  # checkpoint: 0 terminating, 1 running

    fork = sim.fork_at(sim.operations[-1]["id"])
    snap = fork.snapshot()
    assert snap["stats"]["occupied"] == 2
    assert snap["stats"]["terminating_pods"] == 1
    carried0 = next(p for p in snap["pods"] if p["index"] == 0)
    assert carried0["state"] == "terminating" and carried0["holds_slot"] is True
    assert [a["index"] for a in snap["artifacts"]] == [0]

    # A terminating carried pod cannot deliver late.
    assert fork.deliver(pod0.id).ok is False

    # Alternative order: finish the terminating tile-0 pod first.
    result = fork.finish_exit(pod0.id)
    assert result.ok
    live_indices = sorted(p.index for p in live(fork))
    assert live_indices == [1, 2], result.message
    replacement2 = pod_for(fork, 2)
    assert replacement2.attempt == 1 and replacement2.epoch == 1

    # Original drill is completely untouched: pod 0 still terminating.
    assert next(p for p in sim.pods if p.id == pod0.id).state == "terminating"
    assert sorted(p.index for p in live(sim)) == [0, 1]


def test_fork_preserves_epochs_and_attempts_including_out_of_scope_tiles():
    sim = Simulator(total=4)
    old0 = pod_for(sim, 0)
    sim.set_total(0)       # all out of scope, both pods terminating
    sim.set_total(4)       # restored tiles -> epoch 2
    sim.finish_exit(old0.id)  # replacement e2/a2 dispatched for tile 0
    op = sim.operations[-1]

    fork = sim.fork_at(op["id"])

    tiles = {t.index: t for t in fork.tiles}
    assert [tiles[i].epoch for i in range(4)] == [2, 2, 2, 2]
    assert tiles[0].attempts == 2, "dispatch attempt counter continues"
    assert tiles[1].attempts == 1
    # Old tile-1 pod still terminating and holding; tile 0 replacement live.
    states = {p.index: (p.state, p.epoch, p.attempt) for p in live(fork)}
    assert states[1] == ("terminating", 1, 1)
    assert states[0] == ("running", 2, 2)
    assert fork.total == 4

    # Finish old tile-1 pod in the fork -> epoch-2 replacement with attempt 2.
    old1 = next(p for p in fork.pods if p.index == 1 and p.epoch == 1)
    fork.finish_exit(old1.id)
    new1 = pod_for(fork, 1)
    assert new1.epoch == 2 and new1.attempt == 2
    assert new1.id == "tile-0001-e2-a2"

    # Out-of-scope history survives a shrink inside the fork.
    fork.set_total(1)
    oos = {t.index: t for t in fork.tiles if not t.in_scope}
    assert set(oos) == {1, 2, 3}
    assert all(t.epoch == 2 for t in oos.values())


def test_fork_preserves_valid_artifacts_only():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    sim.deliver(pod_for(sim, 1).id)
    sim.set_total(1)  # tile 1 revoked
    assert [a["index"] for a in sim.artifacts] == [0]

    fork = sim.fork_at(sim.operations[-1]["id"])
    assert [a["index"] for a in fork.artifacts] == [0]
    tile0 = next(t for t in fork.tiles if t.index == 0)
    assert tile0.completed is True and tile0.artifact is not None
    tile1 = next(t for t in fork.tiles if t.index == 1)
    assert tile1.completed is False and tile1.in_scope is False


def test_fork_and_main_are_independent_both_ways():
    sim = Simulator(total=4)
    sim.reset(4)
    op = sim.operations[-1]
    fork = sim.fork_at(op["id"])

    fork.set_total(1)
    assert fork.total == 1 and sim.total == 4

    sim.set_total(3)
    assert sim.total == 3 and fork.total == 1

    fork.deliver(pod_for(fork, 0).id)
    assert len(fork.artifacts) == 1 and sim.artifacts == []

    # Two forks from the same point do not share mutable state either.
    other = sim.fork_at(op["id"])
    assert other.total == 4
    other.set_total(0)
    assert other.total == 0 and fork.total == 1


def test_fork_keeps_working_after_original_reset():
    sim = Simulator(total=4)
    sim.deliver(pod_for(sim, 0).id)
    pod0 = pod_for(sim, 0)
    sim.request_exit(pod0.id)
    fork = sim.fork_at(sim.operations[-1]["id"])

    sim.reset(100)
    assert sim.total == 100
    assert fork.total == 4, "fork state must not be reset"

    result = fork.finish_exit(pod0.id)
    assert result.ok
    assert fork.snapshot()["stats"]["occupied"] == 2
    # Fork can keep churning independently.
    fork.set_total(6)
    assert fork.total == 6


def test_fork_accepts_flexible_references():
    sim = Simulator(total=2)
    sim.reset(2)
    seq = sim.operations[-1]["seq"]
    assert sim.fork_at(seq).source_operation_id == f"op-{seq}"
    assert sim.fork_at(str(seq)).source_operation_id == f"op-{seq}"
    assert sim.fork_at({"operation_id": f"op-{seq}"}).total == 2
    assert sim.fork_at(None, operation_id=f"op-{seq}").total == 2
