"""Read-only view of the demultiplexing plan Yggdrasil holds for a flowcell.

The demux realm (``dmx_realm``) keeps one plan per flowcell. Two documents
describe it, both part of Yggdrasil's document contract:

- the plan document in ``yggdrasil_plans``: the steps, the approval status and
  the result of the last finalized request;
- the ``plan_status`` snapshot in ``yggdrasil_ops``: the latest observed
  attempt and the state of each step, updated while the plan runs.

The contract ships no reader, so the rules are applied here: only
``schema_version`` 1 is interpreted, unknown fields are ignored and unknown
vocabulary values are passed on as recorded.
"""

import re

from ibm_cloud_sdk_core.api_exception import ApiException

from status.util import SafeHandler

REALM = "dmx_realm"
PLANS_DB = "yggdrasil_plans"
OPS_DB = "yggdrasil_ops"
SUPPORTED_SCHEMA_VERSION = 1

# Step IDs of the demux realm: "lane_<lane>__<step>" for lane steps and
# "lane_<lane>_settings_<index>__<step>" for the steps of one settings branch.
LANE_STEP_ID = re.compile(
    r"^lane_(?P<lane>.+?)(?:_settings_(?P<settings>\d+))?__(?P<step>.+)$"
)

PLAN_FIELDS = (
    "status",
    "run_token",
    "executed_run_token",
    "plan_generation",
    "execution_authority",
    "created_at",
    "updated_at",
    "approved_at",
    "approved_by",
    "run_requested_at",
    "run_requested_by",
    "last_executed_at",
    "notes",
)
PREVIEW_FIELDS = ("status", "reason", "runfolder_id", "hpc_runfolder_path")
STEP_STATUS_FIELDS = (
    "state",
    "outcome",
    "ts",
    "progress",
    "run_id",
    "error",
    "direct_blockers",
    "failed_ancestors",
    "metrics",
    "artifacts",
)


def normalize_flowcell_id(flowcell_id):
    """The flowcell ID as the demux realm writes it in plan IDs and scopes."""
    if flowcell_id.startswith("ASC"):
        return flowcell_id[1:]
    return flowcell_id


def plan_id_for(flowcell_id):
    return f"{REALM}:{flowcell_id}:demux"


def snapshot_id_for(flowcell_id):
    return f"fc-{flowcell_id}:plan_status:{REALM}:{plan_id_for(flowcell_id)}"


def version_state(doc):
    """Whether the document belongs to the schema family this reader knows."""
    if "schema_version" not in doc:
        return "unversioned"
    version = doc["schema_version"]
    if isinstance(version, int) and not isinstance(version, bool):
        if version == SUPPORTED_SCHEMA_VERSION:
            return "supported"
    return "unsupported"


def _is_token(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def request_state(plan_doc, attempt):
    """Where the plan's latest run request stands.

    The plan document's status only records approval. Whether the request has
    run is read from the execution tokens, and how it ended from
    last_finalized_execution, which must belong to the same request.
    """
    steps = _as_dict(plan_doc.get("plan")).get("steps")
    if not steps:
        return {"state": "no_steps", "outcome": None}

    run_token = plan_doc.get("run_token")
    executed_run_token = plan_doc.get("executed_run_token")
    if (
        not _is_token(run_token)
        or not _is_token(executed_run_token)
        or executed_run_token > run_token
    ):
        return {"state": "invalid", "outcome": None}

    status = plan_doc.get("status")
    if status == "draft":
        return {"state": "draft", "outcome": None}
    if status != "approved":
        return {"state": "unknown", "outcome": None}

    if run_token > executed_run_token:
        if (
            attempt
            and attempt.get("relation") == "current"
            and attempt.get("state") == "running"
        ):
            return {"state": "running", "outcome": None}
        return {"state": "pending", "outcome": None}

    finalized = _as_dict(plan_doc.get("last_finalized_execution"))
    outcome = (
        finalized.get("outcome") if finalized.get("run_token") == run_token else None
    )
    return {"state": "finished", "outcome": outcome}


def summarize_attempt(plan_doc, snapshot):
    """The snapshot's attempt, with how it relates to the plan document."""
    if snapshot is None or version_state(snapshot) != "supported":
        return None
    attempt = snapshot.get("attempt")
    if not isinstance(attempt, dict):
        return None

    if attempt.get("plan_generation") != plan_doc.get("plan_generation"):
        relation = "other_generation"
    elif attempt.get("run_token") != plan_doc.get("run_token"):
        relation = "earlier_request"
    else:
        relation = "current"
    return {**attempt, "relation": relation, "updated_at": snapshot.get("updated_at")}


def _step_status_from_report(step_id, report):
    """A step's status as the attempt report of the finalized request holds it."""
    failure = _as_dict(report.get("failures")).get(step_id)
    outcome = _as_dict(report.get("step_outcomes")).get(step_id)
    state = None
    if outcome is None and step_id in (report.get("unreached_step_ids") or []):
        state = "unreached"
    return {
        "state": state,
        "outcome": outcome,
        "error": failure,
        "direct_blockers": _as_dict(report.get("direct_blockers")).get(step_id, []),
        "failed_ancestors": _as_dict(report.get("failed_ancestors")).get(step_id, []),
    }


def step_display(status):
    """One word for a step: its outcome, else what its state says."""
    outcome = status.get("outcome")
    if outcome is not None:
        return outcome
    state = status.get("state")
    if isinstance(state, str) and state.startswith("step."):
        # The latest event of a step that has no outcome yet
        return "running"
    return state


def summarize_steps(plan_doc, snapshot, attempt):
    """The plan's steps in plan order, each with its status where one is known.

    Statuses come from the snapshot when its attempt ran this generation of the
    plan, since the steps are then the same. Without one they come from the
    report of the finalized request, when that belongs to this generation.
    """
    steps = _as_dict(plan_doc.get("plan")).get("steps")
    if not isinstance(steps, list):
        steps = []

    source = None
    snapshot_steps = {}
    report = {}
    if attempt and attempt["relation"] != "other_generation":
        source = "snapshot"
        snapshot_steps = _as_dict(snapshot.get("steps"))
    else:
        finalized = _as_dict(plan_doc.get("last_finalized_execution"))
        if finalized.get("plan_generation") == plan_doc.get(
            "plan_generation"
        ) and isinstance(finalized.get("report"), dict):
            source = "report"
            report = finalized["report"]

    summarized = []
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("step_id"), str):
            continue
        step_id = step["step_id"]
        entry = {
            "step_id": step_id,
            "name": step.get("name"),
            "fn_ref": step.get("fn_ref"),
            "deps": [dep for dep in step.get("deps") or [] if isinstance(dep, str)],
            "lane": None,
            "settings": None,
            "short_name": step_id,
        }
        match = LANE_STEP_ID.match(step_id)
        if match:
            entry["lane"] = match.group("lane")
            entry["settings"] = match.group("settings")
            entry["short_name"] = match.group("step")

        if source == "snapshot":
            status = _as_dict(snapshot_steps.get(step_id))
            status = {field: status.get(field) for field in STEP_STATUS_FIELDS}
        elif source == "report":
            status = _step_status_from_report(step_id, report)
        else:
            status = {}
        entry.update(status)
        entry["display"] = step_display(status)
        summarized.append(entry)
    return source, summarized


def summarize_plan(flowcell_id, plan_doc, snapshot):
    """Everything the demultiplexing tab shows for one flowcell."""
    summary = {
        "flowcell_id": flowcell_id,
        "plan_id": plan_id_for(flowcell_id),
        "found": plan_doc is not None,
    }
    if plan_doc is None:
        return summary

    summary["version_state"] = version_state(plan_doc)
    summary["schema_version"] = plan_doc.get("schema_version")
    if summary["version_state"] != "supported":
        # Outside the supported family the document is shown, not interpreted
        summary["raw_plan"] = plan_doc
        return summary

    plan = _as_dict(plan_doc.get("plan"))
    preview = _as_dict(plan_doc.get("preview"))
    finalized = _as_dict(plan_doc.get("last_finalized_execution"))

    attempt = summarize_attempt(plan_doc, snapshot)
    steps_source, steps = summarize_steps(plan_doc, snapshot, attempt)

    summary["plan"] = {field: plan_doc.get(field) for field in PLAN_FIELDS}
    summary["plan"]["failure_policy"] = plan.get("failure_policy")
    summary["preview"] = {field: preview.get(field) for field in PREVIEW_FIELDS}
    summary["last_finalized_execution"] = {
        key: value for key, value in finalized.items() if key != "report"
    } or None
    summary["snapshot_version_state"] = (
        version_state(snapshot) if snapshot is not None else None
    )
    summary["attempt"] = attempt
    summary["request"] = request_state(plan_doc, attempt)
    summary["steps_source"] = steps_source
    summary["steps"] = steps
    return summary


class DemuxPlanDataHandler(SafeHandler):
    """Serves the demultiplexing plan and its execution status for a flowcell.

    Loaded through /api/v1/demux_plans/([^/]*)$
    """

    def _get_document(self, db, doc_id):
        try:
            return self.application.cloudant.get_document(
                db=db, doc_id=doc_id
            ).get_result()
        except ApiException as e:
            if e.status_code == 404:
                return None
            raise

    def get(self, flowcell_id):
        flowcell_id = normalize_flowcell_id(flowcell_id)
        try:
            plan_doc = self._get_document(PLANS_DB, plan_id_for(flowcell_id))
            snapshot = None
            if plan_doc is not None:
                snapshot = self._get_document(OPS_DB, snapshot_id_for(flowcell_id))
        except ApiException as e:
            self.set_status(500)
            self.write({"error": f"Database error: {str(e)}"})
            return

        self.write(summarize_plan(flowcell_id, plan_doc, snapshot))
