"""Read-only view of the demultiplexing plan Yggdrasil holds for a flowcell.

The demux realm (``dmx_realm``) keeps one plan per flowcell. Two documents
describe it, both part of Yggdrasil's document contract:

- the plan document in ``yggdrasil_plans``: the steps, the approval status and
  the result of the last finalized request;
- the ``plan_status`` snapshot in ``yggdrasil_ops``: the latest observed
  attempt and the state of each step, updated while the plan runs.

Both are interpreted by Yggdrasil's shared reader, ``yggdrasil.contract.read``,
so this page reaches the same conclusions as Yggdrasil itself. What is added
here is specific to the demux realm and to the page: the plan ID of a
flowcell, the lane and settings of each step, and the shape the tab shows.
"""

import re

from ibm_cloud_sdk_core.api_exception import ApiException
from yggdrasil.contract.read import (
    ALREADY_EXECUTED,
    CURRENT,
    DIFFERENT_GENERATION,
    ELIGIBLE,
    INVALID_TOKENS,
    LOOKUP_IMPOSSIBLE,
    MISSING,
    NOT_APPROVED,
    SAME_GENERATION,
    UNAVAILABLE,
    correlate,
    read_plan,
    read_snapshot,
)

from status.util import SafeHandler

REALM_ID = "dmx_realm"

# Step IDs of the demux realm: "lane_<lane>__<step>" for lane steps and
# "lane_<lane>_settings_<index>__<step>" for the steps of one settings branch.
LANE_STEP_ID = re.compile(
    r"^lane_(?P<lane>.+?)(?:_settings_(?P<settings>\d+))?__(?P<step>.+)$"
)


def plan_id_for(flowcell_id):
    return f"{REALM_ID}:{flowcell_id}:demux"


def status_id_for(flowcell_id):
    """The ID of the plan's status document in yggdrasil_ops."""
    return f"flowcell-{flowcell_id}:plan_status:{REALM_ID}:{plan_id_for(flowcell_id)}"


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _time(recorded):
    """A recorded timestamp for the page: the instant read, else the text stored."""
    if recorded.value is not None:
        return recorded.value.isoformat()
    return recorded.recorded if isinstance(recorded.recorded, str) else None


def request_state(plan, snapshot, correlation):
    """Where the plan's current run request stands, in one word and an outcome.

    The words follow the reader's eligibility decision for the plan document.
    A request that is yet to run counts as running only when the observed
    attempt belongs to it and was recorded as running.
    """
    if plan.steps is not None and len(plan.steps) == 0:
        return {"state": "no_steps", "outcome": None}

    code = plan.eligibility.code
    if code == INVALID_TOKENS:
        return {"state": "invalid", "outcome": None}
    if code == NOT_APPROVED and plan.approval.value == "draft":
        return {"state": "draft", "outcome": None}
    if code == ALREADY_EXECUTED:
        return {"state": "finished", "outcome": plan.request.outcome}
    if code == ELIGIBLE:
        attempt = snapshot.attempt if snapshot is not None else None
        if (
            attempt is not None
            and correlation.request_and_observation.verdict == CURRENT
            and attempt.state.value == "running"
        ):
            return {"state": "running", "outcome": None}
        return {"state": "pending", "outcome": None}
    # A missing status, or one that is neither draft nor approved
    return {"state": "unknown", "outcome": None}


def summarize_attempt(snapshot, correlation):
    """The observed attempt, with how it relates to the plan document."""
    if snapshot is None or not snapshot.usable or snapshot.attempt is None:
        return None
    attempt = snapshot.attempt

    if correlation.request_and_observation.verdict == CURRENT:
        relation = "current"
    elif correlation.plan_and_observation.verdict == SAME_GENERATION:
        relation = "earlier_request"
    elif correlation.plan_and_observation.verdict == DIFFERENT_GENERATION:
        relation = "other_generation"
    else:
        relation = "unknown"

    summary = {
        "relation": relation,
        "state": attempt.state.recorded,
        "outcome": attempt.outcome.recorded,
        "termination_reason": attempt.termination_reason.recorded,
        "started_at": _time(attempt.started_at),
        "ended_at": _time(attempt.ended_at),
        "diagnostic": None,
    }
    if attempt.diagnostic is not None:
        summary["diagnostic"] = {
            "message": attempt.diagnostic.message,
            "error_type": attempt.diagnostic.error_type,
            "details": attempt.diagnostic.details,
        }
    return summary


def _observed_step(step):
    """What the snapshot records for one step, as the page shows it."""
    recorded_ts = step.recorded.get("ts")
    summary = {
        "display": step.status,
        "state": step.recorded_state,
        "outcome": step.recorded_outcome,
        "contradiction": step.contradiction,
        "ts": step.recorded_at.isoformat()
        if step.recorded_at is not None
        else (recorded_ts if isinstance(recorded_ts, str) else None),
        "error": None,
        "failed_ancestors": [ref.step_id for ref in step.failed_upstream or ()],
        # Fields the reader does not interpret, shown as recorded
        "run_id": step.recorded.get("run_id"),
        "metrics": step.recorded.get("metrics"),
        "artifacts": step.recorded.get("artifacts"),
    }
    if step.error is not None:
        summary["error"] = {
            "error": step.error.message,
            "kind": step.error.kind.recorded,
            "code": step.error.code,
            "advice": step.error.advice,
            "error_type": step.error.error_type,
        }
    return summary


def summarize_steps(plan, snapshot, correlation):
    """The plan's steps in plan order, each with its status where one is known.

    Statuses come from the snapshot only when its attempt ran this generation
    of the plan, since the steps are then the same.
    """
    observed = {}
    if (
        snapshot is not None
        and snapshot.usable
        and correlation.plan_and_observation.verdict == SAME_GENERATION
    ):
        observed = {step.step_id: step for step in snapshot.steps}

    # The reader gives each step's ID, name and dependencies; the function a
    # step runs is the realm's own and is read from the document.
    definitions = _as_dict(_as_dict(plan.document).get("plan")).get("steps")
    fn_refs = {
        step.get("step_id"): step.get("fn_ref")
        for step in (definitions if isinstance(definitions, list) else [])
        if isinstance(step, dict) and isinstance(step.get("step_id"), str)
    }

    summarized = []
    for step in plan.steps or ():
        entry = {
            "step_id": step.step_id,
            "name": step.name,
            "fn_ref": fn_refs.get(step.step_id),
            "deps": [dep.step_id for dep in step.deps],
            "lane": None,
            "settings": None,
            "short_name": step.step_id,
            "display": None,
        }
        match = LANE_STEP_ID.match(step.step_id)
        if match:
            entry["lane"] = match.group("lane")
            entry["settings"] = match.group("settings")
            entry["short_name"] = match.group("step")
        if step.step_id in observed:
            entry.update(_observed_step(observed[step.step_id]))
        summarized.append(entry)
    return summarized


def summarize_plan(flowcell_id, plan_body, snapshot_body_for):
    """Everything the demultiplexing tab shows for one flowcell.

    Args:
        flowcell_id: The flowcell, as the demux realm writes it.
        plan_body: The stored plan document, or the reader's MISSING.
        snapshot_body_for: Called with the snapshot's ID; returns the stored
            snapshot, or the reader's MISSING or UNAVAILABLE.
    """
    plan_id = plan_id_for(flowcell_id)
    plan = read_plan(plan_body, plan_id=plan_id)
    summary = {
        "flowcell_id": flowcell_id,
        "plan_id": plan_id,
        "found": plan.presence != MISSING.value,
    }
    if not summary["found"]:
        return summary

    summary["version_state"] = plan.version.state
    summary["schema_version"] = plan.version.recorded
    summary["usable"] = plan.usable
    if not plan.usable:
        # Nothing is derived from such a document
        summary["unusable_reason"] = plan.eligibility.code
        return summary

    snapshot = None
    realm = plan.recorded.realm.value
    if plan.snapshot_id is None or realm is None:
        correlation = correlate(plan, LOOKUP_IMPOSSIBLE)
    else:
        snapshot = read_snapshot(
            snapshot_body_for(plan.snapshot_id), plan_id=plan_id, realm=realm
        )
        correlation = correlate(plan, snapshot)

    # The reader wraps each field of the plan; .recorded is the value as stored
    recorded = plan.recorded
    summary["plan"] = {
        "run_requested_by": recorded.run_requested_by.recorded,
        "notes": recorded.notes.recorded,
        "created_at": _time(recorded.created_at),
        "run_requested_at": _time(recorded.run_requested_at),
    }

    # The demux realm's own summary of the plan, which the contract does not define
    preview = _as_dict(plan.document.get("preview"))
    summary["preview"] = {
        "status": preview.get("status"),
        "reason": preview.get("reason"),
        "hpc_runfolder_path": preview.get("hpc_runfolder_path"),
    }
    summary["snapshot_id"] = plan.snapshot_id

    attempt = summarize_attempt(snapshot, correlation)
    summary["attempt"] = attempt
    # Why there is no attempt to show, in the reader's words
    summary["observation"] = (
        None if attempt is not None else correlation.plan_and_observation.reason
    )
    summary["request"] = request_state(plan, snapshot, correlation)
    summary["steps"] = summarize_steps(plan, snapshot, correlation)
    return summary


# How a lane is shown in the flowcell list: its label and Font Awesome icon
LANE_STATUSES = {
    "queued": ("Queued", "fa-clock text-secondary"),
    "running": ("Running", "fa-spinner fa-spin text-primary"),
    "done": ("Done", "fa-check-circle text-success"),
    "failed": ("Failed", "fa-times-circle text-danger"),
    "blocked": ("Blocked", "fa-ban text-warning"),
    "incomplete": ("Incomplete", "fa-exclamation-triangle text-warning"),
    "deferred": ("Deferred", "fa-pause-circle text-secondary"),
    "draft": ("Draft", "fa-pause-circle text-secondary"),
    "unknown": ("Unknown", "fa-question-circle text-secondary"),
}


def _lane_status(status, detail=None, at=None):
    label, icon = LANE_STATUSES[status]
    tooltip = detail or label
    if at:
        tooltip = f"{tooltip} ({at.replace('T', ' ').replace('+00:00', ' UTC')})"
    return {"status": status, "label": label, "icon": icon, "tooltip": tooltip}


def _lane_from_steps(statuses, attempt_state):
    """One lane's status, from the statuses of its last steps in the attempt."""
    if "failed" in statuses:
        return _lane_status("failed", "A step of this lane failed")
    if "blocked" in statuses:
        return _lane_status("blocked", "An earlier step failed")
    if all(status in ("succeeded", "reused") for status in statuses):
        return _lane_status("done")
    if attempt_state == "running":
        return _lane_status("running")
    return _lane_status("incomplete", "The attempt ended before this lane finished")


def summarize_lanes(plan, attempt):
    """The status of each lane of a flowcell, for the flowcell list.

    Args:
        plan: The flowcell's row value of the plan view, or None.
        attempt: The row value of the status view for the attempt of the
            plan's current request, or None if none is recorded.

    Returns:
        None when the flowcell has no plan. Otherwise ``lanes``, a status per
        lane of the plan, and ``flowcell``, a status for every lane when the
        plan says nothing per lane (deferred, draft or not interpretable).
    """
    if plan is None:
        return None
    if plan.get("schema_version") != 1:
        return {
            "flowcell": _lane_status("unknown", "The plan cannot be interpreted"),
            "lanes": {},
        }

    lane_steps = {}
    for step_id in plan.get("last_steps") or []:
        match = LANE_STEP_ID.match(step_id)
        if match:
            lane_steps.setdefault(match["lane"], []).append(step_id)

    if not lane_steps:
        return {"flowcell": _lane_status("deferred", plan.get("reason")), "lanes": {}}
    if plan.get("status") == "draft":
        return {
            "flowcell": _lane_status("draft", "Planned, but not approved to run"),
            "lanes": {},
        }
    if plan.get("status") != "approved":
        return {"flowcell": _lane_status("unknown"), "lanes": {}}

    if attempt is None:
        if plan.get("run_token") != plan.get("executed_run_token"):
            queued = _lane_status(
                "queued", "Waiting to start", plan.get("run_requested_at")
            )
            return {"flowcell": None, "lanes": {lane: queued for lane in lane_steps}}
        return {
            "flowcell": _lane_status("unknown", "No record of the latest run"),
            "lanes": {},
        }

    return {
        "flowcell": None,
        "lanes": {
            lane: _lane_from_steps(
                [attempt.get("steps", {}).get(step_id) for step_id in step_ids],
                attempt.get("state"),
            )
            for lane, step_ids in lane_steps.items()
        },
    }


def lane_statuses(cloudant, flowcell_ids):
    """The lane statuses of many flowcells, read through two StatusDB views.

    The views serve, keyed by flowcell, the run request and last steps of the
    demux realm's plan, and the step statuses of its latest attempt.

    Args:
        cloudant: The StatusDB client.
        flowcell_ids: The flowcell IDs, without the position.

    Returns:
        dict: For each flowcell with a plan, what summarize_lanes gives.
    """
    keys = sorted(set(flowcell_ids))
    if not keys:
        return {}

    plan_rows = cloudant.post_view(
        db="yggdrasil_plans",
        ddoc="demux",
        view="run_request_by_flowcell",
        keys=keys,
    ).get_result()["rows"]
    plans = {
        row["key"]: row["value"]
        for row in plan_rows
        if row["id"] == plan_id_for(row["key"])
    }

    status_rows = cloudant.post_view(
        db="yggdrasil_ops",
        ddoc="demux",
        view="step_status_by_flowcell",
        keys=keys,
    ).get_result()["rows"]
    # An attempt counts only when it ran the plan's current request. Status
    # documents stored under IDs of earlier Yggdrasil versions are left out.
    attempts = {}
    for row in status_rows:
        plan = plans.get(row["key"])
        attempt = row["value"]
        if row["id"] != status_id_for(row["key"]):
            continue
        if plan and (attempt.get("plan_generation"), attempt.get("run_token")) == (
            plan.get("plan_generation"),
            plan.get("run_token"),
        ):
            attempts[row["key"]] = attempt

    return {
        flowcell_id: summarize_lanes(plan, attempts.get(flowcell_id))
        for flowcell_id, plan in plans.items()
    }


class DemuxPlanDataHandler(SafeHandler):
    """Serves the demultiplexing plan and its execution status for a flowcell.

    Loaded through /api/v1/demux_plans/([^/]*)$
    """

    def _get_document(self, db, doc_id):
        """The stored document, or the reader's MISSING when there is none."""
        try:
            return self.application.cloudant.get_document(
                db=db, doc_id=doc_id
            ).get_result()
        except ApiException as e:
            if e.status_code == 404:
                return MISSING
            raise

    def _get_snapshot(self, snapshot_id):
        # A status document that cannot be read does not hide the plan
        try:
            return self._get_document("yggdrasil_ops", snapshot_id)
        except ApiException:
            return UNAVAILABLE

    def get(self, flowcell_id):
        try:
            plan_body = self._get_document("yggdrasil_plans", plan_id_for(flowcell_id))
        except ApiException as e:
            self.set_status(500)
            self.write({"error": f"Database error: {str(e)}"})
            return

        self.write(summarize_plan(flowcell_id, plan_body, self._get_snapshot))
