"""Tests for the demultiplexing plan API used by the flowcell page.

The handler reads two Yggdrasil documents by ID, the plan document and its
plan_status snapshot, and summarizes them for the Demultiplexing tab.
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
    normalize_flowcell_id,
    plan_id_for,
    snapshot_id_for,
)

FLOWCELL_ID = "B98QWERTY6"
GENERATION = "bc04659958624745bba93de39e290c72"
EXECUTION_ID = "20261119T115732177457Z_4c69"

STEPS = [
    ("validate_runfolder", []),
    ("lane_1__clean_lane", ["validate_runfolder"]),
    ("lane_1_settings_0__execute_demux", ["lane_1__clean_lane"]),
    ("lane_1_settings_0__upload_results", ["lane_1_settings_0__execute_demux"]),
]


def _plan_document():
    """An approved plan whose first request has not run yet."""
    return {
        "_id": plan_id_for(FLOWCELL_ID),
        "schema_version": 1,
        "realm": "dmx_realm",
        "scope": {"kind": "flowcell", "id": FLOWCELL_ID},
        "status": "approved",
        "plan_generation": GENERATION,
        "run_token": 0,
        "executed_run_token": -1,
        "execution_authority": "daemon",
        "created_at": "2026-11-19T10:41:42Z",
        "updated_at": "2026-11-19T10:41:42Z",
        "notes": "Ready for demultiplexing.",
        "preview": {"status": "ready", "hpc_runfolder_path": "/work/run"},
        "plan": {
            "plan_id": plan_id_for(FLOWCELL_ID),
            "failure_policy": "continue_independent",
            "steps": [
                {"step_id": step_id, "name": step_id.title(), "deps": deps}
                for step_id, deps in STEPS
            ],
        },
    }


def _snapshot_step(state, outcome, **fields):
    return {
        "state": state,
        "outcome": outcome,
        "ts": "2026-11-19T11:57:32Z",
        "error": None,
        "direct_blockers": [],
        "failed_ancestors": [],
        "metrics": {},
        "artifacts": [],
        **fields,
    }


def _running_snapshot():
    """The first lane failed its clean-up while the attempt is still running."""
    return {
        "_id": snapshot_id_for(FLOWCELL_ID),
        "schema_version": 1,
        "type": "plan_status",
        "projection": "attempt",
        "attempt": {
            "execution_id": EXECUTION_ID,
            "plan_generation": GENERATION,
            "run_token": 0,
            "started_at": "2026-11-19T11:57:32Z",
            "state": "running",
            "ended_at": None,
            "outcome": None,
        },
        "steps": {
            "validate_runfolder": _snapshot_step("step.succeeded", "succeeded"),
            "lane_1__clean_lane": _snapshot_step("step.started", None),
            "lane_1_settings_0__execute_demux": _snapshot_step("pending", None),
            "lane_1_settings_0__upload_results": _snapshot_step("pending", None),
        },
        "updated_at": "2026-11-19T11:57:34Z",
    }


FAILURE = {
    "step_id": "lane_1__clean_lane",
    "error": "'PosixPath' object has no attribute 'walk'",
    "kind": "permanent",
    "code": None,
    "advice": None,
    "error_type": "AttributeError",
}


def _finalize(plan_document):
    """Record the failed result of request 0 on the plan document."""
    plan_document["executed_run_token"] = 0
    plan_document["last_executed_at"] = "2026-11-19T11:59:18Z"
    plan_document["last_finalized_execution"] = {
        "execution_id": EXECUTION_ID,
        "plan_generation": GENERATION,
        "run_token": 0,
        "outcome": "failed",
        "termination_reason": "completed",
        "finalized_at": "2026-11-19T11:59:18Z",
        "report": {
            "step_outcomes": {
                "validate_runfolder": "succeeded",
                "lane_1__clean_lane": "failed",
                "lane_1_settings_0__execute_demux": "blocked",
                "lane_1_settings_0__upload_results": "blocked",
            },
            "failures": {"lane_1__clean_lane": FAILURE},
            "direct_blockers": {
                "lane_1_settings_0__execute_demux": ["lane_1__clean_lane"]
            },
            "failed_ancestors": {
                "lane_1_settings_0__execute_demux": ["lane_1__clean_lane"],
                "lane_1_settings_0__upload_results": ["lane_1__clean_lane"],
            },
            "unreached_step_ids": [],
        },
    }
    return plan_document


class TestDemuxPlanIds(unittest.TestCase):
    def test_ids_follow_the_demux_realm(self):
        self.assertEqual(plan_id_for("B98QWERTY6"), "dmx_realm:B98QWERTY6:demux")
        self.assertEqual(
            snapshot_id_for("B98QWERTY6"),
            "fc-B98QWERTY6:plan_status:dmx_realm:dmx_realm:B98QWERTY6:demux",
        )

    def test_leading_a_is_dropped_only_before_sc(self):
        self.assertEqual(normalize_flowcell_id("ASC2123456-SC3"), "SC2123456-SC3")
        self.assertEqual(normalize_flowcell_id("A12GGASZR5"), "A12GGASZR5")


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
        self.database_error = None

        def get_document(db, doc_id):
            if self.database_error is not None:
                raise self.database_error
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
        self.assertEqual(body["plan_id"], plan_id_for(FLOWCELL_ID))

    def test_database_error(self):
        self.database_error = ApiException(503, message="unavailable")
        response, body = self._get()
        self.assertEqual(response.code, 500)
        self.assertIn("error", body)

    def test_approved_plan_without_attempt_is_pending(self):
        self._store(_plan_document())
        _, body = self._get()
        self.assertEqual(body["request"], {"state": "pending", "outcome": None})
        self.assertIsNone(body["attempt"])
        self.assertIsNone(body["steps_source"])
        self.assertEqual(
            [step["step_id"] for step in body["steps"]], [s for s, _ in STEPS]
        )
        self.assertTrue(all(step["display"] is None for step in body["steps"]))

    def test_steps_are_grouped_by_lane_and_settings(self):
        self._store(_plan_document())
        _, body = self._get()
        steps = self._steps(body)
        shared = steps["validate_runfolder"]
        self.assertEqual((shared["lane"], shared["settings"]), (None, None))
        self.assertEqual(shared["short_name"], "validate_runfolder")
        lane = steps["lane_1__clean_lane"]
        self.assertEqual((lane["lane"], lane["settings"]), ("1", None))
        self.assertEqual(lane["short_name"], "clean_lane")
        branch = steps["lane_1_settings_0__execute_demux"]
        self.assertEqual((branch["lane"], branch["settings"]), ("1", "0"))
        self.assertEqual(branch["short_name"], "execute_demux")
        self.assertEqual(branch["deps"], ["lane_1__clean_lane"])

    def test_running_attempt_shows_the_running_step(self):
        self._store(_plan_document(), _running_snapshot())
        _, body = self._get()
        self.assertEqual(body["request"]["state"], "running")
        self.assertEqual(body["attempt"]["relation"], "current")
        self.assertEqual(body["attempt"]["updated_at"], "2026-11-19T11:57:34Z")
        self.assertEqual(body["steps_source"], "snapshot")
        steps = self._steps(body)
        self.assertEqual(steps["validate_runfolder"]["display"], "succeeded")
        self.assertEqual(steps["lane_1__clean_lane"]["display"], "running")
        self.assertEqual(steps["lane_1__clean_lane"]["state"], "step.started")
        self.assertEqual(
            steps["lane_1_settings_0__execute_demux"]["display"], "pending"
        )

    def test_finished_request_reports_outcome_and_error(self):
        snapshot = _running_snapshot()
        snapshot["attempt"].update(state="finished", outcome="failed")
        snapshot["steps"]["lane_1__clean_lane"] = _snapshot_step(
            "step.failed", "failed", error=FAILURE
        )
        snapshot["steps"]["lane_1_settings_0__execute_demux"] = _snapshot_step(
            "step.blocked", "blocked", failed_ancestors=["lane_1__clean_lane"]
        )
        self._store(_finalize(_plan_document()), snapshot)
        _, body = self._get()
        self.assertEqual(body["request"], {"state": "finished", "outcome": "failed"})
        self.assertNotIn("report", body["last_finalized_execution"])
        steps = self._steps(body)
        self.assertEqual(steps["lane_1__clean_lane"]["display"], "failed")
        self.assertEqual(steps["lane_1__clean_lane"]["error"], FAILURE)
        self.assertEqual(
            steps["lane_1_settings_0__execute_demux"]["failed_ancestors"],
            ["lane_1__clean_lane"],
        )

    def test_report_is_used_when_there_is_no_snapshot(self):
        self._store(_finalize(_plan_document()))
        _, body = self._get()
        self.assertEqual(body["steps_source"], "report")
        steps = self._steps(body)
        self.assertEqual(steps["lane_1__clean_lane"]["display"], "failed")
        self.assertEqual(steps["lane_1__clean_lane"]["error"], FAILURE)
        self.assertEqual(
            steps["lane_1_settings_0__upload_results"]["display"], "blocked"
        )
        self.assertEqual(
            steps["lane_1_settings_0__upload_results"]["failed_ancestors"],
            ["lane_1__clean_lane"],
        )

    def test_rerun_request_keeps_the_earlier_attempt(self):
        plan_document = _finalize(_plan_document())
        plan_document["run_token"] = 1
        snapshot = _running_snapshot()
        snapshot["attempt"].update(state="finished", outcome="failed")
        self._store(plan_document, snapshot)
        _, body = self._get()
        self.assertEqual(body["request"], {"state": "pending", "outcome": None})
        self.assertEqual(body["attempt"]["relation"], "earlier_request")
        self.assertEqual(body["steps_source"], "snapshot")

    def test_attempt_of_a_regenerated_plan_gives_no_step_states(self):
        snapshot = _running_snapshot()
        snapshot["attempt"]["plan_generation"] = "an-earlier-generation"
        self._store(_plan_document(), snapshot)
        _, body = self._get()
        self.assertEqual(body["attempt"]["relation"], "other_generation")
        self.assertEqual(body["request"]["state"], "pending")
        self.assertIsNone(body["steps_source"])
        self.assertTrue(all(step["display"] is None for step in body["steps"]))

    def test_outcome_of_another_request_is_not_reported(self):
        plan_document = _finalize(_plan_document())
        plan_document["run_token"] = 1
        plan_document["executed_run_token"] = 1
        self._store(plan_document)
        _, body = self._get()
        self.assertEqual(body["request"], {"state": "finished", "outcome": None})

    def test_draft_is_not_approved(self):
        plan_document = _plan_document()
        plan_document["status"] = "draft"
        self._store(plan_document)
        _, body = self._get()
        self.assertEqual(body["request"]["state"], "draft")

    def test_unknown_status_is_not_guessed(self):
        plan_document = _plan_document()
        plan_document["status"] = "pending"
        self._store(plan_document)
        _, body = self._get()
        self.assertEqual(body["request"]["state"], "unknown")
        self.assertEqual(body["plan"]["status"], "pending")

    def test_invalid_tokens(self):
        for tokens in (
            {"run_token": None},
            {"run_token": True},
            {"run_token": 0, "executed_run_token": 1},
        ):
            plan_document = _plan_document()
            plan_document.update(tokens)
            self._store(plan_document)
            _, body = self._get()
            self.assertEqual(body["request"]["state"], "invalid", tokens)

    def test_deferred_plan_has_no_steps(self):
        plan_document = _plan_document()
        plan_document["status"] = "draft"
        plan_document["plan"]["steps"] = []
        plan_document["preview"] = {"status": "deferred", "reason": "Not transferred."}
        self._store(plan_document)
        _, body = self._get()
        self.assertEqual(body["request"]["state"], "no_steps")
        self.assertEqual(body["preview"]["status"], "deferred")
        self.assertEqual(body["preview"]["reason"], "Not transferred.")
        self.assertEqual(body["steps"], [])

    def test_unsupported_plan_version_is_shown_as_stored(self):
        for change in ({"schema_version": 2}, {"schema_version": "1"}, None):
            plan_document = _plan_document()
            if change is None:
                del plan_document["schema_version"]
            else:
                plan_document.update(change)
            self._store(plan_document)
            _, body = self._get()
            self.assertTrue(body["found"])
            self.assertNotEqual(body["version_state"], "supported")
            self.assertEqual(body["raw_plan"], plan_document)
            self.assertNotIn("request", body)

    def test_unsupported_snapshot_version_is_ignored(self):
        snapshot = _running_snapshot()
        snapshot["schema_version"] = 2
        self._store(_plan_document(), snapshot)
        _, body = self._get()
        self.assertEqual(body["snapshot_version_state"], "unsupported")
        self.assertIsNone(body["attempt"])
        self.assertEqual(body["request"]["state"], "pending")

    def test_asc_flowcell_id_is_normalized(self):
        _, body = self._get("ASC2123456-SC3")
        self.assertEqual(body["flowcell_id"], "SC2123456-SC3")
