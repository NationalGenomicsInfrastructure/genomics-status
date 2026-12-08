"""Tests for the demultiplexing plan API used by the flowcell page.

The handler reads two Yggdrasil documents, the plan document and its
plan_status snapshot, through Yggdrasil's shared reader and summarizes them
for the Demultiplexing tab.
"""

import copy
import unittest
from unittest.mock import MagicMock

import tornado.web
from ibm_cloud_sdk_core.api_exception import ApiException
from tornado.escape import json_decode
from tornado.testing import AsyncHTTPTestCase

from status.demux_plans import (
    DemuxPlanDataHandler,
    plan_id_for,
)

FLOWCELL_ID = "B98QWERTY6"
PLAN_ID = plan_id_for(FLOWCELL_ID)
SNAPSHOT_ID = f"flowcell-{FLOWCELL_ID}:plan_status:dmx_realm:{PLAN_ID}"
GENERATION = "bc04659958624745bba93de39e290c72"
EXECUTION_ID = "20261119T115732177457Z_4c69"
SCOPE = {"kind": "flowcell", "id": FLOWCELL_ID}

STEPS = [
    ("validate_runfolder", []),
    ("lane_1__clean_lane", ["validate_runfolder"]),
    ("lane_1_settings_0__execute_demux", ["lane_1__clean_lane"]),
    ("lane_1_settings_0__upload_results", ["lane_1_settings_0__execute_demux"]),
]
STEP_IDS = [step_id for step_id, _ in STEPS]


def _plan_document():
    """An approved plan whose first request has not run yet."""
    return {
        "_id": PLAN_ID,
        "schema_version": 1,
        "realm": "dmx_realm",
        "scope": dict(SCOPE),
        "status": "approved",
        "plan": {
            "plan_id": PLAN_ID,
            "realm": "dmx_realm",
            "scope": dict(SCOPE),
            "steps": [
                {
                    "step_id": step_id,
                    "name": step_id.title(),
                    "fn_ref": f"demux_realm.steps.{step_id.split('__')[-1]}",
                    "params": {},
                    "deps": deps,
                    "scope": {},
                    "inputs": {},
                    "outputs": {},
                }
                for step_id, deps in STEPS
            ],
            "failure_policy": "continue_independent",
        },
        "preview": {"status": "ready", "hpc_runfolder_path": "/work/run"},
        "plan_generation": GENERATION,
        "run_token": 0,
        "executed_run_token": -1,
        "execution_authority": "daemon",
        "execution_owner": None,
        "created_at": "2026-11-19T10:41:42Z",
        "updated_at": "2026-11-19T10:41:42Z",
        "notes": "Ready for demultiplexing.",
    }


def _snapshot_step(step_id, state, outcome, **fields):
    return {
        "step_name": step_id.title(),
        "state": state,
        "outcome": outcome,
        "run_id": None,
        "fingerprint": None,
        "progress": None,
        "artifacts": [],
        "metrics": {},
        "job": None,
        "ts": "2026-11-19T11:57:32Z",
        "error": None,
        "direct_blockers": [],
        "failed_ancestors": [],
        **fields,
    }


def _snapshot(attempt, states):
    return {
        "_id": SNAPSHOT_ID,
        "schema_version": 1,
        "type": "plan_status",
        "realm": "dmx_realm",
        "plan_id": PLAN_ID,
        "scope": dict(SCOPE),
        "projection": "attempt",
        "attempt": {
            "execution_id": EXECUTION_ID,
            "plan_generation": GENERATION,
            "run_token": 0,
            "failure_policy": "continue_independent",
            "execution_authority": "daemon",
            "execution_owner": None,
            "started_at": "2026-11-19T11:57:32Z",
            **attempt,
        },
        "steps": {
            step_id: _snapshot_step(step_id, *state)
            if isinstance(state, tuple)
            else state
            for step_id, state in zip(STEP_IDS, states)
        },
        "updated_at": "2026-11-19T11:57:34Z",
    }


def _running_snapshot():
    """The first lane is being cleaned while the attempt is still running."""
    return _snapshot(
        {
            "state": "running",
            "ended_at": None,
            "termination_reason": None,
            "outcome": None,
            "is_drained": None,
            "counts": None,
            "diagnostic": None,
        },
        [
            ("step.succeeded", "succeeded"),
            ("step.started", None),
            ("pending", None),
            ("pending", None),
        ],
    )


FAILURE = {
    "step_id": "lane_1__clean_lane",
    "error": "'PosixPath' object has no attribute 'walk'",
    "kind": "permanent",
    "code": None,
    "advice": None,
    "error_type": "AttributeError",
}
COUNTS = {"succeeded": 1, "reused": 0, "failed": 1, "blocked": 2, "unreached": 0}
ENDING = {
    "ended_at": "2026-11-19T11:59:18Z",
    "termination_reason": "completed",
    "outcome": "failed",
    "is_drained": True,
    "counts": COUNTS,
    "diagnostic": None,
}


def _finalize(plan_document):
    """Record the failed result of request 0 on the plan document."""
    identity = {
        "execution_id": EXECUTION_ID,
        "plan_id": PLAN_ID,
        "plan_generation": GENERATION,
        "run_token": 0,
        "failure_policy": "continue_independent",
        "outcome": "failed",
        "termination_reason": "completed",
    }
    plan_document["executed_run_token"] = 0
    plan_document["last_executed_at"] = "2026-11-19T11:59:18Z"
    plan_document["last_finalized_execution"] = {
        **identity,
        "finalized_at": "2026-11-19T11:59:18Z",
        "report": {
            **identity,
            "started_at": "2026-11-19T11:57:32Z",
            "ended_at": "2026-11-19T11:59:18Z",
            "is_drained": True,
            "step_ids": STEP_IDS,
            "step_outcomes": {
                "validate_runfolder": "succeeded",
                "lane_1__clean_lane": "failed",
                "lane_1_settings_0__execute_demux": "blocked",
                "lane_1_settings_0__upload_results": "blocked",
            },
            "unreached_step_ids": [],
            "failures": {"lane_1__clean_lane": FAILURE},
            "direct_blockers": {
                "lane_1_settings_0__execute_demux": ["lane_1__clean_lane"],
                "lane_1_settings_0__upload_results": [
                    "lane_1_settings_0__execute_demux"
                ],
            },
            "failed_ancestors": {
                "lane_1_settings_0__execute_demux": ["lane_1__clean_lane"],
                "lane_1_settings_0__upload_results": ["lane_1__clean_lane"],
            },
            "diagnostic": None,
            "publication_failure": None,
            "counts": COUNTS,
        },
    }
    return plan_document


def _finished_snapshot():
    """The attempt ended after the first lane failed its clean-up."""
    return _snapshot(
        {"state": "finished", **ENDING},
        [
            ("step.succeeded", "succeeded"),
            _snapshot_step(
                "lane_1__clean_lane", "step.failed", "failed", error=FAILURE
            ),
            _snapshot_step(
                "lane_1_settings_0__execute_demux",
                "step.blocked",
                "blocked",
                direct_blockers=["lane_1__clean_lane"],
                failed_ancestors=["lane_1__clean_lane"],
            ),
            _snapshot_step(
                "lane_1_settings_0__upload_results",
                "step.blocked",
                "blocked",
                direct_blockers=["lane_1_settings_0__execute_demux"],
                failed_ancestors=["lane_1__clean_lane"],
            ),
        ],
    )


class TestDemuxPlanIds(unittest.TestCase):
    def test_plan_id_follows_the_demux_realm(self):
        self.assertEqual(plan_id_for("B98QWERTY6"), "dmx_realm:B98QWERTY6:demux")


class TestDemuxPlanDataHandler(AsyncHTTPTestCase):
    def get_app(self):
        return tornado.web.Application(
            [(r"/api/v1/demux_plans/([^/]*)$", DemuxPlanDataHandler)]
        )

    def setUp(self):
        super().setUp()
        self._app.cloudant = MagicMock()
        self._app.gs_globals = {}
        self._app.test_mode = True
        self.documents = {}
        self.database_errors = {}

        def get_document(db, doc_id):
            if db in self.database_errors:
                raise self.database_errors[db]
            if (db, doc_id) not in self.documents:
                raise ApiException(404, message="missing")
            result = MagicMock()
            result.get_result.return_value = copy.deepcopy(self.documents[db, doc_id])
            return result

        self._app.cloudant.get_document.side_effect = get_document

    def _store(self, plan_document=None, snapshot=None):
        if plan_document is not None:
            self.documents["yggdrasil_plans", plan_document["_id"]] = plan_document
        if snapshot is not None:
            self.documents["yggdrasil_ops", snapshot["_id"]] = snapshot

    def _get(self, flowcell_id=FLOWCELL_ID):
        response = self.fetch(f"/api/v1/demux_plans/{flowcell_id}")
        return response, json_decode(response.body)

    def _steps(self, body):
        return {step["step_id"]: step for step in body["steps"]}

    def test_flowcell_without_plan(self):
        response, body = self._get()
        self.assertEqual(response.code, 200)
        self.assertFalse(body["found"])
        self.assertEqual(body["plan_id"], PLAN_ID)

    def test_database_error(self):
        self.database_errors["yggdrasil_plans"] = ApiException(500, message="down")
        response, body = self._get()
        self.assertEqual(response.code, 500)
        self.assertIn("Database error", body["error"])

    def test_unreadable_status_document_does_not_hide_the_plan(self):
        self._store(_plan_document())
        self.database_errors["yggdrasil_ops"] = ApiException(500, message="down")
        response, body = self._get()
        self.assertEqual(response.code, 200)
        self.assertEqual(body["request"], {"state": "pending", "outcome": None})
        self.assertIsNone(body["attempt"])
        self.assertEqual(body["observation"], "observation_unavailable")

    def test_approved_plan_without_attempt_is_pending(self):
        self._store(_plan_document())
        response, body = self._get()
        self.assertEqual(response.code, 200)
        self.assertTrue(body["found"])
        self.assertEqual(body["request"], {"state": "pending", "outcome": None})
        self.assertIsNone(body["attempt"])
        self.assertEqual(body["observation"], "no_observation")
        self.assertEqual([step["display"] for step in body["steps"]], [None] * 4)
        self.assertEqual(body["plan"]["created_at"], "2026-11-19T10:41:42+00:00")
        self.assertEqual(body["preview"]["hpc_runfolder_path"], "/work/run")

    def test_steps_are_grouped_by_lane_and_settings(self):
        self._store(_plan_document())
        steps = self._steps(self._get()[1])
        shared = steps["validate_runfolder"]
        self.assertEqual((shared["lane"], shared["settings"]), (None, None))
        self.assertEqual(shared["short_name"], "validate_runfolder")
        self.assertEqual(shared["fn_ref"], "demux_realm.steps.validate_runfolder")
        lane = steps["lane_1__clean_lane"]
        self.assertEqual((lane["lane"], lane["settings"]), ("1", None))
        self.assertEqual(lane["short_name"], "clean_lane")
        self.assertEqual(lane["deps"], ["validate_runfolder"])
        branch = steps["lane_1_settings_0__execute_demux"]
        self.assertEqual((branch["lane"], branch["settings"]), ("1", "0"))
        self.assertEqual(branch["short_name"], "execute_demux")

    def test_running_attempt_shows_the_started_step(self):
        self._store(_plan_document(), _running_snapshot())
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "running", "outcome": None})
        self.assertEqual(body["attempt"]["relation"], "current")
        self.assertEqual(body["attempt"]["state"], "running")
        self.assertEqual(body["snapshot_id"], SNAPSHOT_ID)
        steps = self._steps(body)
        self.assertEqual(steps["validate_runfolder"]["display"], "succeeded")
        self.assertEqual(steps["lane_1__clean_lane"]["display"], "started")
        self.assertEqual(steps["lane_1__clean_lane"]["state"], "step.started")
        self.assertEqual(
            steps["lane_1_settings_0__execute_demux"]["display"], "pending"
        )

    def test_finished_request_reports_outcome_and_error(self):
        self._store(_finalize(_plan_document()), _finished_snapshot())
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "finished", "outcome": "failed"})
        self.assertEqual(body["attempt"]["outcome"], "failed")
        self.assertEqual(body["attempt"]["termination_reason"], "completed")
        steps = self._steps(body)
        failed = steps["lane_1__clean_lane"]
        self.assertEqual(failed["display"], "failed")
        self.assertEqual(failed["error"]["error"], FAILURE["error"])
        self.assertEqual(failed["error"]["error_type"], "AttributeError")
        self.assertEqual(failed["error"]["kind"], "permanent")
        blocked = steps["lane_1_settings_0__upload_results"]
        self.assertEqual(blocked["display"], "blocked")
        self.assertEqual(blocked["failed_ancestors"], ["lane_1__clean_lane"])

    def test_status_document_is_looked_up_by_the_readers_id(self):
        # Yggdrasil before 0.6.0 stored it under "fc-<flowcell>:..."
        old = _finished_snapshot()
        old["_id"] = f"fc-{FLOWCELL_ID}:plan_status:dmx_realm:{PLAN_ID}"
        self._store(_finalize(_plan_document()), old)
        body = self._get()[1]
        self.assertIsNone(body["attempt"])
        self.assertEqual(body["observation"], "no_observation")
        # The plan document alone still gives the request's outcome
        self.assertEqual(body["request"], {"state": "finished", "outcome": "failed"})

    def test_rerun_request_keeps_the_earlier_attempt(self):
        plan_document = _finalize(_plan_document())
        plan_document["run_token"] = 1
        self._store(plan_document, _finished_snapshot())
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "pending", "outcome": None})
        self.assertEqual(body["attempt"]["relation"], "earlier_request")
        self.assertEqual(self._steps(body)["lane_1__clean_lane"]["display"], "failed")

    def test_attempt_of_a_regenerated_plan_gives_no_step_states(self):
        plan_document = _plan_document()
        plan_document["plan_generation"] = "a-newer-generation"
        self._store(plan_document, _finished_snapshot())
        body = self._get()[1]
        self.assertEqual(body["attempt"]["relation"], "other_generation")
        self.assertEqual([step["display"] for step in body["steps"]], [None] * 4)

    def test_outcome_of_another_request_is_not_reported(self):
        plan_document = _finalize(_plan_document())
        plan_document["run_token"] = 1
        plan_document["executed_run_token"] = 1
        self._store(plan_document)
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "finished", "outcome": None})

    def test_draft_is_not_approved(self):
        plan_document = _plan_document()
        plan_document["status"] = "draft"
        self._store(plan_document)
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "draft", "outcome": None})

    def test_unknown_status_is_not_guessed(self):
        plan_document = _plan_document()
        plan_document["status"] = "pending"
        self._store(plan_document)
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "unknown", "outcome": None})

    def test_invalid_tokens(self):
        plan_document = _plan_document()
        plan_document["executed_run_token"] = 4
        self._store(plan_document)
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "invalid", "outcome": None})

    def test_deferred_plan_has_no_steps(self):
        plan_document = _plan_document()
        plan_document["status"] = "draft"
        plan_document["plan"]["steps"] = []
        plan_document["preview"] = {"status": "deferred", "reason": "No run folder."}
        self._store(plan_document)
        body = self._get()[1]
        self.assertEqual(body["request"], {"state": "no_steps", "outcome": None})
        self.assertEqual(body["preview"]["status"], "deferred")
        self.assertEqual(body["preview"]["reason"], "No run folder.")
        self.assertEqual(body["steps"], [])

    def test_unsupported_plan_version_is_not_interpreted(self):
        plan_document = _plan_document()
        plan_document["schema_version"] = 2
        self._store(plan_document, _running_snapshot())
        body = self._get()[1]
        self.assertTrue(body["found"])
        self.assertFalse(body["usable"])
        self.assertEqual(body["version_state"], "unsupported")
        self.assertEqual(body["schema_version"], 2)
        self.assertEqual(body["unusable_reason"], "unsupported_document")
        self.assertNotIn("request", body)
        self.assertNotIn("steps", body)

    def test_unsupported_snapshot_version_is_not_interpreted(self):
        snapshot = _running_snapshot()
        snapshot["schema_version"] = 2
        self._store(_plan_document(), snapshot)
        body = self._get()[1]
        self.assertIsNone(body["attempt"])
        self.assertEqual(body["observation"], "observation_inspect_only")
        self.assertEqual(body["request"], {"state": "pending", "outcome": None})

    def test_a_bad_timestamp_is_shown_as_recorded(self):
        snapshot = _running_snapshot()
        snapshot["steps"]["lane_1__clean_lane"]["ts"] = "yesterday"
        self._store(_plan_document(), snapshot)
        body = self._get()[1]
        step = self._steps(body)["lane_1__clean_lane"]
        self.assertEqual(step["display"], "started")
        self.assertEqual(step["ts"], "yesterday")
