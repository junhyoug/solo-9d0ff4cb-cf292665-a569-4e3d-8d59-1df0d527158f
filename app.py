"""Flask front end for the local Kubernetes Indexed Job drill page.

Besides the primary drill (module global ``simulator``) the server can hold at
most one independent "rehearsal copy" for that primary drill.  The copy is
forked from a compact checkpoint attached to one of the last 20 successful
operations and keeps running its own state machine afterwards.

The state is process memory only, so the deployment must stay single worker
(see docker-compose.yml).
"""

from __future__ import annotations

import os
import threading
import weakref

from flask import Flask, jsonify, render_template, request

from simulator import (
    ActionResult,
    NotFoundError,
    OperationUnavailableError,
    RehearsalConflictError,
    Simulator,
    SimulatorError,
    ValidationError,
)


def _env_total() -> int:
    raw = os.environ.get("DRILL_TOTAL", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return 6
    return value if 0 <= value <= 100 else 6


app = Flask(__name__)
app.json.ensure_ascii = False

simulator = Simulator(total=_env_total())

# One open rehearsal copy per primary Simulator instance.  A weak key keeps
# the module-level / test-monkeypatched simulator lifecycle clean: replacing
# ``app.simulator`` with a fresh Simulator automatically starts with no copy.
_rehearsals: "weakref.WeakKeyDictionary[Simulator, Simulator]" = weakref.WeakKeyDictionary()
_hub_lock = threading.RLock()
_rehearsal_seq = 0


# --------------------------------------------------------------------- helpers


def _payload() -> dict:
    data = request.get_json(silent=True)
    if data is None and request.form:
        data = request.form.to_dict()
    return data if isinstance(data, dict) else {}


def _coerce_total(raw) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValidationError("切片总数必须是整数。")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        if not raw.is_integer():
            raise ValidationError("切片总数必须是整数。")
        return int(raw)
    text = str(raw).strip()
    try:
        return int(text)
    except ValueError as exc:
        raise ValidationError(f"切片总数必须是整数，收到的是 {raw!r}。") from exc


def _extract_op_ref(data: dict | None):
    """Accept the many field names a caller may use for an operation point."""
    if not isinstance(data, dict):
        return None
    nested = data.get("operation")
    if isinstance(nested, dict):
        for key in ("id", "operation_id", "seq"):
            if nested.get(key) is not None:
                return nested.get(key)
    for key in (
        "operation_id",
        "operationId",
        "op_id",
        "opId",
        "operation_seq",
        "seq",
        "id",
        "op",
        "checkpoint_id",
    ):
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def get_rehearsal(main: Simulator | None = None) -> Simulator | None:
    """Return the currently open rehearsal copy for ``main`` (if any)."""
    if main is None:
        main = simulator
    return _rehearsals.get(main)


def require_rehearsal(rehearsal_id: str | None = None) -> Simulator:
    copy = _rehearsals.get(simulator)
    if copy is None:
        raise RehearsalConflictError(
            "当前没有打开的演练副本；请先在「操作点」列表中选择一步并另开一场。"
        )
    if rehearsal_id not in (None, "", "current"):
        accepted = {copy.rehearsal_id}
        suffix = str(copy.rehearsal_id or "").rsplit("-", 1)[-1]
        if suffix:
            accepted.add(suffix)
        if rehearsal_id not in accepted:
            raise NotFoundError(
                f"找不到演练副本 {rehearsal_id}（一次只保留当前一场，可直接用 current）。"
            )
    return copy


def open_rehearsal(data: dict | None = None, op_ref=None) -> Simulator:
    """Open the single rehearsal copy from the selected operation point."""
    global _rehearsal_seq
    with _hub_lock:
        main = simulator
        if _rehearsals.get(main) is not None:
            raise RehearsalConflictError(
                "演练副本一次只能开一场，当前已有副本在进行；"
                "请先关闭当前副本，再从其他操作点另开。"
            )
        ref = op_ref if op_ref not in (None, "") else _extract_op_ref(data or {})
        if ref is None:
            raise ValidationError("请先在最近 20 次成功操作中选择一步，再另开演练副本。")
        # fork_at raises OperationUnavailableError (-> 409 reselect prompt).
        copy = main.fork_at(ref)
        _rehearsal_seq += 1
        copy.rehearsal_id = f"rehearsal-{_rehearsal_seq}"
        _rehearsals[main] = copy
        return copy


def close_rehearsal() -> bool:
    with _hub_lock:
        return _rehearsals.pop(simulator, None) is not None


def _rehearsal_info(copy: Simulator) -> dict:
    snap = copy.snapshot()
    meta = {
        "id": copy.rehearsal_id,
        "rehearsal_id": copy.rehearsal_id,
        "operation_id": copy.source_operation_id,
        "source_operation": copy.source_operation,
        "opened": True,
    }
    return {
        **meta,
        "active": True,
        "state": snap,
        "rehearsal_state": snap,
        "rehearsal": {**meta, "active": True, "state": snap},
        "fork": {**meta, "active": True, "state": snap},
    }


def _open_response(copy: Simulator):
    info = _rehearsal_info(copy)
    op = copy.source_operation or {}
    message = (
        f"已按操作点 {copy.source_operation_id}"
        + (f"（{op.get('label', '')}）" if op.get("label") else "")
        + "刚完成时的状态另开演练副本；轮次、派发次数、有效成果和占名额 Pod 已接续，"
        "副本与原演练互不影响。"
    )
    body = {
        "ok": True,
        "kind": "success",
        "message": message,
        "scene": "rehearsal",
        **info,
    }
    return jsonify(body), 200


def _respond(action: ActionResult, sim: Simulator | None = None, **extra):
    if sim is None:
        sim = simulator
    status = 200 if action.ok else 409
    body: dict = {
        "ok": action.ok,
        "kind": action.kind,
        "message": action.message,
        "state": sim.snapshot(),
    }
    if action.ok and getattr(sim, "operations", None):
        # The operation point just recorded by this action (easy id pickup).
        latest = sim.operations[-1]
        body["operation"] = latest.public()
        body["operation_id"] = latest["id"]
    if getattr(sim, "scene", "main") == "rehearsal":
        body["scene"] = "rehearsal"
        body["rehearsal_state"] = body["state"]
        info = _rehearsal_info(sim)
        body["rehearsal"] = info["rehearsal"]
    body.update(extra)
    return jsonify(body), status


_SCENE_KEYS = ("scene", "target", "session", "mode", "drill", "space")
_REHEARSAL_WORDS = {
    "rehearsal", "rehearsals", "copy", "fork", "forks", "branch", "branches",
    "clone", "replica", "sandbox", "current", "副本",
}
_MAIN_WORDS = {"main", "primary", "original", "master", "主", "本场", "原演练"}


def _scene_from_payload(data: dict | None):
    """Route legacy root endpoints to the copy when a scene marker is present.

    Returns ``(simulator, is_rehearsal)``.  With no marker the primary drill
    is used, preserving the original API exactly.
    """
    marker: object = None
    if request.args:
        marker = (
            request.args.get("scene")
            or request.args.get("target")
            or request.args.get("session")
            or request.args.get("mode")
        )
    if marker is None:
        marker = request.headers.get("X-Drill-Scene") or request.headers.get("X-Scene")
    if marker is None:
        session_id = request.headers.get("X-Session-Id")
        if session_id and session_id.strip().lower() not in ("main", "primary"):
            marker = session_id
    if marker is None and isinstance(data, dict):
        for key in _SCENE_KEYS:
            if data.get(key):
                marker = data[key]
                break
        if marker is None and any(
            data.get(flag) is True for flag in ("rehearsal", "fork", "copy", "replica")
        ):
            marker = "rehearsal"

    if marker is None:
        return simulator, False

    text = str(marker).strip().lower()
    copy = get_rehearsal()
    if text in _MAIN_WORDS:
        return simulator, False
    if text in _REHEARSAL_WORDS or (
        copy is not None and text == str(copy.rehearsal_id)
    ):
        if copy is None:
            raise RehearsalConflictError(
                "演练副本尚未打开或已关闭；请先在「操作点」列表选择一步另开副本。"
            )
        return copy, True
    # Unknown marker: if a copy exists and the marker looks like its id the
    # id check above already matched; otherwise report the conflict clearly.
    raise RehearsalConflictError(
        f"找不到场景 {marker!r}：当前只有主演练和一场演练副本，请重新选择。"
    )


# Module-level dynamic attribute so ``app.rehearsal`` mirrors the open copy of
# the current module-global primary simulator.
def __getattr__(name):  # noqa: D401 - module attribute hook
    if name == "rehearsal":
        return get_rehearsal()
    if name == "hub":
        return _rehearsals
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ----------------------------------------------------------------------- pages


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"})


# --------------------------------------------------------------- primary state


@app.get("/api/state")
def state():
    body = simulator.snapshot()
    copy = get_rehearsal()
    if copy is None:
        body["rehearsal_active"] = False
        body["rehearsal"] = None
    else:
        snap = copy.snapshot()
        info = _rehearsal_info(copy)
        # Expose both the meta-wrapped form and a snapshot-flattened form so
        # ``state["rehearsal"]["tiles"]`` and ``state["rehearsal"]["state"]``
        # both work for callers.
        merged = dict(snap)
        merged.update({k: v for k, v in info["rehearsal"].items() if k != "state"})
        merged["state"] = snap
        body["rehearsal_active"] = True
        body["rehearsal_id"] = copy.rehearsal_id
        body["rehearsal_state"] = snap
        body["rehearsal"] = merged
    return jsonify(body)


@app.get("/api/operations")
@app.get("/api/ops")
@app.get("/api/history")
@app.get("/api/operation-history")
@app.get("/api/operation-points")
@app.get("/api/checkpoints")
def list_operations():
    operations = simulator.list_operations()  # newest first
    return jsonify(
        {
            "ok": True,
            "operations": operations,
            "items": operations,
            "steps": operations,
            "ops": operations,
            "history": operations,
            "operation_points": operations,
            "checkpoints": operations,
            "count": len(operations),
            "max": 20,
            "max_operations": 20,
            "rehearsal_active": get_rehearsal() is not None,
            "rehearsal": (
                _rehearsal_info(get_rehearsal())["rehearsal"]
                if get_rehearsal() is not None
                else None
            ),
        }
    )


@app.get("/api/operations/<path:op_ref>")
def get_operation(op_ref: str):
    try:
        operation = simulator.get_operation(op_ref)
    except OperationUnavailableError as exc:
        # A direct resource fetch is REST-style "not found"; the open-fork
        # endpoint below keeps the 409 reselect semantics.
        raise NotFoundError(str(exc)) from exc
    return jsonify({"ok": True, "operation": operation})


# ------------------------------------------------------------ primary actions


@app.post("/api/reset")
def reset():
    data = _payload()
    total = _coerce_total(data.get("total"))
    sim, _ = _scene_from_payload(data)
    return _respond(sim.reset(total), sim=sim)


@app.post("/api/total")
def set_total():
    data = _payload()
    total = _coerce_total(data.get("total"))
    if total is None:
        raise ValidationError("请填写新的切片总数。")
    sim, _ = _scene_from_payload(data)
    return _respond(sim.set_total(total), sim=sim)


@app.post("/api/pods/<path:pod_id>/deliver")
def deliver(pod_id: str):
    data = _payload()
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ValidationError("成果文件名必须是字符串。")
    sim, _ = _scene_from_payload(data)
    return _respond(sim.deliver(pod_id, name), sim=sim)


@app.post("/api/pods/<path:pod_id>/exit")
def request_exit(pod_id: str):
    data = _payload()
    sim, _ = _scene_from_payload(data)
    return _respond(sim.request_exit(pod_id), sim=sim)


@app.post("/api/pods/<path:pod_id>/finish-exit")
def finish_exit(pod_id: str):
    data = _payload()
    sim, _ = _scene_from_payload(data)
    return _respond(sim.finish_exit(pod_id), sim=sim)


# ------------------------------------------------- open / close rehearsal copy


@app.post("/api/rehearsals")
@app.post("/api/rehearsal")
@app.post("/api/rehearsal/open")
@app.post("/api/rehearse")
@app.post("/api/fork")
@app.post("/api/forks")
@app.post("/api/branch")
@app.post("/api/branches")
@app.post("/api/clone")
@app.post("/api/copy")
@app.post("/api/operations/rehearse")
@app.post("/api/operations/fork")
def rehearsal_open(op_ref: str | None = None):
    data = _payload()
    # A ref embedded in the URL wins over the body when provided.
    ref = op_ref if op_ref not in (None, "") else _extract_op_ref(data)
    copy = open_rehearsal(data, op_ref=ref)
    return _open_response(copy)


@app.post("/api/operations/<path:op_ref>/fork")
@app.post("/api/operations/<path:op_ref>/rehearse")
@app.post("/api/operations/<path:op_ref>/rehearsal")
@app.post("/api/operations/<path:op_ref>/clone")
@app.post("/api/operations/<path:op_ref>/copy")
@app.post("/api/operations/<path:op_ref>/open")
def operation_fork(op_ref: str):
    data = _payload()
    copy = open_rehearsal(data, op_ref=op_ref)
    return _open_response(copy)


@app.get("/api/rehearsal")
@app.get("/api/rehearsals/current")
@app.get("/api/rehearsal/state")
@app.get("/api/fork")
@app.get("/api/fork/current")
@app.get("/api/branch")
@app.get("/api/branches/current")
def rehearsal_current():
    copy = get_rehearsal()
    if copy is None:
        return jsonify(
            {"ok": True, "active": False, "rehearsal": None, "fork": None, "state": None}
        )
    info = _rehearsal_info(copy)
    return jsonify({"ok": True, **info})


@app.get("/api/rehearsals/<string:rehearsal_id>")
def rehearsal_by_id(rehearsal_id: str):
    copy = require_rehearsal(rehearsal_id)
    return jsonify({"ok": True, **_rehearsal_info(copy)})


@app.delete("/api/rehearsal")
@app.delete("/api/rehearsals/current")
@app.delete("/api/fork")
@app.delete("/api/branch")
@app.post("/api/rehearsal/close")
@app.post("/api/rehearsals/close")
@app.post("/api/rehearsals/current/close")
@app.post("/api/fork/close")
@app.post("/api/branch/close")
@app.post("/api/branches/current/close")
@app.post("/api/copy/close")
@app.post("/api/clone/close")
def rehearsal_close():
    closed = close_rehearsal()
    if not closed:
        return (
            jsonify(
                {
                    "ok": True,
                    "kind": "info",
                    "active": False,
                    "message": "当前没有打开的演练副本。",
                }
            ),
            200,
        )
    return jsonify(
        {
            "ok": True,
            "kind": "success",
            "active": False,
            "message": "演练副本已关闭；现在可以重新选择操作点另开一场。",
        }
    )


@app.post("/api/rehearsals/<string:rehearsal_id>/close")
def rehearsal_close_by_id(rehearsal_id: str):
    # Validates the id first, then closes the single current copy.
    require_rehearsal(rehearsal_id)
    return rehearsal_close()


# ------------------------------------------------------ rehearsal copy actions
#
# Plain view functions; URL aliases for the common singleton / nested-resource
# / fork-word styles are registered just below.


def rehearsal_total_view(rehearsal_id: str | None = None):
    copy = require_rehearsal(rehearsal_id)
    data = _payload()
    total = _coerce_total(data.get("total"))
    if total is None:
        raise ValidationError("请填写新的切片总数。")
    return _respond(copy.set_total(total), sim=copy)


def rehearsal_reset_view(rehearsal_id: str | None = None):
    copy = require_rehearsal(rehearsal_id)
    data = _payload()
    total = _coerce_total(data.get("total"))
    return _respond(copy.reset(total), sim=copy)


def rehearsal_deliver_view(pod_id: str, rehearsal_id: str | None = None):
    copy = require_rehearsal(rehearsal_id)
    data = _payload()
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ValidationError("成果文件名必须是字符串。")
    return _respond(copy.deliver(pod_id, name), sim=copy)


def rehearsal_exit_view(pod_id: str, rehearsal_id: str | None = None):
    copy = require_rehearsal(rehearsal_id)
    _payload()
    return _respond(copy.request_exit(pod_id), sim=copy)


def rehearsal_finish_view(pod_id: str, rehearsal_id: str | None = None):
    copy = require_rehearsal(rehearsal_id)
    _payload()
    return _respond(copy.finish_exit(pod_id), sim=copy)


# Singleton-style aliases: /api/rehearsal/... and friends.
_SCENE_PREFIXES = (
    "/api/rehearsal",
    "/api/rehearsals",
    "/api/rehearsals/current",
    "/api/fork",
    "/api/branch",
    "/api/branches/current",
    "/api/copy",
    "/api/clone",
)

for _prefix in _SCENE_PREFIXES:
    _tag = _prefix.strip("/").replace("/", "_")
    app.add_url_rule(
        f"{_prefix}/total",
        endpoint=f"rehearsal_total_{_tag}",
        view_func=rehearsal_total_view,
        methods=["POST"],
    )
    app.add_url_rule(
        f"{_prefix}/reset",
        endpoint=f"rehearsal_reset_{_tag}",
        view_func=rehearsal_reset_view,
        methods=["POST"],
    )
    for _act, _view in (
        ("deliver", rehearsal_deliver_view),
        ("exit", rehearsal_exit_view),
        ("finish-exit", rehearsal_finish_view),
    ):
        app.add_url_rule(
            f"{_prefix}/pods/<path:pod_id>/{_act}",
            endpoint=f"rehearsal_pod_{_act}_{_tag}",
            view_func=_view,
            methods=["POST"],
        )
        # Singular "pod" + flat action aliases.
        app.add_url_rule(
            f"{_prefix}/pod/<path:pod_id>/{_act}",
            endpoint=f"rehearsal_pod1_{_act}_{_tag}",
            view_func=_view,
            methods=["POST"],
        )
        app.add_url_rule(
            f"{_prefix}/{_act}/<path:pod_id>",
            endpoint=f"rehearsal_flat_{_act}_{_tag}",
            view_func=_view,
            methods=["POST"],
        )

# Nested-resource aliases carrying the rehearsal id:
# /api/rehearsals/<id>/total | reset | pods/<pod>/<action>.
app.add_url_rule(
    "/api/rehearsals/<string:rehearsal_id>/total",
    endpoint="rehearsal_nested_total",
    view_func=rehearsal_total_view,
    methods=["POST"],
)
app.add_url_rule(
    "/api/rehearsals/<string:rehearsal_id>/reset",
    endpoint="rehearsal_nested_reset",
    view_func=rehearsal_reset_view,
    methods=["POST"],
)
for _act, _view in (
    ("deliver", rehearsal_deliver_view),
    ("exit", rehearsal_exit_view),
    ("finish-exit", rehearsal_finish_view),
):
    app.add_url_rule(
        f"/api/rehearsals/<string:rehearsal_id>/pods/<path:pod_id>/{_act}",
        endpoint=f"rehearsal_nested_{_act}",
        view_func=_view,
        methods=["POST"],
    )


# ---------------------------------------------------------------------- errors


@app.errorhandler(OperationUnavailableError)
def handle_operation_unavailable(exc: OperationUnavailableError):
    # Selection conflicts with the current 20-item list / reset session.
    return (
        jsonify(
            {
                "ok": False,
                "kind": "error",
                "code": "operation_unavailable",
                "reselect": True,
                "message": str(exc),
            }
        ),
        409,
    )


@app.errorhandler(RehearsalConflictError)
def handle_rehearsal_conflict(exc: RehearsalConflictError):
    return (
        jsonify(
            {
                "ok": False,
                "kind": "error",
                "code": "rehearsal_conflict",
                "message": str(exc),
            }
        ),
        409,
    )


@app.errorhandler(ValidationError)
def handle_validation(exc: ValidationError):
    return jsonify({"ok": False, "kind": "error", "message": str(exc)}), 400


@app.errorhandler(NotFoundError)
def handle_not_found(exc: NotFoundError):
    return jsonify({"ok": False, "kind": "error", "message": str(exc)}), 404


@app.errorhandler(SimulatorError)
def handle_simulator_error(exc: SimulatorError):
    return jsonify({"ok": False, "kind": "error", "message": str(exc)}), 400


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
