"""Tests for calculated values and overrides in demux sample info.

Each settings version holds the values calculated from LIMS and the
configuration, and the overrides an expert saved in the editor:
- an edit is stored as an override; the calculated values stay as they were
- an override equal to its calculated value, or reset with null, is removed
- Stage 2 rules apply to calculated values only, never undoing an override
- overridden indexes give new OverrideCycles, unless OverrideCycles is
  overridden too
- a reupload rebuilds the calculated values and keeps the overrides,
  flagging those whose calculated value changed
"""

import copy
import unittest
from unittest.mock import MagicMock

import tornado.web
from tornado.escape import json_decode, json_encode
from tornado.testing import AsyncHTTPTestCase

from status.demux_sample_info import DemuxSampleInfoDataHandler
from tests.demux_sample_info.conftest import setup_mock_demux_config

FLOWCELL = "TEST_FC_001"
NEW_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

CONFIG = {
    "control_patterns": ["phix"],
    "bcl_convert_settings": {
        "raw_samplesheet_settings": {
            "TrimUMI": {"default": True},
            "CreateFastqForIndexReads": {"default": False},
        }
    },
    "samplesheet_generation_rules": {
        "TrimUMI": [
            {
                "name": "no_umi",
                "conditions": {"field": "umi_config", "operator": "is_null"},
                "value": "EXCLUDE",
            }
        ]
    },
}


def _lims_sample(sample_id, index, index2, **fields):
    return {
        "flowcell_id": FLOWCELL,
        "lane": "1",
        "sample_id": sample_id,
        "sample_name": sample_id,
        "sample_ref": "hg38",
        "index": index,
        "index2": index2,
        "description": "",
        "control": "N",
        "recipe": "151-8-8-151",
        "operator": "test",
        "sample_project": "P123",
        **fields,
    }


LIMS = [
    _lims_sample("P123_101", "AAAACCCC", "GGGGTTTT"),
    _lims_sample("P123_102", "CCCCAAAA", "TTTTGGGG"),
]

METADATA = {"num_lanes": 1, "run_setup": "151-8-8-151", "setup_lims_step_id": "24-1"}


class TestOverrides(AsyncHTTPTestCase):
    def get_app(self):
        return tornado.web.Application(
            [(r"/api/v1/demux_sample_info/([^/]*)", DemuxSampleInfoDataHandler)]
        )

    def setUp(self):
        super().setUp()
        self._app.cloudant = MagicMock()
        self._app.gs_globals = {}
        self._app.named_indices = {}
        self._app.test_mode = True
        setup_mock_demux_config(
            self._app.cloudant, config=CONFIG, version="v1", config_id="c1"
        )
        self.document = None
        config_view = self._app.cloudant.post_view.side_effect

        def post_view(db, ddoc, view, **kwargs):
            if db == "demux_sample_info":
                rows = [{"id": FLOWCELL, "doc": copy.deepcopy(self.document)}]
                result = MagicMock()
                result.get_result.return_value = {"rows": rows if self.document else []}
                return result
            if db == "projects":
                result = MagicMock()
                result.get_result.return_value = {"rows": []}
                return result
            return config_view(db, ddoc, view, **kwargs)

        def post_document(db, document):
            self.document = copy.deepcopy(document)
            self.document.setdefault("_id", FLOWCELL)
            self.document["_rev"] = f"{len(self.document.get('_rev', ''))}-x"
            result = MagicMock()
            result.get_result.return_value = {"ok": True}
            return result

        def get_document(db, doc_id):
            result = MagicMock()
            result.get_result.return_value = copy.deepcopy(self.document)
            return result

        self._app.cloudant.post_view.side_effect = post_view
        self._app.cloudant.post_document.side_effect = post_document
        self._app.cloudant.get_document.side_effect = get_document

        self._upload(LIMS)
        self.uuids = {
            self._latest(uuid)["calculated"]["per_sample_fields"]["Sample_ID"]: uuid
            for uuid in self._rows()
        }

    def _upload(self, lims):
        response = self.fetch(
            f"/api/v1/demux_sample_info/{FLOWCELL}",
            method="POST",
            body=json_encode({"metadata": dict(METADATA), "uploaded_lims_info": lims}),
        )
        self.assertIn(response.code, (200, 201), response.body)

    def _edit(self, sample, **fields):
        uuid = self.uuids.get(sample, sample)
        response = self.fetch(
            f"/api/v1/demux_sample_info/{FLOWCELL}",
            method="PUT",
            body=json_encode({"edited_settings": {"1": {uuid: fields}}}),
        )
        self.assertEqual(response.code, 200, response.body)
        return json_decode(response.body)

    def _rows(self):
        return self.document["calculated"]["lanes"]["1"]["sample_rows"]

    def _latest(self, uuid):
        settings = self._rows()[uuid]["settings"]
        return settings[max(settings)]

    def _version(self, sample):
        return self._latest(self.uuids[sample])

    def _sheet_with(self, sample):
        (sheet,) = [
            sheet
            for sheet in self.document["samplesheets"]
            if any(row["Sample_ID"] == sample for row in sheet["BCLConvert_Data"])
        ]
        (row,) = [row for row in sheet["BCLConvert_Data"] if row["Sample_ID"] == sample]
        return sheet, row

    def test_upload_writes_calculated_values_and_no_overrides(self):
        version = self._version("Sample_P123_101")
        self.assertEqual(version["overrides"], {})
        self.assertEqual(
            version["per_sample_fields"], version["calculated"]["per_sample_fields"]
        )
        self.assertNotIn("TrimUMI", version["samplesheet_settings"])

    def test_edit_is_stored_as_override(self):
        self._edit("Sample_P123_101", barcode_mismatches_index1=0)

        version = self._version("Sample_P123_101")
        override = version["overrides"]["BarcodeMismatchesIndex1"]
        self.assertEqual(override["value"], 0)
        # The value the samplesheet would get without the override
        self.assertEqual(override["replaced"], 1)
        self.assertNotIn(
            "BarcodeMismatchesIndex1", version["calculated"]["per_sample_fields"]
        )
        self.assertEqual(version["per_sample_fields"]["BarcodeMismatchesIndex1"], 0)
        self.assertEqual(
            self._sheet_with("Sample_P123_101")[1]["BarcodeMismatchesIndex1"], 0
        )
        self.assertEqual(
            self._sheet_with("Sample_P123_102")[1]["BarcodeMismatchesIndex1"], 1
        )

    def test_null_resets_override(self):
        self._edit("Sample_P123_101", barcode_mismatches_index1=0)
        self._edit("Sample_P123_101", barcode_mismatches_index1=None)

        self.assertEqual(self._version("Sample_P123_101")["overrides"], {})
        self.assertEqual(
            self._sheet_with("Sample_P123_101")[1]["BarcodeMismatchesIndex1"], 1
        )

    def test_calculated_value_is_no_override(self):
        self._edit("Sample_P123_101", sample_name="Renamed")
        self._edit("Sample_P123_101", sample_name="P123_101")

        version = self._version("Sample_P123_101")
        self.assertEqual(version["overrides"], {})
        self.assertEqual(version["per_sample_fields"]["Sample_Name"], "P123_101")

    def test_default_mismatch_is_no_override(self):
        self._edit("Sample_P123_101", barcode_mismatches_index1=1)

        self.assertEqual(self._version("Sample_P123_101")["overrides"], {})

    def test_kept_override_is_no_longer_flagged(self):
        self._edit("Sample_P123_101", sample_name="Renamed")
        lims = copy.deepcopy(LIMS)
        lims[0]["sample_name"] = "P123_101b"
        self._upload(lims)
        self._edit("Sample_P123_101", acknowledge_overrides=["Sample_Name"])

        version = self._version("Sample_P123_101")
        self.assertEqual(version["overrides"]["Sample_Name"]["replaced"], "P123_101b")
        self.assertFalse(version["override_status"]["Sample_Name"]["changed"])
        self.assertEqual(version["per_sample_fields"]["Sample_Name"], "Renamed")

    def test_rules_do_not_undo_override(self):
        # The no_umi rule excludes TrimUMI from samples without a UMI
        self._edit("Sample_P123_101", trim_umi=False)

        sheet, _ = self._sheet_with("Sample_P123_101")
        self.assertIs(sheet["BCLConvert_Settings"]["TrimUMI"], False)
        other_sheet, _ = self._sheet_with("Sample_P123_102")
        self.assertNotIn("TrimUMI", other_sheet["BCLConvert_Settings"])
        override = self._version("Sample_P123_101")["overrides"]["TrimUMI"]
        self.assertIsNone(override["replaced"])

    def test_index_override_recalculates_override_cycles(self):
        calculated_cycles = self._version("Sample_P123_101")["per_sample_fields"][
            "OverrideCycles"
        ]
        self._edit("Sample_P123_101", index="AAAACC")

        version = self._version("Sample_P123_101")
        self.assertEqual(list(version["overrides"]), ["index"])
        self.assertEqual(version["other_details"]["index_length"], [6, 8])
        self.assertNotEqual(
            version["per_sample_fields"]["OverrideCycles"], calculated_cycles
        )
        self.assertEqual(
            version["calculated"]["per_sample_fields"]["OverrideCycles"],
            calculated_cycles,
        )

        self._edit("Sample_P123_101", index=None)
        version = self._version("Sample_P123_101")
        self.assertEqual(
            version["per_sample_fields"]["OverrideCycles"], calculated_cycles
        )
        self.assertEqual(version["other_details"]["index_length"], [8, 8])

    def test_override_cycles_override_wins_over_index_override(self):
        self._edit("Sample_P123_101", override_cycles="Y151;I8;I8;Y151")
        self._edit("Sample_P123_101", index="AAAACC")

        version = self._version("Sample_P123_101")
        self.assertEqual(
            version["per_sample_fields"]["OverrideCycles"], "Y151;I8;I8;Y151"
        )
        # The index edit changed the value the OverrideCycles override replaces
        self.assertTrue(version["override_status"]["OverrideCycles"]["changed"])

    def test_reupload_keeps_overrides(self):
        self._edit("Sample_P123_101", barcode_mismatches_index1=0)
        self._upload(LIMS)

        version = self._version("Sample_P123_101")
        self.assertEqual(version["overrides"]["BarcodeMismatchesIndex1"]["value"], 0)
        self.assertFalse(
            version["override_status"]["BarcodeMismatchesIndex1"]["changed"]
        )
        self.assertEqual(
            self._sheet_with("Sample_P123_101")[1]["BarcodeMismatchesIndex1"], 0
        )

    def test_reupload_flags_override_whose_calculated_value_changed(self):
        self._edit("Sample_P123_101", sample_name="Renamed")
        lims = copy.deepcopy(LIMS)
        lims[0]["sample_name"] = "P123_101b"
        self._upload(lims)

        version = self._version("Sample_P123_101")
        self.assertEqual(version["per_sample_fields"]["Sample_Name"], "Renamed")
        self.assertEqual(
            version["override_status"]["Sample_Name"],
            {"calculated": "P123_101b", "changed": True},
        )

    def test_reupload_updates_matched_and_adds_new_samples(self):
        # LIMS sends lanes as strings, which reupload used to compare to ints
        lims = copy.deepcopy(LIMS)
        lims[0]["sample_name"] = "P123_101b"
        lims.append(_lims_sample("P123_103", "GGGGCCCC", "CCCCGGGG"))
        self._upload(lims)

        version = self._version("Sample_P123_101")
        self.assertEqual(version["per_sample_fields"]["Sample_Name"], "P123_101b")
        self.assertEqual(len(self._rows()), 3)
        self._sheet_with("Sample_P123_103")

    def test_reupload_matches_sample_with_overridden_index(self):
        self._edit("Sample_P123_101", index="AAAACC")
        self._upload(LIMS)

        self.assertEqual(len(self._rows()), 2)
        version = self._version("Sample_P123_101")
        self.assertEqual(version["per_sample_fields"]["index"], "AAAACC")
        self.assertFalse(any(row.get("deleted") for row in self._rows().values()))

    def test_added_sample_values_are_calculated(self):
        self._edit(
            NEW_UUID,
            sample_id="Sample_P123_199",
            sample_project="P123",
            index="GGGGAAAA",
            index2="AAAAGGGG",
            recipe="151-8-8-151",
        )

        version = self._latest(NEW_UUID)
        self.assertEqual(version["overrides"], {})
        fields = version["calculated"]["per_sample_fields"]
        self.assertEqual(fields["index"], "GGGGAAAA")
        self.assertEqual(
            fields["OverrideCycles"],
            self._version("Sample_P123_101")["per_sample_fields"]["OverrideCycles"],
        )

        self._edit(NEW_UUID, barcode_mismatches_index1=2)
        self.assertEqual(
            list(self._latest(NEW_UUID)["overrides"]), ["BarcodeMismatchesIndex1"]
        )


if __name__ == "__main__":
    unittest.main()
