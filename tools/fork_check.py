"""End-to-end check for operation points + rehearsal copies.

Run against a live server::

    python tools/fork_check.py http://127.0.0.1:5000

Standard library only.  Covers the brief's key scenarios:

* fork at an operation point with a terminating pod and continue it using a
  different exit order;
* two drills coexist without touching each other;
* resetting the original drill leaves the open copy playable;
* a selected operation that left the last-20 list (eviction or reset) gets a
  "please reselect" response;
* only one copy may be open; close it and another can be opened.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:5000"
failures = 0


def call(method: str, path: str, payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def check(label: str, condition: bool, detail: object = "") -> None:
    global failures
    if condition:
        print(f"  PASS  {label}")
    else:
        failures += 1
        print(f"  FAIL  {label}  {detail}")


def pod_by_index(snap: dict, index: int, states=("running", "terminating")):
    matches = [p for p in snap["pods"] if p["index"] == index and p["state"] in states]
    return matches[0] if matches else None


def running_pods(snap: dict):
    return [p for p in snap["pods"] if p["state"] == "running"]


def main_state() -> dict:
    status, body = call("GET", "/api/state")
    assert status == 200, (status, body)
    return body


def main_ops() -> list:
    status, body = call("GET", "/api/operations")
    assert status == 200, (status, body)
    return body["operations"]


def main() -> int:
    print(f"fork-check target: {BASE}")

    # Best-effort cleanup so an interrupted previous run cannot block opening.
    call("DELETE", "/api/rehearsal")

    print("\n[0] reset main to 6")
    status, body = call("POST", "/api/reset", {"total": 6})
    check("reset ok", status == 200 and body["ok"], body)
    snap = body["state"]
    check("two pods dispatched", len(running_pods(snap)) == 2, snap["pods"])

    print("\n[1] deliver tile 0 then request exit (terminating checkpoint)")
    pod0 = pod_by_index(snap, 0)
    status, body = call("POST", f"/api/pods/{pod0['id']}/deliver", {})
    check("deliver 0 ok", status == 200 and body["ok"], body)
    status, body = call("POST", f"/api/pods/{pod0['id']}/exit", {})
    check("exit request ok", status == 200 and body["ok"], body)
    snap = body["state"]
    check("one terminating / occupied 2", snap["stats"]["terminating_pods"] == 1 and snap["stats"]["occupied"] == 2, snap["stats"])
    ops = main_ops()
    check("operations listed newest-first", [o["kind"] for o in ops[:2]] == ["exit", "deliver"], ops[:2])
    exit_op = ops[0]["id"]

    print("\n[2] open rehearsal from the exit operation point")
    status, body = call("POST", "/api/rehearsals", {"operation_id": exit_op})
    check("open 200", status == 200, body)
    check("scene rehearsal", body.get("scene") == "rehearsal", body)
    rid = body.get("rehearsal_id")
    rsnap = body["state"]
    check("copy carries terminating pod", rsnap["stats"]["terminating_pods"] == 1, rsnap["stats"])
    check("copy occupied still 2", rsnap["stats"]["occupied"] == 2, rsnap["stats"])
    check("copy carries artifact 0", [a["index"] for a in rsnap["artifacts"]] == [0], rsnap["artifacts"])
    carried = pod_by_index(rsnap, 0)
    check("carried pod id/state match point", carried and carried["id"] == pod0["id"] and carried["state"] == "terminating", carried)

    print("\n[3] alternative exit order inside the copy")
    # Finish the terminating tile-0 pod first (main still leaves it hanging).
    status, body = call("POST", f"/api/rehearsal/pods/{pod0['id']}/finish-exit", {})
    check("finish carried terminating pod", status == 200 and body["ok"], body)
    rsnap = body["state"]
    check("tile 2 replenished", pod_by_index(rsnap, 2, ("running",)) is not None, [p["index"] for p in rsnap["pods"] if p["state"] == "running"])
    # Then deliver tile 1, exit it and finish -> tile 3 appears (tile 1 is
    # completed, so the earliest pending slot after tile 2 live is tile 3).
    pod1 = pod_by_index(rsnap, 1)
    status, body = call("POST", f"/api/rehearsal/pods/{pod1['id']}/deliver", {})
    check("deliver tile 1 in copy", status == 200 and body["ok"], body)
    status, body = call("POST", f"/api/rehearsal/pods/{pod1['id']}/exit", {})
    check("exit tile 1 in copy", status == 200, body)
    status, body = call("POST", f"/api/rehearsal/pods/{pod1['id']}/finish-exit", {})
    rsnap = body["state"]
    check("tile 3 replenished after second exit", pod_by_index(rsnap, 3, ("running",)) is not None, [p["id"] for p in rsnap["pods"] if p["state"] == "running"])
    check("copy still within slot cap", rsnap["stats"]["occupied"] <= 2, rsnap["stats"])

    print("\n[4] main drill is untouched by copy actions")
    msnap = main_state()
    m0 = next(p for p in msnap["pods"] if p["id"] == pod0["id"])
    check("main pod 0 still terminating", m0["state"] == "terminating", m0["state"])
    check("main total still 6", msnap["total"] == 6, msnap["total"])
    check("main has no tile 2/3 replenishment from copy", pod_by_index(msnap, 2, ("running",)) is None, [p["id"] for p in msnap["pods"]])

    print("\n[5] only one copy at a time")
    status, body = call("POST", "/api/rehearsal", {"operation_id": exit_op})
    check("second open rejected 409", status == 409 and body.get("code") == "rehearsal_conflict", (status, body))

    print("\n[6] reset original; open copy must continue")
    status, body = call("POST", "/api/reset", {"total": 9})
    check("main reset to 9", status == 200 and body["state"]["total"] == 9, body)
    status, body = call("GET", "/api/rehearsal")
    check("copy still active after main reset", status == 200 and body.get("active") is True, body)
    check("copy keeps its own total (>=3)", body["state"]["total"] in (4, 6), body["state"]["total"])
    status, body = call("POST", "/api/rehearsal/total", {"total": 3})
    check("copy accepts scope change", status == 200 and body["state"]["total"] == 3, body)
    live = [p for p in body["state"]["pods"] if p["state"] in ("running", "terminating")]
    if live:
        target = live[0]["id"]
        if next(p for p in body["state"]["pods"] if p["id"] == target)["state"] == "running":
            call("POST", f"/api/rehearsal/pods/{target}/exit", {})
        status, body = call("POST", f"/api/rehearsal/pods/{target}/finish-exit", {})
        check("copy pod finish still works", status == 200 and body["ok"], body)
    # Nested id route sanity.
    status, body = call("POST", f"/api/rehearsals/{rid}/total", {"total": 2})
    check("nested-id route works", status == 200 and body["state"]["total"] == 2, (status, body))

    print("\n[7] close copy; selected pre-reset op now prompts reselect")
    status, body = call("POST", "/api/rehearsal/close", {})
    check("close ok", status == 200 and body["ok"], body)
    status, body = call("POST", "/api/rehearsals", {"operation_id": exit_op})
    check("stale op rejected 409", status == 409, (status, body))
    check("reselect flag/message", body.get("reselect") is True and "重新选择" in body.get("message", ""), body)
    status, body = call("GET", "/api/rehearsal")
    check("no active copy", body.get("active") is False, body)

    print("\n[8] eviction by 20-op cap moves the selected op out")
    status, body = call("POST", "/api/reset", {"total": 10})
    first_op = body["state"]["operations"][-1]["id"]  # chronological last == the reset op
    # Generate 22 more successful operations (11 exit/finish cycles).
    snap = body["state"]
    for _ in range(11):
        running = sorted(running_pods(snap), key=lambda p: p["index"])
        pod = running[0]
        s1, b1 = call("POST", f"/api/pods/{pod['id']}/exit", {})
        assert s1 == 200 and b1["ok"], b1
        s2, b2 = call("POST", f"/api/pods/{pod['id']}/finish-exit", {})
        assert s2 == 200 and b2["ok"], b2
        snap = b2["state"]
    ops = main_ops()
    check("list capped at 20", len(ops) == 20, len(ops))
    check("reset op evicted", all(o["id"] != first_op for o in ops), first_op)
    status, body = call("POST", "/api/operations/%s/fork" % first_op, {})
    check("fork evicted op -> 409 reselect", status == 409 and "重新选择" in body.get("message", ""), (status, body))
    newest = ops[0]["id"]
    status, body = call("POST", "/api/rehearsals", {"operation_id": newest})
    check("newest op still opens copy", status == 200 and body.get("active", True), (status, body))
    status, _ = call("POST", "/api/rehearsal/close", {})
    check("close again ok", status == 200)

    print(f"\n{'FAILED' if failures else 'ALL FORK CHECKS PASSED'} ({failures} failure(s))")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
