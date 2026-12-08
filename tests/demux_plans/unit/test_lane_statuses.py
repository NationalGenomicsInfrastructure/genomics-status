"""Tests for the per-lane demultiplexing status shown in the flowcell list.

The statuses are read from two StatusDB views that serve, keyed by flowcell,
the run request and last steps of the demux realm's plan, and the step
statuses of its latest attempt.
"""

import unittest
from unittest.mock import MagicMock

from status.demux_plans import lane_statuses, summarize_lanes

FLOWCELL_ID = "22FCTEST"
PLAN_ID = f"dmx_realm:{FLOWCELL_ID}:demux"
STATUS_ID = f"flowcell-{FLOWCELL_ID}:plan_status:dmx_realm:{PLAN_ID}"
LAST_STEPS = [
    "upsert_x_flowcell_pre_demux",
    "lane_1_settings_0__symlink_fastqs",
    "lane_1__aggregate_illumina_stats",
    "lane_2_settings_0__symlink_fastqs",
    "lane_2__aggregate_illumina_stats",
]


def _plan(**fields):
    plan = {
        "schema_version": 1,
        "status": "approved",
        "plan_generation": "gen1",
        "run_token": 0,
        "executed_run_token": -1,
        "run_requested_at": "2026-11-22T21:25:00Z",
        "reason": None,
        "last_steps": LAST_STEPS,
    }
    plan.update(fields)
    return plan


def _attempt(state="finished", **steps):
    attempt = {
        "plan_generation": "gen1",
        "run_token": 0,
        "state": state,
        "steps": {step_id: "succeeded" for step_id in LAST_STEPS},
    }
    attempt["steps"].update(steps)
    return attempt


def _statuses(result):
    return {lane: status["status"] for lane, status in result["lanes"].items()}


class TestSummarizeLanes(unittest.TestCase):
    def test_no_plan(self):
        self.assertIsNone(summarize_lanes(None, None))

    def test_approved_plan_is_queued(self):
        result = summarize_lanes(_plan(), None)
        self.assertIsNone(result["flowcell"])
        self.assertEqual(_statuses(result), {"1": "queued", "2": "queued"})

    def test_finished_lanes_are_done(self):
        attempt = _attempt(lane_2__aggregate_illumina_stats="reused")
        result = summarize_lanes(_plan(executed_run_token=0), attempt)
        self.assertEqual(_statuses(result), {"1": "done", "2": "done"})

    def test_unfinished_lane_of_a_running_attempt_is_running(self):
        attempt = _attempt("running", lane_2__aggregate_illumina_stats="pending")
        result = summarize_lanes(_plan(), attempt)
        self.assertEqual(_statuses(result), {"1": "done", "2": "running"})

    def test_failed_and_blocked_lanes(self):
        attempt = _attempt(
            lane_1_settings_0__symlink_fastqs="failed",
            lane_2__aggregate_illumina_stats="blocked",
        )
        result = summarize_lanes(_plan(executed_run_token=0), attempt)
        self.assertEqual(_statuses(result), {"1": "failed", "2": "blocked"})

    def test_lane_of_an_interrupted_attempt_is_incomplete(self):
        attempt = _attempt("finished", lane_1__aggregate_illumina_stats="unreached")
        result = summarize_lanes(_plan(), attempt)
        self.assertEqual(_statuses(result)["1"], "incomplete")

    def test_executed_request_without_attempt_is_unknown(self):
        result = summarize_lanes(_plan(executed_run_token=0), None)
        self.assertEqual(result["flowcell"]["status"], "unknown")

    def test_deferred_plan_applies_to_every_lane(self):
        plan = _plan(status="draft", last_steps=[], reason="No run folder.")
        result = summarize_lanes(plan, None)
        self.assertEqual(result["lanes"], {})
        self.assertEqual(result["flowcell"]["status"], "deferred")
        self.assertEqual(result["flowcell"]["tooltip"], "No run folder.")

    def test_draft_plan(self):
        result = summarize_lanes(_plan(status="draft"), None)
        self.assertEqual(result["flowcell"]["status"], "draft")

    def test_unsupported_plan_is_unknown(self):
        result = summarize_lanes(_plan(schema_version=2), None)
        self.assertEqual(result["flowcell"]["status"], "unknown")


class TestLaneStatuses(unittest.TestCase):
    def _cloudant(self, plan_rows, status_rows):
        cloudant = MagicMock()

        def post_view(db, ddoc, view, keys):
            views = {
                "yggdrasil_plans": "run_request_by_flowcell",
                "yggdrasil_ops": "step_status_by_flowcell",
            }
            self.assertEqual((ddoc, view), ("demux", views[db]))
            rows = plan_rows if db == "yggdrasil_plans" else status_rows
            result = MagicMock()
            result.get_result.return_value = {
                "rows": [row for row in rows if row["key"] in keys]
            }
            return result

        cloudant.post_view.side_effect = post_view
        return cloudant

    def test_statuses_are_read_from_the_views(self):
        plan_rows = [{"id": PLAN_ID, "key": FLOWCELL_ID, "value": _plan()}]
        status_rows = [
            {
                "id": STATUS_ID,
                "key": FLOWCELL_ID,
                "value": _attempt(
                    "running", lane_2__aggregate_illumina_stats="pending"
                ),
            }
        ]
        result = lane_statuses(
            self._cloudant(plan_rows, status_rows), [FLOWCELL_ID, "OTHER"]
        )
        self.assertEqual(list(result), [FLOWCELL_ID])
        self.assertEqual(_statuses(result[FLOWCELL_ID]), {"1": "done", "2": "running"})

    def test_attempt_of_an_earlier_request_is_ignored(self):
        plan_rows = [
            {"id": PLAN_ID, "key": FLOWCELL_ID, "value": _plan(run_token=1)},
        ]
        status_rows = [{"id": STATUS_ID, "key": FLOWCELL_ID, "value": _attempt()}]
        result = lane_statuses(self._cloudant(plan_rows, status_rows), [FLOWCELL_ID])
        self.assertEqual(_statuses(result[FLOWCELL_ID]), {"1": "queued", "2": "queued"})

    def test_status_document_under_an_old_id_is_ignored(self):
        plan_rows = [{"id": PLAN_ID, "key": FLOWCELL_ID, "value": _plan()}]
        old_id = f"fc-{FLOWCELL_ID}:plan_status:dmx_realm:{PLAN_ID}"
        status_rows = [{"id": old_id, "key": FLOWCELL_ID, "value": _attempt()}]
        result = lane_statuses(self._cloudant(plan_rows, status_rows), [FLOWCELL_ID])
        self.assertEqual(_statuses(result[FLOWCELL_ID]), {"1": "queued", "2": "queued"})


if __name__ == "__main__":
    unittest.main()
