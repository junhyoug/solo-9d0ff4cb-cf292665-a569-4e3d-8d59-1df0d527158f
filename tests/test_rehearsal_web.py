from __future__ import annotations

import pytest

import app as app_module
from simulator import Simulator


@pytest.fixture()
def client(monkeypatch):
    fresh = Simulator(total=4)
    monkeypatch.setattr(app_module, "simulator", fresh)
    app_module.app.config.update(TESTING=True)
    with app_module.app.test_client() as test_client:
        yield test_client, fresh


def live_indices(body):
    return sorted(
        p["index"] for p in body["state"]["pods"] if p["state"] in ("running", "terminating")
    )


def test_operations_endpoint_lists_successful_ops(client):
    test_client, sim = client
    pod_id = next(p.id for p in sim.pods if p.index == 0)
    test_client.post(f"/api/pods/{pod_id}/deliver", json={"name": "x.png"})
    test_client.post(f"/api/pods/{pod_id}/exit", json={})

    resp = test_client.get("/api/operations")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] and body["max_operations"] == 20
    kinds = [op["kind"] for op in body["operations"]]
    assert kinds == ["exit", "deliver"]  # newest first
    assert all("checkpoint" not in op for op in body["operations"])
    # Snapshot carries the same list for one-shot page rendering.
    state = test_client.get("/api/state").get_json()
    assert [op["kind"] for op in state["operations"]] == ["exit", "deliver"]


def test_open_rehearsal_from_terminating_operation_and_continue(client):
    test_client, sim = client
    pod0 = next(p for p in sim.pods if p.index == 0)
    test_client.post(f"/api/pods/{pod0.id}/deliver", json={"name": "m.png"})
    test_client.post(f"/api/pods/{pod0.id}/exit", json={})
    op_id = sim.operations[-1]["id"]

    resp = test_client.post("/api/rehearsals", json={"operation_id": op_id})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["scene"] == "rehearsal"
    rid = body["rehearsal_id"]
    assert body["state"]["stats"]["terminating_pods"] == 1
    assert body["state"]["stats"]["occupied"] == 2
    assert [a["name"] for a in body["state"]["artifacts"]] == ["m.png"]
    assert body["rehearsal"]["id"] == rid

    # Finish the terminating pod *inside the copy* via the canonical route.
    resp = test_client.post(f"/api/rehearsal/pods/{pod0.id}/finish-exit", json={})
    assert resp.status_code == 200
    assert resp.get_json()["state"]["scene"] == "rehearsal"
    assert live_indices(resp.get_json()) == [1, 2]

    # Original drill still has pod0 terminating.
    assert next(p for p in sim.pods if p.id == pod0.id).state == "terminating"


def test_only_one_rehearsal_at_a_time_then_close_and_reopen(client):
    test_client, sim = client
    sim.reset(4)
    op_id = sim.operations[-1]["id"]

    assert test_client.post("/api/rehearsals", json={"operation_id": op_id}).status_code == 200
    second = test_client.post("/api/rehearsal", json={"operation_id": op_id})
    assert second.status_code == 409
    assert second.get_json()["code"] == "rehearsal_conflict"
    assert "先关闭" in second.get_json()["message"] or "关闭" in second.get_json()["message"]

    # Closing then opening another (same or different point) is allowed.
    assert test_client.post("/api/rehearsal/close", json={}).status_code == 200
    assert test_client.post("/api/rehearsals", json={"operation_id": op_id}).status_code == 200
    # DELETE works too.
    assert test_client.delete("/api/rehearsal").status_code == 200
    current = test_client.get("/api/rehearsal").get_json()
    assert current["active"] is False


def test_stale_selected_operation_after_eviction_prompts_reselect(client):
    test_client, sim = client
    test_client.post("/api/reset", json={"total": 10})
    first_op = sim.operations[0]["id"]

    # Generate > 20 successful operations so the reset point is evicted.
    for _ in range(8):
        running = [p for p in sim.pods if p.state == "running"]
        pod = sorted(running, key=lambda p: p.index)[0]
        sim.deliver(pod.id)
        sim.request_exit(pod.id)
        sim.finish_exit(pod.id)
    assert len(sim.operations) == 20
    assert all(op["id"] != first_op for op in sim.operations)

    resp = test_client.post("/api/rehearsals", json={"operation_id": first_op})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["ok"] is False and body["reselect"] is True
    assert "重新选择" in body["message"]

    # A currently listed point still opens.
    good = sim.operations[-1]["id"]
    assert test_client.post("/api/rehearsal", json={"operation_id": good}).status_code == 200


def test_stale_selected_operation_after_main_reset(client):
    test_client, sim = client
    pod = next(p for p in sim.pods if p.index == 0)
    test_client.post(f"/api/pods/{pod.id}/exit", json={})
    stale_id = sim.operations[-1]["id"]

    # Open a copy first; resetting the main drill must not kill it.
    assert test_client.post("/api/rehearsals", json={"operation_id": stale_id}).status_code == 200
    reset_resp = test_client.post("/api/reset", json={"total": 7})
    assert reset_resp.status_code == 200 and reset_resp.get_json()["state"]["total"] == 7

    copy_action = test_client.post(f"/api/rehearsal/pods/{pod.id}/finish-exit", json={})
    assert copy_action.status_code == 200, copy_action.get_json()
    assert copy_action.get_json()["state"]["total"] == 4

    # The old selected operation is gone from the main list now.
    test_client.post("/api/rehearsal/close", json={})
    resp = test_client.post("/api/rehearsals", json={"operation_id": stale_id})
    assert resp.status_code == 409 and "重新选择" in resp.get_json()["message"]


def test_rehearsal_routes_and_scene_marker_aliases(client):
    test_client, sim = client
    sim.reset(3)
    op_id = sim.operations[-1]["id"]
    opened = test_client.post("/api/fork", json={"operation_id": op_id}).get_json()
    rid = opened["rehearsal_id"]

    # Nested id route.
    resp = test_client.post(f"/api/rehearsals/{rid}/total", json={"total": 2})
    assert resp.status_code == 200 and resp.get_json()["state"]["total"] == 2

    # Plural/current alias + flat pod action.
    rs = app_module.get_rehearsal()
    live_pod = next(p.id for p in rs.pods if p.state == "running")
    resp = test_client.post(f"/api/rehearsals/current/exit/{live_pod}", json={})
    assert resp.status_code == 200
    assert resp.get_json()["state"]["stats"]["terminating_pods"] >= 1

    # Root endpoint with a scene marker routes to the copy, main stays at 3.
    resp = test_client.post("/api/total", json={"total": 1, "scene": "rehearsal"})
    assert resp.status_code == 200
    assert resp.get_json()["state"]["total"] == 1
    assert sim.total == 3

    # Header marker works too for pod actions.
    rs = app_module.get_rehearsal()
    term_pod = next(p.id for p in rs.pods if p.state == "terminating")
    resp = test_client.post(
        f"/api/pods/{term_pod}/finish-exit", json={}, headers={"X-Drill-Scene": "fork"}
    )
    assert resp.status_code == 200
    assert resp.get_json()["scene"] == "rehearsal"

    # Marker pointing at rehearsal while none open -> 409.
    test_client.delete("/api/fork")
    resp = test_client.post("/api/total", json={"total": 1, "scene": "rehearsal"})
    assert resp.status_code == 409


def test_open_requires_selection(client):
    test_client, _ = client
    resp = test_client.post("/api/rehearsals", json={})
    assert resp.status_code == 400


def test_unknown_operation_direct_fetch_is_404(client):
    test_client, _ = client
    resp = test_client.get("/api/operations/op-99999")
    assert resp.status_code == 404


def test_index_page_contains_operations_and_rehearsal_ui(client):
    test_client, _ = client
    html = test_client.get("/").get_data(as_text=True)
    assert "最近 20 次成功操作" in html
    assert "op-open-btn" in html
    assert "rehearsal-scene" in html
    assert "关闭副本" in html
