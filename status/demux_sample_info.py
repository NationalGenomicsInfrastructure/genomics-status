"""Handlers for demultiplexing sample info functionality."""

import copy
import datetime
import json
import logging
import re
import uuid

import tornado.web
from genologics.config import BASEURI
from ibm_cloud_sdk_core.api_exception import ApiException

from status.util import SafeHandler, normalize_run_setup

# bcl-convert's own default, written out so samplesheets don't depend on it
DEFAULT_BARCODE_MISMATCHES = 1

# Fields the editor may change, by request key, and where each one lives:
# (section of a settings version, key), or ("sample_row", key) for fields on
# the row itself, which are not versioned
EDITABLE_FIELDS = {
    "sample_id": ("per_sample_fields", "Sample_ID"),
    "sample_name": ("per_sample_fields", "Sample_Name"),
    "sample_project": ("per_sample_fields", "Sample_Project"),
    "index": ("per_sample_fields", "index"),
    "index2": ("per_sample_fields", "index2"),
    "override_cycles": ("per_sample_fields", "OverrideCycles"),
    "barcode_mismatches_index1": ("per_sample_fields", "BarcodeMismatchesIndex1"),
    "barcode_mismatches_index2": ("per_sample_fields", "BarcodeMismatchesIndex2"),
    "sample_ref": ("other_details", "sample_ref"),
    "sample_type": ("other_details", "sample_type"),
    "named_index": ("other_details", "named_index"),
    "recipe": ("other_details", "recipe"),
    "operator": ("other_details", "operator"),
    "index_length": ("other_details", "index_length"),
    "umi_config": ("other_details", "umi_config"),
    "library_method": ("other_details", "library_method"),
    # Sheet-level settings: samples with different values get separate samplesheets
    "trim_umi": ("raw_samplesheet_settings", "TrimUMI"),
    "create_fastq_for_index_reads": (
        "raw_samplesheet_settings",
        "CreateFastqForIndexReads",
    ),
    "mask_short_reads": ("raw_samplesheet_settings", "MaskShortReads"),
    "minimum_trimmed_read_length": (
        "raw_samplesheet_settings",
        "MinimumTrimmedReadLength",
    ),
    "control": ("sample_row", "control"),
    "description": ("sample_row", "description"),
    "project_id": ("sample_row", "project_id"),
    "project_name": ("sample_row", "project_name"),
}

# Overrides are keyed by the field's own name, whatever section it lives in
OVERRIDE_SECTIONS = {
    key: section for section, key in EDITABLE_FIELDS.values() if section != "sample_row"
}

SETTINGS_SECTIONS = ("per_sample_fields", "other_details", "raw_samplesheet_settings")

# Overriding one of these gives the sample new OverrideCycles and index lengths
CYCLE_INPUTS = {"index", "index2", "recipe", "umi_config"}
CYCLE_OUTPUTS = {"OverrideCycles", "index_length"}

# Each barcode mismatch setting, and the index it applies to
BARCODE_MISMATCH_INDEXES = {
    "BarcodeMismatchesIndex1": "index",
    "BarcodeMismatchesIndex2": "index2",
}


def _has_index2_read(override_cycles):
    """Return True if an OverrideCycles string includes an Index2 read.

    Handles the prefixed form ("R1:Y151;I1:I8;I2:I8;R2:Y151") and the
    positional form ("Y151;I8;I8;Y151", where 4 reads means R1, I1, I2, R2).
    """
    parts = [p.strip() for p in override_cycles.split(";") if p.strip()]
    if any(":" in p for p in parts):
        return any(p.startswith("I2:") for p in parts)
    return len(parts) == 4


def load_active_demux_config(cloudant_client):
    """Load the active demux configuration from CouchDB.

    Args:
        cloudant_client: IBM Cloudant client instance

    Returns:
        tuple: (config_dict, version_string, config_id) or (None, None, None) if no active config found
    """
    try:
        result = cloudant_client.post_view(
            db="demux_configuration",
            ddoc="summary",
            view="active_created_at",
            descending=True,
            limit=1,
            include_docs=True,
        ).get_result()

        if result.get("rows") and len(result["rows"]) > 0:
            doc = result["rows"][0]["doc"]

            if doc.get("active", False):
                return (
                    doc.get("configuration", {}),
                    doc.get("version", "unknown"),
                    doc.get("_id"),
                )

            logging.warning("No active demux configuration found in database")
            return (None, None, None)

    except ApiException as e:
        logging.exception(f"Failed to load active demux configuration: {e}")
    return (None, None, None)


class DemuxSampleInfoEditorHandler(SafeHandler):
    """Serves the demux sample info editor page."""

    def get(self):
        t = self.application.loader.load("demux_sample_info_editor.html")
        self.write(
            t.generate(
                user=self.get_current_user(),
                gs_globals=self.application.gs_globals,
                lims_uri=BASEURI,
            )
        )


class DemuxSampleInfoDataHandler(SafeHandler):
    """Serves demux sample info data via API."""

    def _get_project_info_by_name(self, project_name):
        """Look up project information (ID and doc_id) by project name.

        Since this may be called once per row in a samplesheet, we implement a simple caching mechanism to avoid redundant database queries for the same project name.

        Returns:
            dict: Dictionary with 'project_id' and 'doc_id' keys, or empty dict if not found
        """
        if not hasattr(self, "_project_names"):
            self._project_names = {}
        if project_name not in self._project_names:
            view = self.application.cloudant.post_view(
                db="projects",
                ddoc="projects",
                view="name_to_id",
                key=project_name,
            ).get_result()["rows"]
            # should be only one row, if not - will overwrite
            for row in view:
                self._project_names[project_name] = {
                    "doc_id": row["id"],
                    "project_id": row["value"],
                }
        return self._project_names.get(project_name, {})

    def _get_project_library_method(self, project_name):
        """Look up library construction method for a project.

        Since this may be called once per row in a samplesheet, we implement a simple caching mechanism to avoid redundant database queries for the same project name.

        Args:
            project_name: Project name (e.g., "A.Usersson_23_01")

        Returns:
            str: Library construction method or empty string if not found
        """
        if not hasattr(self, "_project_library_methods"):
            self._project_library_methods = {}

        if project_name not in self._project_library_methods:
            project_info = self._get_project_info_by_name(project_name)
            doc_id = project_info.get("doc_id")
            if doc_id:
                try:
                    # Fetch the project document
                    project_doc = self.application.cloudant.get_document(
                        db="projects", doc_id=doc_id
                    ).get_result()

                    # Extract library construction method
                    library_method = project_doc.get("details", {}).get(
                        "library_construction_method", ""
                    )
                    self._project_library_methods[project_name] = library_method
                except ApiException as e:
                    # If we can't fetch the project, log and continue
                    # This is expected for projects without library methods or temporary DB issues
                    logging.info(
                        "Could not fetch library method for project %s: %s",
                        project_name,
                        e,
                    )
                    self._project_library_methods[project_name] = ""
            else:
                # Project not found in database
                self._project_library_methods[project_name] = ""

        return self._project_library_methods[project_name]

    def _get_sample_classification_config(self):
        """Get sample classification config with per-request caching.

        Loads the active configuration from CouchDB on first call within a request,
        then caches it for subsequent calls within the same request.

        Returns:
            tuple: (config_dict, version_string, config_id)

        Raises:
            tornado.web.HTTPError: 500 if no active configuration is available
        """
        if not hasattr(self, "_config"):
            # Load config from CouchDB
            config, version, config_id = load_active_demux_config(
                self.application.cloudant
            )

            if config is None:
                raise tornado.web.HTTPError(
                    500,
                    reason="No active demux configuration found. Please ensure an active configuration exists in the database.",
                )

            # Cache for this request
            self._config = config
            self._config_version = version
            self._config_id = config_id

        return self._config, self._config_version, self._config_id

    def _fetch_document_by_flowcell_id(self, flowcell_id):
        """Fetch demux sample info document by flowcell_id.

        Args:
            flowcell_id: The flowcell identifier

        Returns:
            dict: The document with _id and _rev preserved for update operations,
                  or None if not found

        Raises:
            ApiException: If there's a database error
        """
        view_result = self.application.cloudant.post_view(
            db="demux_sample_info",
            ddoc="info",
            view="flowcell_id",
            key=flowcell_id,
            include_docs=True,
        ).get_result()

        rows = view_result.get("rows", [])

        if not rows:
            return None

        return rows[0]["doc"]

    def get(self, flowcell_id):
        """Retrieve demux sample info document for a specific flowcell."""
        self.set_header("Content-type", "application/json")

        try:
            document = self._fetch_document_by_flowcell_id(flowcell_id)

            if not document:
                self.set_status(404)
                self.write(
                    json.dumps(
                        {
                            "error": f"No demux sample info found for flowcell {flowcell_id}"
                        }
                    )
                )
                return

            # Remove CouchDB-specific fields from the response
            if "_id" in document:
                del document["_id"]
            if "_rev" in document:
                del document["_rev"]

            # Return the complete document structure
            self.write(json.dumps(document))

        except ApiException as e:
            # Check if it's a 404 (document not found)
            if e.status_code == 404:
                self.set_status(404)
                self.write(
                    json.dumps(
                        {
                            "error": f"No demux sample info found for flowcell {flowcell_id}"
                        }
                    )
                )
            else:
                self.set_status(500)
                self.write(
                    json.dumps(
                        {"error": f"Error retrieving demux sample info: {str(e)}"}
                    )
                )

    def _validate_post_data(self, post_data):
        """Validate the structure and required fields of POST data.

        Used by both initial POST creation and reupload flows.

        Returns:
            tuple: (is_valid, error_message, metadata, uploaded_lims_info)
        """
        # Validate required top-level fields
        if "metadata" not in post_data or "uploaded_lims_info" not in post_data:
            return (
                False,
                "Missing required fields: 'metadata' and 'uploaded_lims_info' are required",
                None,
                None,
            )

        metadata = post_data["metadata"]
        uploaded_lims_info = post_data["uploaded_lims_info"]

        # Validate metadata fields
        required_metadata_fields = [
            "num_lanes",
            "run_setup",
            "setup_lims_step_id",
        ]
        missing_fields = [
            field for field in required_metadata_fields if field not in metadata
        ]
        if missing_fields:
            return (
                False,
                f"Missing required metadata fields: {', '.join(missing_fields)}",
                None,
                None,
            )

        # Store run_setup with dashes, regardless of which separator the client used
        metadata["run_setup"] = normalize_run_setup(metadata["run_setup"])

        # Validate uploaded_lims_info is a list
        if not isinstance(uploaded_lims_info, list):
            return (
                False,
                "'uploaded_lims_info' must be an array of sample objects",
                None,
                None,
            )

        # Validate each sample has required fields
        required_sample_fields = [
            "flowcell_id",
            "lane",
            "sample_id",
            "sample_name",
            "sample_ref",
            "index",
            "index2",
            "description",
            "control",
            "recipe",
            "operator",
            "sample_project",
        ]
        for i, sample in enumerate(uploaded_lims_info):
            missing_sample_fields = [
                field for field in required_sample_fields if field not in sample
            ]
            if missing_sample_fields:
                return (
                    False,
                    f"Sample at index {i} missing required fields: {', '.join(missing_sample_fields)}",
                    None,
                    None,
                )

        return (True, None, metadata, uploaded_lims_info)

    def _get_sample_patterns(self):
        """Get compiled sample patterns with caching."""
        if not hasattr(self, "_compiled_patterns"):
            config, _, _ = self._get_sample_classification_config()
            patterns = {}
            # Load regex-based patterns
            for key, pattern_config in config.get("patterns", {}).items():
                patterns[key] = {"config": pattern_config}
                if "regex" in pattern_config:
                    patterns[key]["pattern"] = re.compile(pattern_config["regex"])
            # Load general sample types (no regex)
            for key, pattern_config in config.get(
                "other_general_sample_types", {}
            ).items():
                patterns[key] = {"config": pattern_config}
            self._compiled_patterns = patterns
        return self._compiled_patterns

    def _generate_override_cycles(
        self, run_setup, recipe, index_lengths, umi_config=None
    ):
        """Generate OverrideCycles string for BCLConvert based on run setup, recipe, UMI config, and index lengths.

        Args:
            run_setup: String in format "R1-I1-I2-R2" (e.g., "151-10-24-151")
            recipe: String in format "R1-I1-I2-R2" (e.g., "151-X-X-151"), X means use full run cycles
                    Or shorthand format "R1-R2" (e.g., "151-151") which is equivalent to "R1-X-X-R2"
            index_lengths: List of [index1_length, index2_length] - actual index sequence lengths from sample
            umi_config: Optional dict with UMI configuration for R1, R2, i7, i5

        Returns:
            str: OverrideCycles string (e.g., "R1:U7N1Y143;R2:U7N1Y143;I1:I8;I2:I8")
                 or empty string if no override needed
        """
        run_setup = normalize_run_setup(run_setup)
        recipe = normalize_run_setup(recipe)

        # "0-0-0-0" is what the samplesheet_generator EPP writes when the project's
        # sequencing setup could not be parsed, so treat it as no recipe at all
        if not run_setup or not recipe or recipe == "0-0-0-0":
            return ""

        # Parse run_setup and recipe
        run_parts = run_setup.split("-")
        recipe_parts = recipe.split("-")

        # Allow 2-part recipe format (Y-Z) as shorthand for Y-X-X-Z
        if len(recipe_parts) == 2:
            recipe_parts = [recipe_parts[0], "X", "X", recipe_parts[1]]

        if len(run_parts) != 4 or len(recipe_parts) != 4:
            logging.warning(
                f"Cannot generate OverrideCycles from unrecognized format: "
                f"run_setup={run_setup}, recipe={recipe}"
            )
            return ""

        # Extract cycle counts from run_setup and recipe (X means use full run cycles)
        try:
            run_r1, run_i1, run_i2, run_r2 = [int(x) for x in run_parts]
            recipe_r1, recipe_i1, recipe_i2, recipe_r2 = [
                int(part) if part != "X" else run_cycles
                for part, run_cycles in zip(
                    recipe_parts, [run_r1, run_i1, run_i2, run_r2]
                )
            ]
        except ValueError:
            logging.warning(
                f"Cannot generate OverrideCycles from non-numeric cycles: "
                f"run_setup={run_setup}, recipe={recipe}"
            )
            return ""

        # Use the actual index sequence lengths from the parameter
        # These represent the true index sequence length (after any UMI is accounted for)
        index1_length = index_lengths[0]
        index2_length = index_lengths[1]

        # Validate that recipe cycles don't exceed run setup
        if (
            recipe_r1 > run_r1
            or recipe_i1 > run_i1
            or recipe_i2 > run_i2
            or recipe_r2 > run_r2
        ):
            # Recipe requires more cycles than available in run - this is a configuration error
            logging.error(
                f"Recipe requirements exceed run setup: recipe={recipe}, "
                f"run_setup={run_setup}"
            )
            return ""

        override_parts = []

        # Generate R1 override
        r1_override = self._generate_read_override(
            "R1", run_r1, recipe_r1, umi_config, "R1" if umi_config else None
        )
        if r1_override:
            override_parts.append(r1_override)

        # Generate I1 (i7) override
        i1_override = self._generate_index_override(
            "I1",
            run_i1,
            recipe_i1,
            index1_length,
            umi_config,
            "i7" if umi_config else None,
        )
        if i1_override:
            override_parts.append(i1_override)

        # Generate I2 (i5) override
        i2_override = self._generate_index_override(
            "I2",
            run_i2,
            recipe_i2,
            index2_length,
            umi_config,
            "i5" if umi_config else None,
        )
        if i2_override:
            override_parts.append(i2_override)

        # Generate R2 override
        r2_override = self._generate_read_override(
            "R2", run_r2, recipe_r2, umi_config, "R2" if umi_config else None
        )
        if r2_override:
            override_parts.append(r2_override)

        return ";".join(override_parts) if override_parts else ""

    def _generate_read_override(
        self, read_name, run_cycles, recipe_cycles, umi_config, umi_key
    ):
        """Generate override string for a read (R1 or R2).

        Args:
            read_name: "R1" or "R2"
            run_cycles: Number of cycles in the run
            recipe_cycles: Number of expected cycles from recipe (includes UMI)
            umi_config: UMI configuration dict
            umi_key: Key to look up in umi_config ("R1" or "R2")

        Returns:
            str: Override string (e.g., "R1:U5Y138N8") or empty if no override needed
        """
        if run_cycles == 0:
            return ""

        parts = []
        remaining_cycles_from_recipe = recipe_cycles

        umi_at_end = 0
        # Check for UMI at start or End
        if umi_config and umi_key and umi_key in umi_config:
            umi_info = umi_config[umi_key]
            umi_length = umi_info.get("length", 0)
            umi_position = umi_info.get("position", "")

            if umi_length > 0:
                if umi_position == "start":
                    parts.append(f"U{umi_length}")
                    remaining_cycles_from_recipe -= umi_length
                elif umi_position == "end":
                    umi_at_end = umi_length
                    remaining_cycles_from_recipe -= umi_length

        # Add valid sequence bases (what's left in recipe after UMIs)
        if remaining_cycles_from_recipe > 0:
            parts.append(f"Y{remaining_cycles_from_recipe}")

        # Add UMI at end if present
        if umi_at_end > 0:
            parts.append(f"U{umi_at_end}")

        # Add ignored bases if recipe uses fewer cycles than available in run
        ignored_cycles = run_cycles - recipe_cycles
        if ignored_cycles > 0:
            parts.append(f"N{ignored_cycles}")

        return f"{read_name}:{''.join(parts)}" if parts else ""

    def _generate_index_override(
        self, index_name, run_cycles, recipe_cycles, index_length, umi_config, umi_key
    ):
        """Generate override string for an index (I1 or I2).

        Args:
            index_name: "I1" or "I2"
            run_cycles: Total cycles available in run_setup
            recipe_cycles: Number of cycles to use for this index (from recipe)
            index_length: Actual index sequence length (not including UMI)
            umi_config: UMI configuration dict
            umi_key: Key to look up in umi_config ("i7" or "i5")

        Returns:
            str: Override string (e.g., "I1:I8N2"), "I2:N10" when the recipe
                 skips an index read the run has, or empty if the run has no
                 such index read
        """
        if recipe_cycles == 0:
            # BCL Convert requires every read in RunInfo.xml to be present in
            # OverrideCycles, so an index read the recipe doesn't use is masked
            return f"{index_name}:N{run_cycles}" if run_cycles > 0 else ""

        parts = []
        remaining_cycles = recipe_cycles

        # Check for UMI at start
        if umi_config and umi_key and umi_key in umi_config:
            umi_info = umi_config[umi_key]
            umi_length = umi_info.get("length", 0)
            umi_position = umi_info.get("position", "")

            if umi_length > 0 and umi_position == "start":
                parts.append(f"U{umi_length}")
                remaining_cycles -= umi_length

        # Add index bases only if index_length > 0
        if index_length > 0:
            parts.append(f"I{index_length}")
            remaining_cycles -= index_length

        # Check for UMI at end
        if umi_config and umi_key and umi_key in umi_config:
            umi_info = umi_config[umi_key]
            umi_length = umi_info.get("length", 0)
            umi_position = umi_info.get("position", "")

            if umi_length > 0 and umi_position == "end":
                parts.append(f"U{umi_length}")
                remaining_cycles -= umi_length

        # Calculate total ignored bases:
        # 1. Remaining cycles within recipe (after UMI and index)
        # 2. Extra cycles from run_cycles that recipe doesn't use
        total_ignored = remaining_cycles + (run_cycles - recipe_cycles)
        if total_ignored > 0:
            parts.append(f"N{total_ignored}")

        return f"{index_name}:{''.join(parts)}" if parts else ""

    def _classify_sample_type(self, sample_in_lane, library_method=None, metadata=None):
        """Classify sample type based on sample properties using TACA classification logic.

        Applies configurations from least specific to most specific, where more specific
        configs override less specific ones.

        Order of application:
        1. Default raw_samplesheet_settings
        2. Regex-based patterns (patterns)
        3. Other general sample types (other_general_sample_types)
        4. Library method mapping (library_method_mapping)
        5. Instrument type and run mode mapping (instrument_type_mapping)
        6. Control patterns (highest priority)

        Args:
            sample_in_lane: Sample object from uploaded_lims_info
            library_method: Optional library construction method from project
            metadata: Optional metadata dict containing instrument_type and run_mode

        Returns:
            dict: Contains sample_type, index_length, umi_config, config_sources, named_indices, raw_samplesheet_settings
        """
        # Get configuration from per-request cache
        config, _, _ = self._get_sample_classification_config()
        sample_patterns = self._get_sample_patterns()
        control_patterns = config.get("control_patterns", [])
        library_method_mapping = config.get("library_method_mapping", {})

        # Normalize index fields
        index1 = sample_in_lane.get("index", "")
        index2 = sample_in_lane.get("index2", "")
        sample_name = sample_in_lane.get("sample_name", "")

        # Track which configs were applied
        config_sources = []

        # STEP 1: Start with minimal base configuration
        index_length = [len(index1), len(index2)]
        result = {
            "sample_type": None,
            "index_length": index_length,
            "umi_config": None,
            "named_indices": None,
            "raw_samplesheet_settings": {},
        }

        # STEP 2: Apply regex-based pattern configurations
        pattern_matched = False

        # Dynamically check all regex-based patterns from config
        for pattern_name, pattern_info in sample_patterns.items():
            if pattern_matched:
                break

            # Only process patterns with compiled regex (from config.patterns)
            if "pattern" not in pattern_info:
                continue

            pattern_config = pattern_info.get("config", {})
            compiled_pattern = pattern_info["pattern"]

            # Check if pattern matches index1 or index2
            # Most patterns only check index1, but some (like idt_umi) can match either
            index1_match = compiled_pattern.match(index1) if index1 else None
            index2_match = compiled_pattern.match(index2) if index2 else None

            matched = index1_match or index2_match

            if matched:
                result["sample_type"] = pattern_config.get("sample_type")

                # Special handling for idt_umi - calculate UMI lengths from N positions
                if pattern_name == "idt_umi":
                    i7_umi_length = index1.upper().count("N")
                    i5_umi_length = index2.upper().count("N")
                    result["index_length"] = [
                        len(index1.replace("N", "")),
                        len(index2.replace("N", "")),
                    ]
                    result["umi_config"] = {
                        "i7": {"position": "end", "length": i7_umi_length},
                        "i5": {"position": "end", "length": i5_umi_length},
                        "R1": {"position": "start", "length": 0},
                        "R2": {"position": "end", "length": 0},
                    }
                else:
                    # index_length stays as initialized (actual index sequence lengths)
                    if pattern_config.get("umi_config") is not None:
                        result["umi_config"] = pattern_config["umi_config"]

                if pattern_config.get("named_indices"):
                    result["named_indices"] = pattern_config["named_indices"]
                    # Resolve actual sequence lengths from the named index dict so
                    # index_length reflects the real sequences, not len("SI-TS-A7").
                    named_indices_dict = self.application.named_indices.get(
                        pattern_config["named_indices"], {}
                    )
                    if index1 in named_indices_dict:
                        first_seq = named_indices_dict[index1][0]
                        # Named index rows can be i7-only ([i7]) or dual ([i7, i5]).
                        index1_seq = first_seq[0] if len(first_seq) > 0 else ""
                        index2_seq = first_seq[1] if len(first_seq) > 1 else ""
                        result["index_length"] = [
                            len(index1_seq),
                            len(index2_seq),
                        ]
                if pattern_config.get("raw_samplesheet_settings"):
                    result["raw_samplesheet_settings"].update(
                        pattern_config["raw_samplesheet_settings"]
                    )

                config_sources.append(f"patterns.{pattern_name}")
                pattern_matched = True

        # STEP 3: Apply other general sample type configurations (if no pattern matched)
        if not pattern_matched:
            # Check noindex — covers both explicit "NOINDEX" and an absent index sequence
            if not index1 or index1.upper() == "NOINDEX":
                noindex_config = sample_patterns.get("noindex", {}).get("config", {})
                result["sample_type"] = noindex_config.get("sample_type")
                result["index_length"] = [0, 0]  # No index for NOINDEX samples
                if noindex_config.get("umi_config") is not None:
                    result["umi_config"] = noindex_config["umi_config"]
                if noindex_config.get("named_indices"):
                    result["named_indices"] = noindex_config["named_indices"]
                if noindex_config.get("raw_samplesheet_settings"):
                    result["raw_samplesheet_settings"].update(
                        noindex_config["raw_samplesheet_settings"]
                    )
                config_sources.append("other_general_sample_types.noindex")

            else:
                # Use standard as default
                standard_config = sample_patterns.get("standard", {}).get("config", {})
                result["sample_type"] = standard_config.get("sample_type", "STANDARD")
                if standard_config.get("raw_samplesheet_settings"):
                    result["raw_samplesheet_settings"].update(
                        standard_config["raw_samplesheet_settings"]
                    )
                config_sources.append("other_general_sample_types.standard")

        # STEP 4: Apply library method mapping (overrides previous configurations)
        if library_method and library_method in library_method_mapping:
            mapped_config = library_method_mapping[library_method]

            if mapped_config.get("sample_type"):
                result["sample_type"] = mapped_config["sample_type"]

            # index_length stays as actual index sequence lengths from sample
            # UMI config from library method mapping will be used in OverrideCycles generation
            if mapped_config.get("umi_config") is not None:
                result["umi_config"] = mapped_config["umi_config"]

            if mapped_config.get("named_indices"):
                result["named_indices"] = mapped_config["named_indices"]

            if mapped_config.get("raw_samplesheet_settings"):
                result["raw_samplesheet_settings"].update(
                    mapped_config["raw_samplesheet_settings"]
                )

            config_sources.append(f"library_method_mapping.{library_method}")

        # STEP 5: Apply instrument type and run mode mapping (overrides previous configurations)
        if metadata:
            instrument_type = metadata.get("instrument_type")
            run_mode = metadata.get("run_mode")
            instrument_type_mapping = config.get("instrument_type_mapping", {})

            if instrument_type and instrument_type in instrument_type_mapping:
                instrument_config = instrument_type_mapping[instrument_type]

                # Apply instrument-level settings first
                if instrument_config.get("sample_type"):
                    result["sample_type"] = instrument_config["sample_type"]

                if instrument_config.get("umi_config") is not None:
                    result["umi_config"] = instrument_config["umi_config"]

                if instrument_config.get("named_indices"):
                    result["named_indices"] = instrument_config["named_indices"]

                if instrument_config.get("raw_samplesheet_settings"):
                    result["raw_samplesheet_settings"].update(
                        instrument_config["raw_samplesheet_settings"]
                    )

                config_sources.append(f"instrument_type_mapping.{instrument_type}")

                # Apply run mode-specific settings (overrides instrument-level)
                if run_mode and "run_modes" in instrument_config:
                    run_modes = instrument_config["run_modes"]
                    if run_mode in run_modes:
                        run_mode_config = run_modes[run_mode]

                        if run_mode_config.get("sample_type"):
                            result["sample_type"] = run_mode_config["sample_type"]

                        if run_mode_config.get("umi_config") is not None:
                            result["umi_config"] = run_mode_config["umi_config"]

                        if run_mode_config.get("named_indices"):
                            result["named_indices"] = run_mode_config["named_indices"]

                        if run_mode_config.get("raw_samplesheet_settings"):
                            result["raw_samplesheet_settings"].update(
                                run_mode_config["raw_samplesheet_settings"]
                            )

                        config_sources.append(
                            f"instrument_type_mapping.{instrument_type}.run_modes.{run_mode}"
                        )

        # STEP 6: Check for control samples (highest priority override)
        if any(pattern in sample_name.lower() for pattern in control_patterns):
            result["sample_type"] = "control"
            result["umi_config"] = None
            result["named_indices"] = None
            result["raw_samplesheet_settings"] = {}
            config_sources.append("control_patterns")

        result["config_sources"] = config_sources
        return result

    def _evaluate_condition(self, condition, sample_data):
        """Evaluate a single condition against sample data.

        Args:
            condition: Dict with 'field', 'operator', and optionally 'value'
            sample_data: Dict containing sample settings and fields

        Returns:
            bool: True if condition is met
        """
        field = condition.get("field")
        operator = condition.get("operator")
        expected_value = condition.get("value")

        # Special operator: always true
        if operator == "always":
            return True

        # Get the actual value from sample data
        actual_value = sample_data.get(field)

        if operator == "is_null":
            return actual_value is None
        elif operator == "is_empty":
            return not actual_value or actual_value == ""
        elif operator == "equals":
            return actual_value == expected_value
        elif operator == "not_equals":
            return actual_value != expected_value
        elif operator == "contains":
            return expected_value in str(actual_value) if actual_value else False
        elif operator == "not_contains":
            return expected_value not in str(actual_value) if actual_value else True
        elif operator == "in":
            return (
                actual_value in expected_value
                if isinstance(expected_value, list)
                else False
            )
        elif operator == "not_in":
            return (
                actual_value not in expected_value
                if isinstance(expected_value, list)
                else True
            )
        elif operator == "greater_than":
            return actual_value > expected_value if actual_value is not None else False
        elif operator == "less_than":
            return actual_value < expected_value if actual_value is not None else False

        return False

    def _evaluate_conditions(self, conditions, sample_data):
        """Evaluate complex condition logic with all_of/any_of.

        Args:
            conditions: Dict with 'all_of', 'any_of', or direct condition fields
            sample_data: Dict containing sample settings and fields

        Returns:
            bool: True if all conditions are met
        """
        # Handle all_of (AND logic)
        if "all_of" in conditions:
            for condition_group in conditions["all_of"]:
                if "or" in condition_group:
                    # Any condition in the OR group must be true
                    if not any(
                        self._evaluate_condition(c, sample_data)
                        for c in condition_group["or"]
                    ):
                        return False
                else:
                    # Single condition must be true
                    if not self._evaluate_condition(condition_group, sample_data):
                        return False
            return True

        # Handle any_of (OR logic)
        if "any_of" in conditions:
            return any(
                self._evaluate_condition(condition, sample_data)
                for condition in conditions["any_of"]
            )

        # Single condition (direct fields like {"always": true})
        return self._evaluate_condition(conditions, sample_data)

    def _apply_conditional_rules(self, settings, rules_config, sample_data):
        """Apply conditional rules to raw_samplesheet_settings.

        Args:
            settings: Dict containing the sample settings (modified in place)
            rules_config: Dict mapping setting names to rule lists
            sample_data: Dict with current field values for condition evaluation

        Returns:
            List of applied rule names for config_sources tracking
        """
        applied_rules = []

        # Check each BCLConvert setting that has conditional rules
        for setting_name, rules_list in rules_config.items():
            for rule in rules_list:
                # Evaluate conditions
                if self._evaluate_conditions(rule["conditions"], sample_data):
                    # Apply action
                    action = rule.get("action", "set_value")
                    value = rule.get("value")

                    if action == "set_value":
                        if "raw_samplesheet_settings" not in settings:
                            settings["raw_samplesheet_settings"] = {}
                        settings["raw_samplesheet_settings"][setting_name] = value
                        applied_rules.append(f"{setting_name}:{rule['name']}")

                    # Stop after first matching rule for this setting
                    break

        return applied_rules

    def _group_samples_by_lane(self, uploaded_lims_info):
        """Group samples by lane number.

        Args:
            uploaded_lims_info: List of sample objects

        Returns:
            dict: Dictionary mapping lane numbers (str) to lists of samples
        """
        lanes_with_samples = {}
        for sample in uploaded_lims_info:
            lane = str(sample["lane"])
            if lane not in lanes_with_samples:
                lanes_with_samples[lane] = []
            lanes_with_samples[lane].append(sample)
        return lanes_with_samples

    def _get_project_info(self, sample_in_lane):
        """Extract project information from sample data.

        Args:
            sample_in_lane: Sample object from uploaded_lims_info

        Returns:
            tuple: (project_name, library_method, project_id)
        """
        sample_project = sample_in_lane.get("sample_project", "")
        project_name = sample_project.replace("__", ".", 1) if sample_project else ""
        if project_name:
            library_method = self._get_project_library_method(project_name)
            project_info = self._get_project_info_by_name(project_name)
            project_id = project_info.get("project_id", "")
        else:
            library_method = None
            project_id = ""

        return project_name, library_method, project_id

    def _build_bcl_convert_settings(self):
        """Build BCL convert settings from defaults.

        Returns:
            tuple: (bcl_convert_settings dict, config_sources list)
        """
        config, _, _ = self._get_sample_classification_config()
        bcl_settings_defaults = config.get("bcl_convert_settings", {}).get(
            "raw_samplesheet_settings", {}
        )
        bcl_convert_settings = {}
        config_sources = []

        # Apply default raw_samplesheet_settings
        if bcl_settings_defaults:
            for setting_name, setting_config in bcl_settings_defaults.items():
                bcl_convert_settings[setting_name] = setting_config.get("default")
            config_sources.append("bcl_convert_settings.raw_samplesheet_settings")

        return bcl_convert_settings, config_sources

    def _expand_named_indices(self, sample_in_lane, sample_classification):
        """Expand named indices into individual sequences.

        Args:
            sample_in_lane: Sample object from uploaded_lims_info
            sample_classification: Classification result dict

        Returns:
            tuple: (sequences_to_create list, named_index string)
        """
        index_1_value = sample_in_lane["index"]
        named_indices_file = sample_classification.get("named_indices")
        named_index = ""

        if named_indices_file:
            named_indices_dict = self.application.named_indices.get(
                named_indices_file, {}
            )

            if index_1_value in named_indices_dict:
                # Named index found - use the sequences from the dictionary
                named_index = index_1_value
                sequences_to_create = named_indices_dict[named_index]
            else:
                # Named index not found - treat as standard sample with single entry
                sequences_to_create = [
                    [index_1_value, sample_in_lane.get("index2", "")]
                ]
        else:
            # No named indices file specified - use original indices
            sequences_to_create = [[index_1_value, sample_in_lane.get("index2", "")]]

        return sequences_to_create, named_index

    def _create_sample_row(
        self,
        sample_in_lane,
        sequences,
        sample_classification,
        bcl_convert_settings,
        config_sources,
        project_name,
        project_id,
        library_method,
        named_index,
        timestamp,
        metadata,
    ):
        """Create a single sample row with all settings.

        Args:
            sample_in_lane: Sample object from uploaded_lims_info
            sequences: Index sequences [index1, index2]
            sample_classification: Classification result dict
            bcl_convert_settings: BCL convert settings dict
            config_sources: List of config sources applied
            project_name: Project name
            project_id: Project ID
            library_method: Library construction method
            named_index: Named index string (if applicable)
            timestamp: ISO format timestamp
            metadata: Run metadata

        Returns:
            dict: Complete sample row structure
        """
        # Unpack sequences (can be 1 or 2 elements)
        index_1_value = sample_in_lane["index"]
        index_1 = sequences[0] if len(sequences) > 0 else index_1_value
        index_2 = (
            sequences[1] if len(sequences) > 1 else sample_in_lane.get("index2", "")
        )

        # Normalize "NoIndex" to empty string for BCLConvert samplesheets
        if index_1.upper() == "NOINDEX":
            index_1 = ""
        if index_2.upper() == "NOINDEX":
            index_2 = ""

        # Generate OverrideCycles if not already set in raw_samplesheet_settings
        override_cycles = ""
        if (
            "OverrideCycles" not in bcl_convert_settings
            or not bcl_convert_settings["OverrideCycles"]
        ):
            run_setup = metadata.get("run_setup", "")
            recipe = sample_in_lane.get("recipe", "")
            index_lengths = sample_classification["index_length"]
            umi_config = sample_classification.get("umi_config")
            override_cycles = self._generate_override_cycles(
                run_setup, recipe, index_lengths, umi_config
            )

        calculated = {
            "other_details": {
                "named_index": named_index,
                "operator": sample_in_lane["operator"],
                "recipe": sample_in_lane["recipe"],
                "sample_ref": sample_in_lane["sample_ref"],
                "sample_type": sample_classification["sample_type"],
                "index_length": sample_classification["index_length"],
                "umi_config": sample_classification["umi_config"],
                "config_sources": config_sources,
                "library_method": library_method or "",
                "project_id": project_id or "",
            },
            "per_sample_fields": {
                "Lane": sample_in_lane["lane"],
                "Sample_ID": f"Sample_{self._strip_sample_id(sample_in_lane['sample_id'])}",
                "index": index_1,
                "index2": index_2,
                "OverrideCycles": override_cycles,
                "Sample_Name": sample_in_lane["sample_name"],
                "Sample_Project": sample_in_lane["sample_project"],
            },
            "raw_samplesheet_settings": copy.deepcopy(bcl_convert_settings),
        }

        return {
            "last_modified": timestamp,
            "library_method": library_method or "",
            "project_id": project_id or "",
            "project_name": project_name,
            "control": sample_in_lane["control"],
            "description": sample_in_lane["description"],
            "flowcell_id": sample_in_lane["flowcell_id"],
            "settings": {
                timestamp: self._new_settings_version(
                    calculated, {}, metadata.get("run_setup", "")
                )
            },
        }

    def _create_calculated_lanes(self, lanes_with_samples, timestamp, metadata):
        """Create the calculated lanes structure with sample rows.

        Args:
            lanes_with_samples: Dictionary mapping lane numbers to sample lists
            timestamp: ISO format timestamp string
            metadata: Metadata dictionary containing run_setup and other run information

        Returns:
            dict: Calculated lanes structure with UUID-keyed sample rows
        """
        calculated_lanes = {}

        for lane, samples_in_lane in lanes_with_samples.items():
            calculated_lanes[lane] = {"sample_rows": {}}

            for sample_in_lane in samples_in_lane:
                # Get project information
                project_name, library_method, project_id = self._get_project_info(
                    sample_in_lane
                )

                # Build BCL convert settings with defaults
                bcl_convert_settings, config_sources = (
                    self._build_bcl_convert_settings()
                )

                # Classify the sample type (STEPS 2-6)
                sample_classification = self._classify_sample_type(
                    sample_in_lane, library_method, metadata
                )

                # Add classification config sources
                config_sources.extend(sample_classification.get("config_sources", []))

                # Apply overrides from classification
                classification_overrides = sample_classification.get(
                    "raw_samplesheet_settings", {}
                )
                if classification_overrides:
                    bcl_convert_settings.update(classification_overrides)

                # Expand named indices if applicable
                sequences_to_create, named_index = self._expand_named_indices(
                    sample_in_lane, sample_classification
                )

                # Create a sample row for each sequence entry
                for sequences in sequences_to_create:
                    sample_uuid = str(uuid.uuid4())

                    sample_row = self._create_sample_row(
                        sample_in_lane=sample_in_lane,
                        sequences=sequences,
                        sample_classification=sample_classification,
                        bcl_convert_settings=bcl_convert_settings,
                        config_sources=config_sources,
                        project_name=project_name,
                        project_id=project_id,
                        library_method=library_method,
                        named_index=named_index,
                        timestamp=timestamp,
                        metadata=metadata,
                    )

                    calculated_lanes[lane]["sample_rows"][sample_uuid] = sample_row

        return calculated_lanes

    def _calculate_samplesheet_settings(
        self,
        bcl_settings,
        other_details,
        per_sample_fields,
    ):
        """Calculate the final samplesheet settings for a sample by applying Stage 2 rules.

        This applies samplesheet_generation_rules (conditional rules) to the Stage 1
        raw_samplesheet_settings to determine what will actually appear in the samplesheet.

        Args:
            bcl_settings: Dict with raw_samplesheet_settings from Stage 1
            other_details: Dict with other_details (sample_type, umi_config, etc.)
            per_sample_fields: Dict with per-sample fields (Sample_Project, etc.)

        Returns:
            dict: Final BCLConvert settings after Stage 2 rules (filtered, no EXCLUDE/None)
        """
        # Copy the Stage 1 raw_samplesheet_settings — never mutate stored data
        bcl_settings = dict(bcl_settings)

        # Build condition-evaluation context from other_details
        index_length = other_details.get("index_length") or [0, 0]
        samplesheet_sample_data = {
            "sample_type": other_details.get("sample_type"),
            "umi_config": other_details.get("umi_config"),
            "named_index": other_details.get("named_index"),
            "index1_length": index_length[0],
            "index2_length": index_length[1],
        }

        # Get global samplesheet generation rules from config (Stage 2)
        config, _, _ = self._get_sample_classification_config()
        global_samplesheet_rules = config.get("samplesheet_generation_rules", {})

        # STAGE 2: Apply global samplesheet generation rules
        if global_samplesheet_rules:
            rule_settings = {"raw_samplesheet_settings": bcl_settings}
            self._apply_conditional_rules(
                rule_settings, global_samplesheet_rules, samplesheet_sample_data
            )
            bcl_settings = rule_settings["raw_samplesheet_settings"]

        # Filter out None and EXCLUDE values — they must not appear in samplesheets
        bcl_settings_filtered = {
            k: v for k, v in bcl_settings.items() if v is not None and v != "EXCLUDE"
        }

        return bcl_settings_filtered

    @staticmethod
    def _settings_layers(version, default_raw_settings=None):
        """Return copies of a settings version's calculated sections and overrides.

        A version holds the values calculated from LIMS and the configuration
        under "calculated", and the expert's edits under "overrides", keyed by
        field name. Versions written before overrides existed only hold the
        sections, which then count as calculated.
        """
        if "calculated" in version:
            calculated = version["calculated"]
            overrides = version.get("overrides", {})
        else:
            calculated = {s: version[s] for s in SETTINGS_SECTIONS if s in version}
            overrides = {}
        calculated = copy.deepcopy(calculated)
        calculated.setdefault("per_sample_fields", {})
        calculated.setdefault("other_details", {})
        # Backfill raw_samplesheet_settings for versions written before it
        # existed - downstream tools require it to be present
        if "raw_samplesheet_settings" not in calculated:
            calculated["raw_samplesheet_settings"] = copy.deepcopy(
                default_raw_settings or {}
            )
        return calculated, copy.deepcopy(overrides)

    def _effective_sections(self, calculated, overrides, run_setup, skip=None):
        """Return the sections a sample ends up with once its overrides apply.

        Each override replaces its calculated value. Overridden indexes,
        recipe or UMI position give new OverrideCycles and index lengths,
        unless those are overridden too.

        Args:
            calculated: Calculated sections of a settings version
            overrides: Overrides of that version
            run_setup: The run's run_setup, for OverrideCycles
            skip: An override to leave out, to find the value it replaces
        """
        active = {key: o["value"] for key, o in overrides.items() if key != skip}
        sections = copy.deepcopy(calculated)
        for key, value in active.items():
            if key not in CYCLE_OUTPUTS:
                sections[OVERRIDE_SECTIONS[key]][key] = value

        if CYCLE_INPUTS & active.keys():
            self._calculate_cycles(sections, run_setup)
        for key in CYCLE_OUTPUTS & active.keys():
            sections[OVERRIDE_SECTIONS[key]][key] = active[key]
        return sections

    def _calculate_cycles(self, sections, run_setup):
        """Set index lengths and OverrideCycles from the sample's indexes,
        recipe and UMI position, in place."""
        fields = sections["per_sample_fields"]
        details = sections["other_details"]
        index_lengths = [
            len(fields.get("index") or ""),
            len(fields.get("index2") or ""),
        ]
        details["index_length"] = index_lengths
        fields["OverrideCycles"] = self._generate_override_cycles(
            run_setup,
            details.get("recipe", ""),
            index_lengths,
            details.get("umi_config"),
        )

    def _sheet_settings(self, calculated, overrides, sections, skip=None):
        """Return the sheet-level settings of a sample.

        Stage 2 rules run on the calculated settings, then overridden settings
        replace theirs, so a rule never undoes an expert's edit.
        """
        settings = self._calculate_samplesheet_settings(
            calculated.get("raw_samplesheet_settings", {}),
            sections.get("other_details", {}),
            sections.get("per_sample_fields", {}),
        )
        for key, override in overrides.items():
            if key != skip and OVERRIDE_SECTIONS[key] == "raw_samplesheet_settings":
                settings[key] = override["value"]
        return {k: v for k, v in settings.items() if v is not None and v != "EXCLUDE"}

    def _version_sheet_settings(self, version):
        """Return the sheet-level settings of a stored settings version."""
        if "calculated" in version:
            return self._sheet_settings(
                version["calculated"], version.get("overrides", {}), version
            )
        return self._calculate_samplesheet_settings(
            version.get("raw_samplesheet_settings", {}),
            version.get("other_details", {}),
            version.get("per_sample_fields", {}),
        )

    def _calculated_value(self, calculated, overrides, key, run_setup):
        """Return the value a field would have without its override."""
        sections = self._effective_sections(calculated, overrides, run_setup, key)
        section = OVERRIDE_SECTIONS[key]
        if section == "raw_samplesheet_settings":
            return self._sheet_settings(calculated, overrides, sections, key).get(key)
        value = sections[section].get(key)
        if value is None and key in BARCODE_MISMATCH_INDEXES:
            # The value the samplesheet would get: from the rules, else the
            # default for a row with that index
            sheet_value = self._sheet_settings(calculated, overrides, sections).get(key)
            index = sections["per_sample_fields"].get(BARCODE_MISMATCH_INDEXES[key])
            if sheet_value is not None:
                value = sheet_value
            elif index:
                value = DEFAULT_BARCODE_MISMATCHES
        return value

    def _new_settings_version(self, calculated, overrides, run_setup):
        """Build a settings version from its calculated sections and overrides.

        Besides the two layers, the version stores the values that apply, in
        the sections the editor and samplesheet generation read, and per
        override the calculated value it replaces now. "changed" marks an
        override whose calculated value is no longer the one the expert saw,
        after a reupload or a configuration change.
        """
        version = {"calculated": calculated, "overrides": overrides}
        version.update(self._effective_sections(calculated, overrides, run_setup))
        version["samplesheet_settings"] = self._version_sheet_settings(version)
        version["override_status"] = {}
        for key, override in overrides.items():
            current = self._calculated_value(calculated, overrides, key, run_setup)
            version["override_status"][key] = {
                "calculated": current,
                "changed": current != override.get("replaced"),
            }
        return version

    def _refresh_settings_version(self, version, run_setup):
        """Recalculate the stored values of a settings version in place."""
        if "calculated" in version:
            version.update(
                self._new_settings_version(
                    *self._settings_layers(version), run_setup=run_setup
                )
            )
        else:
            version["samplesheet_settings"] = self._version_sheet_settings(version)

    def _recalculate_all_samplesheet_settings(self, calculated_lanes, run_setup=""):
        """Recalculate the stored settings of every sample's latest version.

        This should be called when the document is updated, so the stored
        values reflect the current Stage 2 rules and overrides.

        Args:
            calculated_lanes: Dictionary of calculated lanes with sample data
            run_setup: The run's run_setup, for OverrideCycles

        Returns:
            None (modifies calculated_lanes in place)
        """
        logging.debug(
            f"_recalculate_all_samplesheet_settings called for {len(calculated_lanes)} lanes"
        )
        for lane_key, lane_data in calculated_lanes.items():
            logging.debug(
                f"Processing lane {lane_key} with {len(lane_data.get('sample_rows', {}))} samples"
            )
            for sample_uuid, sample in lane_data["sample_rows"].items():
                # Get the latest settings version
                settings_versions = sorted(sample["settings"].keys(), reverse=True)
                if settings_versions:
                    try:
                        self._refresh_settings_version(
                            sample["settings"][settings_versions[0]], run_setup
                        )
                    except Exception:
                        logging.exception(
                            f"Error updating samplesheet settings for sample {sample_uuid} in lane {lane_key}"
                        )

    @staticmethod
    def _without_date(samplesheet):
        """A samplesheet with its Header Date left out, for comparing content."""
        return {
            **samplesheet,
            "Header": {
                key: value
                for key, value in samplesheet.get("Header", {}).items()
                if key != "Date"
            },
        }

    def _keep_unchanged_dates(self, samplesheets, previous_samplesheets):
        """Give each samplesheet whose content is unchanged its previous Date.

        Downstream demultiplexing treats any change to a lane's samplesheet as a
        reason to demultiplex the lane again, so only samplesheets that really
        changed get a new Date.
        """
        previous_dates = []
        for previous in previous_samplesheets or []:
            date = previous.get("Header", {}).get("Date")
            if date:
                previous_dates.append((self._without_date(previous), date))
        for samplesheet in samplesheets:
            content = self._without_date(samplesheet)
            for previous_content, date in previous_dates:
                if previous_content == content:
                    samplesheet["Header"]["Date"] = date
                    break

    def _generate_samplesheets(
        self, flowcell_id, calculated_lanes, previous_samplesheets=None
    ):
        """Generate Illumina v2 samplesheets grouped by lane and BCLConvert settings.

        Stage 3: Samplesheet Assembly - Groups samples by their samplesheet_settings
        and creates final samplesheet structures. The samplesheet_settings (Stage 2 output
        are used as input but never mutated.

        Args:
            flowcell_id: Flowcell identifier
            calculated_lanes: Dictionary of calculated lanes with sample data
            previous_samplesheets: The samplesheets stored before this change;
                any that is unchanged apart from its Date keeps that Date

        Returns:
            list: List of samplesheet dictionaries as structured JSON
        """
        logging.debug(
            f"_generate_samplesheets called for flowcell {flowcell_id} with {len(calculated_lanes)} lanes"
        )
        samplesheets = []

        # Process each lane
        for lane, lane_data in calculated_lanes.items():
            logging.debug(f"Generating samplesheet for lane {lane}")
            # Group samples by their effective settings (from Stage 2)
            settings_groups = {}

            for sample_uuid, sample in lane_data["sample_rows"].items():
                # Skip deleted samples - they should not appear in samplesheets
                if sample.get("deleted", False):
                    continue

                # Get the latest settings version
                settings_versions = sorted(sample["settings"].keys(), reverse=True)
                if not settings_versions:
                    continue

                latest_settings = sample["settings"][settings_versions[0]]

                # Sheet-level settings after Stage 2 rules and overrides
                bcl_settings_filtered = self._version_sheet_settings(latest_settings)

                # Extract per-sample barcode mismatch settings before grouping
                # These should not affect which samplesheet a sample goes into
                per_sample_mismatches = {}
                if "BarcodeMismatchesIndex1" in bcl_settings_filtered:
                    per_sample_mismatches["BarcodeMismatchesIndex1"] = (
                        bcl_settings_filtered.pop("BarcodeMismatchesIndex1")
                    )
                if "BarcodeMismatchesIndex2" in bcl_settings_filtered:
                    per_sample_mismatches["BarcodeMismatchesIndex2"] = (
                        bcl_settings_filtered.pop("BarcodeMismatchesIndex2")
                    )

                # Also check per_sample_fields for values set via API edit.
                # A null value there means "use default", so it does not
                # override the value from the rules
                fields = latest_settings.get("per_sample_fields", {})
                if fields.get("BarcodeMismatchesIndex1") is not None:
                    per_sample_mismatches["BarcodeMismatchesIndex1"] = fields[
                        "BarcodeMismatchesIndex1"
                    ]
                if fields.get("BarcodeMismatchesIndex2") is not None:
                    per_sample_mismatches["BarcodeMismatchesIndex2"] = fields[
                        "BarcodeMismatchesIndex2"
                    ]

                settings_key = json.dumps(bcl_settings_filtered, sort_keys=True)

                if settings_key not in settings_groups:
                    settings_groups[settings_key] = {
                        "bcl_settings": bcl_settings_filtered,
                        "samples": [],
                    }

                # Build sample data for samplesheet
                sample_data = {
                    "Lane": lane,
                    "Sample_ID": fields.get("Sample_ID", ""),
                    "Sample_Name": fields.get(
                        "Sample_Name", fields.get("Sample_ID", "")
                    ),
                    "index": fields.get("index", ""),
                    "index2": fields.get("index2", ""),
                    "Sample_Project": fields.get("Sample_Project", ""),
                    "OverrideCycles": fields.get("OverrideCycles", ""),
                }

                # Every row with an index gets its mismatch value, set or not:
                # bcl-convert rejects an empty cell once any row in the sheet
                # has the column, and demux_realm prints the rows as they are.
                # Per BCLConvert spec: these can only be specified when index 1/2 is present
                if fields.get("index", ""):
                    sample_data["BarcodeMismatchesIndex1"] = per_sample_mismatches.get(
                        "BarcodeMismatchesIndex1", DEFAULT_BARCODE_MISMATCHES
                    )
                if fields.get("index2", ""):
                    sample_data["BarcodeMismatchesIndex2"] = per_sample_mismatches.get(
                        "BarcodeMismatchesIndex2", DEFAULT_BARCODE_MISMATCHES
                    )

                settings_groups[settings_key]["samples"].append(sample_data)

            # Create one samplesheet per settings group
            for settings_idx, (settings_key, group) in enumerate(
                settings_groups.items()
            ):
                # Same columns on every row, since demux_realm prints them as
                # they are; a row without index2 gets an empty
                # BarcodeMismatchesIndex2 cell
                columns = {key for sample in group["samples"] for key in sample}
                for sample in group["samples"]:
                    for key in columns - sample.keys():
                        sample[key] = ""

                # Get unique projects for this group
                projects = sorted(
                    set(
                        sample["Sample_Project"] or "Unknown"
                        for sample in group["samples"]
                    )
                )

                # Fixed Index2 settings, added here (not in bcl_settings) so they
                # never split samples into separate settings groups. bcl-convert
                # rejects RunInfoIndex2ReverseComplement when RunInfo.xml has no
                # Index2 read; OverrideCycles covers every RunInfo.xml read.
                index2_settings = (
                    {
                        "Index2ColumnReverseComplement": "N",
                        "RunInfoIndex2ReverseComplement": "N",
                    }
                    if any(
                        _has_index2_read(sample.get("OverrideCycles") or "")
                        for sample in group["samples"]
                    )
                    else {}
                )

                # Build structured samplesheet
                samplesheet = {
                    "lane": lane,
                    "projects": projects,
                    "settings_index": settings_idx,
                    "sample_count": len(group["samples"]),
                    "filename": f"Lane{lane}_{'_'.join(projects)}_{settings_idx}.csv",
                    "Header": {
                        "FileFormatVersion": "2",
                        "RunName": flowcell_id,
                        "Date": datetime.datetime.now(datetime.UTC).strftime(
                            "%Y-%m-%d"
                        ),
                    },
                    "BCLConvert_Settings": {
                        **group["bcl_settings"],
                        **index2_settings,
                    },
                    "BCLConvert_Data": group["samples"],
                }

                samplesheets.append(samplesheet)

        # Sort by lane and settings index
        samplesheets.sort(key=lambda x: (int(x["lane"]), x["settings_index"]))

        self._keep_unchanged_dates(samplesheets, previous_samplesheets)
        return samplesheets

    def _create_document(self, flowcell_id, metadata, uploaded_lims_info, timestamp):
        """Create the complete demux sample info document structure.

        Args:
            flowcell_id: Flowcell identifier
            metadata: Metadata dictionary
            uploaded_lims_info: List of sample objects
            timestamp: ISO format timestamp string

        Returns:
            dict: Complete document structure ready for database
        """
        # Group samples by lane
        lanes_with_samples = self._group_samples_by_lane(uploaded_lims_info)

        # Create calculated lanes structure
        calculated_lanes = self._create_calculated_lanes(
            lanes_with_samples, timestamp, metadata
        )

        # Generate samplesheets
        samplesheets = self._generate_samplesheets(flowcell_id, calculated_lanes)

        # Add first_generated timestamp to metadata
        metadata["first_generated"] = timestamp

        # Construct the full document
        document = {
            "flowcell_id": flowcell_id,
            "metadata": metadata,
            "uploaded_lims_info": uploaded_lims_info,
            "calculated": {
                "version_history": {
                    timestamp: {
                        "generated_by": self.get_current_user().email
                        if self.get_current_user()
                        else None,
                        "autogenerated": True,
                        "comment": "Uploaded from LIMS",
                        "auto_run": True,
                        "config_version": self._config_version,
                    }
                },
                "lanes": calculated_lanes,
            },
            "samplesheets": samplesheets,
            "config_version": self._config_version,
        }

        return document

    def _build_reupload_index(self, document):
        """Build a reverse matching index from existing sample_rows.

        Maps (lane, sample_id, index, index2) -> [uuid, ...] for
        all samples (including deleted ones, since re-upload can
        recover them).

        Args:
            document: The existing demux sample info document

        Returns:
            dict: Mapping of tuple keys to lists of UUIDs
        """
        index = {}
        calculated = document.get("calculated", {})
        lanes = calculated.get("lanes", {})

        for lane_key, lane_data in lanes.items():
            sample_rows = lane_data.get("sample_rows", {})
            for sample_uuid, sample_row in sample_rows.items():
                settings_versions = sorted(
                    sample_row.get("settings", {}).keys(), reverse=True
                )
                if not settings_versions:
                    continue
                latest = sample_row["settings"][settings_versions[0]]
                # Match on the values from LIMS, so a sample whose ID or
                # index an expert overrode is still found
                calculated, _ = self._settings_layers(latest)
                per_sample = calculated["per_sample_fields"]

                # Strip "Sample_" prefix from Sample_ID to match CSV format
                sample_id = self._strip_sample_id(per_sample.get("Sample_ID", ""))
                lane = str(per_sample.get("Lane", lane_key))

                key = (
                    lane,
                    sample_id,
                    per_sample.get("index", ""),
                    per_sample.get("index2", ""),
                )
                index.setdefault(key, []).append(sample_uuid)

        return index

    def _resolve_csv_sample(self, csv_row, metadata):
        """Resolve a CSV row through classification and named index expansion.

        Returns the effective (possibly expanded) index sequences and the
        classification result so the caller can use them for matching or
        for creating the full sample row later.

        Args:
            csv_row: A single sample dict from uploaded_lims_info
            metadata: Run metadata dict

        Returns:
            tuple: (effective_index, effective_index2, classification_result,
                    project_name, project_id)
        """
        self._get_sample_classification_config()
        project_name, library_method, project_id = self._get_project_info(csv_row)

        sample_classification = self._classify_sample_type(
            csv_row,
            library_method,
            metadata,
        )

        sequences, _ = self._expand_named_indices(csv_row, sample_classification)

        # sequences is [[index1, index2]] for single-entry samples
        first_sequence = sequences[0] if sequences else []
        index_1 = first_sequence[0] if first_sequence else csv_row.get("index", "")
        index_2 = (
            first_sequence[1] if len(first_sequence) > 1 else csv_row.get("index2", "")
        )

        return index_1, index_2, sample_classification, project_name, project_id

    def _reupload_match_samples(self, csv_samples, db_index):
        """Match CSV rows against the DB index using exact-key lookup.

        For each CSV row, the effective key is looked up in the DB index.
        If there is exactly one match, the CSV row is considered an update
        for that UUID. If there are zero or multiple matches, the CSV row
        is treated as a new sample (no match). Remaining DB entries that
        were never matched by any CSV row are orphaned for deletion.

        Each csv_sample dict is expected to have '_reupload_key' set by the
        caller before invoking this method.

        Args:
            csv_samples: List of sample dicts from uploaded_lims_info,
                         each with an added '_reupload_key' tuple.
            db_index: Reverse index from _build_reupload_index, keyed by
                      (lane, sample_id, index, index2) -> [uuid, ...]

        Returns:
            tuple: (matched, created, orphaned_uuids)
                matched: dict mapping uuid -> csv sample
                created: list of csv sample dicts (no DB match)
                orphaned_uuids: set of UUIDs to soft-delete
        """
        matched = {}
        orphaned_uuids = set()
        matched_csv_indices = set()

        for i, csv_sample in enumerate(csv_samples):
            csv_key = csv_sample["_reupload_key"]
            candidates = db_index.pop(csv_key, [])

            if len(candidates) == 1:
                matched[candidates[0]] = csv_sample
                matched_csv_indices.add(i)
            elif len(candidates) > 1:
                # Multiple candidates (e.g., duplicate Sample_ID on
                # the same lane with different indices) - all
                # candidates become orphans
                orphaned_uuids.update(candidates)

        for key_uuids in db_index.values():
            orphaned_uuids.update(key_uuids)

        created = [
            csv_samples[i]
            for i in range(len(csv_samples))
            if i not in matched_csv_indices
        ]

        return matched, created, orphaned_uuids

    def _apply_reupload(self, flowcell_id, document, post_data, dry_run, comment=None):
        """Apply a re-upload (reconciles CSV data against existing document).

        Steps:
        1. Validate and parse the CSV data
        2. Build the reupload matching index
        3. Match CSV rows to existing UUIDs, create new UUIDs for unmatched,
           mark missing UUIDs as deleted
        4. Build new sample structures from CSV
        5. Merge matched samples, add new samples, soft-delete orphans
        6. Regenerate samplesheets

        Args:
            flowcell_id: The flowcell identifier
            document: The existing document to update
            post_data: The raw POST body (JSON dict)
            dry_run: If True, return preview without saving
            comment: Optional user-provided override comment

        Returns:
            None (sets HTTP status and writes response)
        """
        is_valid, error_message, metadata, uploaded_lims_info = (
            self._validate_post_data(post_data)
        )
        if not is_valid:
            self.set_status(400)
            self.write(json.dumps({"error": error_message}))
            return

        # Support optional "comment" field from frontend
        if comment is None:
            comment = post_data.get("comment", "").strip() or None

        # Load classification config (needed for _classify_sample_type etc.)
        self._get_sample_classification_config()

        original_rev = document.get("_rev")
        timestamp = datetime.datetime.now(datetime.UTC).isoformat(
            timespec="milliseconds"
        )

        # Build the reverse index for matching
        db_index = self._build_reupload_index(document)

        # Resolve each CSV sample through classification to get effective indexes
        resolved_samples = []
        for csv_row in uploaded_lims_info:
            (
                effective_index,
                effective_index2,
                sample_class,
                project_name,
                project_id,
            ) = self._resolve_csv_sample(csv_row.copy(), metadata)
            # Attach derived data back to the row for later use
            resolved_row = dict(csv_row)
            resolved_row["project_name"] = project_name
            resolved_row["project_id"] = project_id
            resolved_row["_matched_class"] = sample_class
            sample_id = self._strip_sample_id(csv_row.get("sample_id", ""))
            resolved_row["_reupload_key"] = (
                str(resolved_row["lane"]),
                sample_id,
                effective_index,
                effective_index2,
            )
            resolved_samples.append(resolved_row)

        # Match CSV rows to DB entries
        matched, created, orphaned_uuids = self._reupload_match_samples(
            resolved_samples, db_index
        )

        # Build full sample rows for all CSV data using the same pipeline as POST
        lanes_with_samples = self._group_samples_by_lane(uploaded_lims_info)
        new_calculated_lanes = self._create_calculated_lanes(
            lanes_with_samples, timestamp, metadata
        )

        # 1) Update metadata fields (keep first_generated, projects, etc.)
        metadata_changes = []
        for field in (
            "run_setup",
            "num_lanes",
            "instrument_type",
            "run_mode",
            "setup_lims_step_id",
        ):
            if field in metadata:
                old_value = document["metadata"].get(field)
                new_value = metadata[field]
                # Don't report a separator-only change (e.g. from a legacy
                # underscore run_setup) as a metadata change
                if field == "run_setup":
                    is_changed = normalize_run_setup(old_value) != new_value
                else:
                    is_changed = old_value != new_value
                if is_changed:
                    metadata_changes.append(
                        {
                            "field": field,
                            "old": old_value,
                            "new": new_value,
                        }
                    )
                document["metadata"][field] = metadata[field]

        # 2) Merge matched sample rows — add new settings on top of existing
        updated_uuids = set()
        for old_uuid, resolved_row in matched.items():
            key = resolved_row["_reupload_key"]
            lane_key = key[0]
            # Find the created uuid in new_calculated_lanes that shares the same key
            new_calculated_uuid = None
            for candidate_uuid, candidate_row in new_calculated_lanes[lane_key][
                "sample_rows"
            ].items():
                latest_ts = max(candidate_row["settings"].keys())
                latest = candidate_row["settings"][latest_ts]
                if str(latest["per_sample_fields"]["Lane"]) == lane_key:
                    if (
                        self._strip_sample_id(
                            latest["per_sample_fields"].get("Sample_ID", "")
                        )
                        == key[1]
                        and latest["per_sample_fields"].get("index", "") == key[2]
                        and latest["per_sample_fields"].get("index2", "") == key[3]
                    ):
                        new_calculated_uuid = candidate_uuid
                        break

            if new_calculated_uuid is not None:
                new_settings_entry = new_calculated_lanes[lane_key]["sample_rows"][
                    new_calculated_uuid
                ]["settings"]
                existing_row = document["calculated"]["lanes"][lane_key]["sample_rows"][
                    old_uuid
                ]
                # The new calculated values keep the expert's overrides
                previous = existing_row["settings"][max(existing_row["settings"])]
                _, overrides = self._settings_layers(previous)
                for new_ts, new_version in new_settings_entry.items():
                    existing_row["settings"][new_ts] = self._new_settings_version(
                        copy.deepcopy(new_version["calculated"]),
                        copy.deepcopy(overrides),
                        metadata["run_setup"],
                    )
                existing_row["last_modified"] = timestamp
                updated_uuids.add(old_uuid)

        # 3) Add newly created samples
        for resolved_row in created:
            key = resolved_row["_reupload_key"]
            lane_key = key[0]
            if lane_key not in new_calculated_lanes:
                continue
            for cand_uuid, cand_row in new_calculated_lanes[lane_key][
                "sample_rows"
            ].items():
                latest_ts = max(cand_row["settings"].keys())
                latest = cand_row["settings"][latest_ts]
                sample_id = self._strip_sample_id(resolved_row.get("sample_id", ""))
                if (
                    (
                        self._strip_sample_id(
                            latest["per_sample_fields"].get("Sample_ID", "")
                        )
                        == sample_id
                    )
                    and str(latest["per_sample_fields"]["Lane"]) == lane_key
                    and latest["per_sample_fields"].get("index", "") == key[2]
                    and latest["per_sample_fields"].get("index2", "") == key[3]
                ):
                    if lane_key not in document["calculated"]["lanes"]:
                        document["calculated"]["lanes"][lane_key] = {"sample_rows": {}}
                    document["calculated"]["lanes"][lane_key]["sample_rows"][
                        cand_uuid
                    ] = cand_row
                    break

        # 4) Soft-delete orphaned UUIDs
        for uuid_to_delete in orphaned_uuids:
            self._delete_orphaned_sample(document, uuid_to_delete, timestamp)

        # 5) Update version history
        if "version_history" not in document["calculated"]:
            document["calculated"]["version_history"] = {}

        uploader = self.get_current_user().email if self.get_current_user() else None
        if comment:
            user_comment = comment
        else:
            user_comment = (
                f"Re-upload matched={len(matched)}, created={len(created)}, "
                f"deleted={len(orphaned_uuids)}"
            )

        document["calculated"]["version_history"][timestamp] = {
            "generated_by": uploader,
            "autogenerated": True,
            "comment": user_comment,
            # TODO: Re-uploads currently trigger an automatic downstream run;
            # revisit when the auto_run=False approval flow is implemented
            "auto_run": True,
            "config_version": self._config_version,
        }
        document["config_version"] = self._config_version

        # 6) Recalculate and regenerate samplesheets
        calculated_lanes = document.get("calculated", {}).get("lanes", {})
        self._recalculate_all_samplesheet_settings(
            calculated_lanes, document["metadata"].get("run_setup", "")
        )
        samplesheets = self._generate_samplesheets(
            flowcell_id, calculated_lanes, document.get("samplesheets")
        )
        document["samplesheets"] = samplesheets

        # 7) If dry-run, return the merge preview
        if dry_run:
            self.set_status(200)
            self.set_header("Content-type", "application/json")
            self.write(
                json.dumps(
                    {
                        "status": "dry_run",
                        "message": "Dry run - reupload not saved",
                        "flowcell_id": flowcell_id,
                        "timestamp": timestamp,
                        "is_reupload": True,
                        "summary": {
                            "matched": len(matched),
                            "created": len(created),
                            "deleted": len(orphaned_uuids),
                        },
                        "changes": {
                            "matched": [
                                {
                                    "uuid": u,
                                    "sample_id": self._get_sample_id_from_row(
                                        document, u
                                    ),
                                }
                                for u in matched.keys()
                            ],
                            "new_samples": [
                                {
                                    "lane": r["_reupload_key"][0],
                                    "sample_id": r.get("sample_id", ""),
                                }
                                for r in created
                            ],
                            "deleted": [
                                self._get_sample_id_from_doc(document, u)
                                for u in orphaned_uuids
                            ],
                            "metadata": metadata_changes,
                        },
                        "document": document,
                    }
                )
            )
            return

        # 8) Save to database with conflict detection
        current_rev = document.get("_rev")
        if current_rev != original_rev:
            self.set_status(409)
            self.write(
                json.dumps(
                    {
                        "error": "Document was modified by another user. Please refresh and try again.",
                        "error_code": "DOCUMENT_CONFLICT",
                    }
                )
            )
            return

        response = self.application.cloudant.post_document(
            db="demux_sample_info", document=document
        ).get_result()

        if not response.get("ok"):
            self.set_status(500)
            self.write(
                json.dumps(
                    {
                        "error": "Failed to update document in database",
                        "response": response,
                    }
                )
            )
            return

        updated_doc = self.application.cloudant.get_document(
            db="demux_sample_info", doc_id=document["_id"]
        ).get_result()

        # Remove CouchDB-specific fields for the response
        for field in ("_id", "_rev"):
            updated_doc.pop(field, None)

        self.set_status(200)
        self.set_header("Content-type", "application/json")
        self.write(
            json.dumps(
                {
                    "status": "success",
                    "message": "Demux sample info updated successfully",
                    "flowcell_id": flowcell_id,
                    "timestamp": timestamp,
                    "document": updated_doc,
                }
            )
        )

    @staticmethod
    def _strip_sample_id(sample_id_str):
        """Strip all occurrences of the ``Sample_`` prefix."""
        s = str(sample_id_str)
        while s.startswith("Sample_"):
            s = s[len("Sample_") :]
        return s

    def _get_sample_id_from_row(self, document, uuid):
        """Return the Sample_ID of an existing sample_row (None if not found)."""
        for lane_data in document.get("calculated", {}).get("lanes", {}).values():
            row = lane_data.get("sample_rows", {}).get(uuid)
            if row:
                versions = sorted(row.get("settings", {}).keys(), reverse=True)
                if versions:
                    return (
                        row["settings"][versions[0]]
                        .get("per_sample_fields", {})
                        .get("Sample_ID", "")
                    )
        return ""

    def _get_sample_id_from_doc(self, document, uuid):
        """Return a summary string for a deleted sample."""
        sid = self._get_sample_id_from_row(document, uuid)
        return f"{sid} ({uuid})"

    def _delete_orphaned_sample(self, document, uuid, timestamp):
        """Mark an existing sample row as deleted."""
        for lane_data in document.get("calculated", {}).get("lanes", {}).values():
            if uuid not in lane_data.get("sample_rows", {}):
                continue
            sample_row = lane_data["sample_rows"][uuid]
            if sample_row.get("deleted", False):
                continue  # already marked deleted
            sample_row["deleted"] = True
            sample_row["deleted_at"] = timestamp
            sample_row["deleted_by"] = (
                self.get_current_user().email if self.get_current_user() else None
            )
            sample_row["last_modified"] = timestamp
            return

    def post(self, flowcell_id):
        """Accept POST request with metadata and uploaded_lims_info to create/update demux sample info document."""
        try:
            # Parse the request body
            post_data = tornado.escape.json_decode(self.request.body)

            # Check for dry-run mode
            dry_run = self.get_argument("dry_run", "false").lower() == "true"

            # Validate input data
            is_valid, error_message, metadata, uploaded_lims_info = (
                self._validate_post_data(post_data)
            )
            if not is_valid:
                self.set_status(400)
                self.write(json.dumps({"error": error_message}))
                return

            # Create timestamp for this operation (UTC)
            timestamp = datetime.datetime.now(datetime.UTC).isoformat(
                timespec="milliseconds"
            )

            # Check if document already exists for this flowcell (before dry_run check
            # so dry_run for existing docs goes through the reupload path)
            view_result = self.application.cloudant.post_view(
                db="demux_sample_info",
                ddoc="info",
                view="flowcell_id",
                key=flowcell_id,
            ).get_result()

            existing_rows = view_result.get("rows", [])

            if existing_rows:
                # Document already exists - handle as reupload
                document = self._fetch_document_by_flowcell_id(flowcell_id)
                if not document:
                    self.set_status(500)
                    self.write(
                        json.dumps(
                            {
                                "error": "View hit but document fetch failed",
                            }
                        )
                    )
                    return
                return self._apply_reupload(flowcell_id, document, post_data, dry_run)

            # Document doesn't exist - build it (for dry_run or creation)
            document = self._create_document(
                flowcell_id, metadata, uploaded_lims_info, timestamp
            )

            # If dry-run, return the document without saving
            if dry_run:
                self.set_status(200)
                self.set_header("Content-type", "application/json")
                self.write(
                    json.dumps(
                        {
                            "status": "dry_run",
                            "message": "Dry run - document not saved to database",
                            "flowcell_id": flowcell_id,
                            "timestamp": timestamp,
                            "document": document,
                        }
                    )
                )
                return

            # Create new document
            response = self.application.cloudant.post_document(
                db="demux_sample_info", document=document
            ).get_result()

            if not response.get("ok"):
                self.set_status(500)
                self.write(
                    json.dumps(
                        {
                            "error": "Failed to save document to database",
                            "response": response,
                        }
                    )
                )
                return

            self.set_status(201)
            self.set_header("Content-type", "application/json")
            self.write(
                json.dumps(
                    {
                        "status": "success",
                        "message": "Demux sample info created successfully",
                        "flowcell_id": flowcell_id,
                        "timestamp": timestamp,
                    }
                )
            )

        except ApiException as db_error:
            self.set_status(500)
            self.write(json.dumps({"error": f"Database error: {str(db_error)}"}))
            return

        except json.JSONDecodeError as e:
            self.set_status(400)
            self.write(json.dumps({"error": f"Invalid JSON in request body: {str(e)}"}))
        except (ApiException, KeyError, AttributeError, TypeError, ValueError) as e:
            self.set_status(500)
            self.write(json.dumps({"error": f"Internal server error: {str(e)}"}))

    def put(self, flowcell_id):
        """Accept PUT request to update calculated sample settings.

        Expected payload:
        {
            "flowcell_id": "...",
            "edited_settings": {
                "lane_1": {
                    "uuid123": {
                        "sample_id": "new_value",
                        "index": "ATCG",
                        ...
                    }
                }
            }
        }
        """
        logging.info(f"PUT request received for flowcell: {flowcell_id}")
        logging.debug(f"Request body size: {len(self.request.body)} bytes")
        try:
            # Parse the request body
            put_data = tornado.escape.json_decode(self.request.body)
            logging.debug("Successfully parsed JSON request body")

            if "edited_settings" not in put_data:
                self.set_status(400)
                self.write(
                    json.dumps({"error": "Missing required field: 'edited_settings'"})
                )
                return

            edited_settings = put_data["edited_settings"]
            user_comment = put_data.get("comment", "").strip()
            logging.debug(
                f"Processing edited_settings for {len(edited_settings)} lanes"
            )

            # Load the active configuration to initialize _config_version
            # This must be called before _config_version is used later in the method
            self._get_sample_classification_config()

            # Stage 1 defaults from the active config, used to backfill
            # raw_samplesheet_settings for samples that lack it
            default_raw_settings, _ = self._build_bcl_convert_settings()

            # Fetch the existing document
            try:
                document = self._fetch_document_by_flowcell_id(flowcell_id)

                if not document:
                    self.set_status(404)
                    self.write(
                        json.dumps(
                            {
                                "error": f"No demux sample info found for flowcell {flowcell_id}"
                            }
                        )
                    )
                    return

                # Store the original revision for conflict detection
                original_rev = document.get("_rev")
                logging.debug(
                    f"Document fetched successfully, revision: {original_rev}"
                )

            except ApiException as db_error:
                logging.exception(
                    f"Database error fetching document for flowcell {flowcell_id}"
                )
                self.set_status(500)
                self.write(
                    json.dumps(
                        {"error": f"Database error fetching document: {str(db_error)}"}
                    )
                )
                return

            # Create timestamp for this update
            timestamp = datetime.datetime.now(datetime.UTC).isoformat(
                timespec="milliseconds"
            )

            run_setup = document.get("metadata", {}).get("run_setup", "")
            editor = self.get_current_user().email if self.get_current_user() else None

            # Track which samples were changed
            modified_samples = set()
            added_samples = set()

            # Validation function for raw_samplesheet_settings
            def validate_bcl_setting(field_key, value):
                """Validate raw_samplesheet_settings values."""
                # Allow None (null) values - they mean "use default"
                if value is None:
                    return True
                if field_key in ["trim_umi", "create_fastq_for_index_reads"]:
                    # Boolean fields
                    if not isinstance(value, bool):
                        raise ValueError(
                            f"{field_key} must be a boolean value (true/false)"
                        )
                elif field_key in [
                    "barcode_mismatches_index1",
                    "barcode_mismatches_index2",
                ]:
                    # Integer fields with barcode mismatch range (0-2 per BCLConvert spec)
                    if not isinstance(value, int):
                        raise ValueError(f"{field_key} must be an integer")
                    if value < 0 or value > 2:
                        raise ValueError(
                            f"{field_key} must be between 0 and 2 (got {value})"
                        )
                elif field_key in ["mask_short_reads", "minimum_trimmed_read_length"]:
                    # Non-negative integers
                    if not isinstance(value, int):
                        raise ValueError(f"{field_key} must be an integer")
                    if value < 0:
                        raise ValueError(
                            f"{field_key} must be non-negative (got {value})"
                        )
                return True

            # Process edited settings
            logging.debug(
                f"Starting to process edited settings for {len(edited_settings)} lanes"
            )
            for lane, samples in edited_settings.items():
                # Convert lane to string to match database structure
                lane_key = str(lane)
                logging.debug(f"Processing lane {lane_key} with {len(samples)} samples")

                if lane_key not in document["calculated"]["lanes"]:
                    # Create the lane if it doesn't exist yet
                    document["calculated"]["lanes"][lane_key] = {"sample_rows": {}}

                for sample_uuid, edited_fields in samples.items():
                    # Check if this is a new sample (UUID doesn't exist yet)
                    is_new_sample = (
                        sample_uuid
                        not in document["calculated"]["lanes"][lane_key]["sample_rows"]
                    )

                    if is_new_sample:
                        # Create a new sample row with initial structure and default values
                        sample_row = {
                            "sample_id": sample_uuid,  # Will be overwritten by edits
                            "last_modified": timestamp,
                            "control": "N",  # Default, can be overwritten
                            "description": "",  # Default, can be overwritten
                            "project_id": "",  # Default, can be overwritten
                            "project_name": "",  # Default, can be overwritten
                            "library_method": "",  # Default, can be overwritten
                            "flowcell_id": flowcell_id,
                            "settings": {},
                        }

                        # A manually added sample has no LIMS row: the values
                        # typed for it are its calculated values, and only
                        # later edits become overrides
                        calculated = {
                            "per_sample_fields": {
                                "Lane": int(lane_key),
                                "Sample_ID": sample_uuid,
                                "Sample_Name": sample_uuid,
                                "Sample_Project": "",
                                "index": "",
                                "index2": "",
                                "OverrideCycles": "",
                            },
                            "other_details": {
                                "sample_ref": "",
                                "sample_type": "manually_added",  # Mark as manually added
                                "named_index": "",
                                "recipe": "",
                                "operator": "",
                                "index_length": 0,
                                "umi_config": None,
                                "library_method": "",
                                "config_sources": [
                                    "manually_added"
                                ],  # Indicate manual addition
                            },
                            "raw_samplesheet_settings": copy.deepcopy(
                                default_raw_settings
                            ),
                        }
                        overrides = {}

                        # Add the sample row to the lane
                        document["calculated"]["lanes"][lane_key]["sample_rows"][
                            sample_uuid
                        ] = sample_row
                    else:
                        # Existing sample - get the current sample row
                        sample_row = document["calculated"]["lanes"][lane_key][
                            "sample_rows"
                        ][sample_uuid]

                        # Get the latest settings version
                        settings_versions = sorted(
                            sample_row["settings"].keys(), reverse=True
                        )
                        latest_version = settings_versions[0]
                        latest_settings = sample_row["settings"][latest_version]
                        calculated, overrides = self._settings_layers(
                            latest_settings, default_raw_settings
                        )

                    # Apply edits: to the calculated values of a new sample,
                    # as overrides of an existing one
                    edited_keys = []
                    # Overrides the expert keeps after their calculated value
                    # changed: they get the current calculated value, which
                    # clears their flag
                    kept_keys = edited_fields.get("acknowledge_overrides") or []
                    for field_key, new_value in edited_fields.items():
                        if field_key not in EDITABLE_FIELDS:
                            # Skip fields that aren't in the allowed list
                            continue

                        # For new samples, skip sample_type and config_sources
                        # These are set automatically by the backend to indicate manual addition
                        if is_new_sample and field_key in [
                            "sample_type",
                            "config_sources",
                        ]:
                            continue

                        # Validate the value (especially for raw_samplesheet_settings)
                        validate_bcl_setting(field_key, new_value)

                        section, actual_key = EDITABLE_FIELDS[field_key]

                        if section == "sample_row":
                            # Fields on the row itself are not versioned
                            sample_row[actual_key] = new_value
                        elif is_new_sample:
                            calculated[section][actual_key] = new_value
                        elif new_value is None:
                            # Resetting a field deletes its override
                            overrides.pop(actual_key, None)
                        elif overrides.get(actual_key, {}).get("value") != new_value:
                            overrides[actual_key] = {
                                "value": new_value,
                                "by": editor,
                                "at": timestamp,
                            }
                            edited_keys.append(actual_key)

                    if is_new_sample and CYCLE_INPUTS & {
                        EDITABLE_FIELDS[key][1]
                        for key in edited_fields
                        if key in EDITABLE_FIELDS
                    }:
                        self._calculate_cycles(calculated, run_setup)

                    # An override equal to its calculated value is no change.
                    # The others record the calculated value they replace,
                    # which flags them when a reupload changes it. Index and
                    # recipe overrides come first, since OverrideCycles
                    # follows from them
                    for key in sorted(edited_keys, key=lambda k: k in CYCLE_OUTPUTS):
                        current = self._calculated_value(
                            calculated, overrides, key, run_setup
                        )
                        if overrides[key]["value"] == current:
                            del overrides[key]
                        else:
                            overrides[key]["replaced"] = current
                    for key in kept_keys:
                        if key in overrides and key not in edited_keys:
                            overrides[key]["replaced"] = self._calculated_value(
                                calculated, overrides, key, run_setup
                            )

                    new_settings = self._new_settings_version(
                        calculated, overrides, run_setup
                    )

                    # Track the sample ID in appropriate set
                    sample_id = new_settings["per_sample_fields"].get(
                        "Sample_ID", sample_uuid
                    )
                    if is_new_sample:
                        added_samples.add(sample_id)
                    else:
                        modified_samples.add(sample_id)

                    # Add the new settings version with the current timestamp
                    sample_row["settings"][timestamp] = new_settings

                    # Update last_modified
                    sample_row["last_modified"] = timestamp

            # Update version_history
            if "version_history" not in document["calculated"]:
                document["calculated"]["version_history"] = {}

            # Use user-provided comment if available, otherwise generate automatic summary
            if user_comment:
                comment = user_comment
            else:
                # Generate automatic comment listing added and modified samples
                parts = []
                if added_samples:
                    added_list = ", ".join(sorted(added_samples)[:10])
                    if len(added_samples) > 10:
                        parts.append(
                            f"Added {len(added_samples)} samples: {added_list}..."
                        )
                    else:
                        parts.append(f"Added samples: {added_list}")
                if modified_samples:
                    modified_list = ", ".join(sorted(modified_samples)[:10])
                    if len(modified_samples) > 10:
                        parts.append(
                            f"Modified {len(modified_samples)} samples: {modified_list}..."
                        )
                    else:
                        parts.append(f"Modified samples: {modified_list}")

                comment = "Manual edit: " + "; ".join(parts) if parts else "Manual edit"

            document["calculated"]["version_history"][timestamp] = {
                "generated_by": self.get_current_user().email
                if self.get_current_user()
                else None,
                "autogenerated": False,
                "comment": comment,
                # TODO: Manual edits currently trigger an automatic downstream run;
                # revisit once the approval flow for manual edits is in place
                "auto_run": True,
                "config_version": self._config_version,
            }

            # Update top-level config_version to track latest version used
            document["config_version"] = self._config_version

            # Regenerate samplesheets after updates, applying Stage 2 rules then Stage 3 assembly
            calculated_lanes = document.get("calculated", {}).get("lanes", {})
            document.get("metadata", {})

            # Recalculate samplesheet_settings for all samples
            logging.debug(
                f"Recalculating samplesheet settings for {len(calculated_lanes)} lanes"
            )
            try:
                self._recalculate_all_samplesheet_settings(calculated_lanes, run_setup)
                logging.debug("Samplesheet settings recalculated successfully")
            except Exception as e:
                logging.exception(f"Error recalculating samplesheet settings: {str(e)}")
                raise

            logging.debug(f"Generating samplesheets for flowcell {flowcell_id}")
            try:
                samplesheets = self._generate_samplesheets(
                    flowcell_id, calculated_lanes, document.get("samplesheets")
                )
                logging.debug(f"Generated {len(samplesheets)} samplesheets")
            except Exception as e:
                logging.exception(f"Error generating samplesheets: {str(e)}")
                raise
            document["samplesheets"] = samplesheets

            # Save the updated document back to the database
            logging.debug("Preparing to save updated document to database")
            try:
                # Check for revision conflict before saving
                current_rev = document.get("_rev")
                if current_rev != original_rev:
                    self.set_status(409)
                    self.write(
                        json.dumps(
                            {
                                "error": "Document was modified by another user. Please refresh and try again.",
                                "error_code": "DOCUMENT_CONFLICT",
                            }
                        )
                    )
                    return

                logging.debug(
                    f"Saving document to database, current revision: {current_rev}"
                )
                response = self.application.cloudant.post_document(
                    db="demux_sample_info", document=document
                ).get_result()
                logging.debug(f"Database response: {response}")

                if not response.get("ok"):
                    self.set_status(500)
                    self.write(
                        json.dumps(
                            {
                                "error": "Failed to update document in database",
                                "response": response,
                            }
                        )
                    )
                    return

                # Fetch the updated document to return to the client
                logging.debug("Fetching updated document to return to client")
                updated_doc = self.application.cloudant.get_document(
                    db="demux_sample_info", doc_id=document["_id"]
                ).get_result()

                logging.info(
                    f"PUT request completed successfully for flowcell: {flowcell_id}"
                )
                self.set_status(200)
                self.set_header("Content-type", "application/json")
                self.write(json.dumps(updated_doc))

            except ApiException as db_error:
                # Check if it's a CouchDB conflict error (status 409)
                if db_error.status_code == 409:
                    self.set_status(409)
                    self.write(
                        json.dumps(
                            {
                                "error": "Document was modified by another user. Please refresh and try again.",
                                "error_code": "DOCUMENT_CONFLICT",
                            }
                        )
                    )
                else:
                    self.set_status(500)
                    self.write(
                        json.dumps(
                            {
                                "error": f"Database error saving document: {str(db_error)}"
                            }
                        )
                    )
                return

        except json.JSONDecodeError as e:
            logging.exception(
                f"JSON decode error in PUT request for flowcell {flowcell_id}"
            )
            self.set_status(400)
            self.write(json.dumps({"error": f"Invalid JSON in request body: {str(e)}"}))
        except ValueError as e:
            # Validation errors (e.g., invalid raw_samplesheet_settings values)
            logging.exception(
                f"Validation error in PUT request for flowcell {flowcell_id}"
            )
            self.set_status(400)
            self.write(json.dumps({"error": f"Validation error: {str(e)}"}))
        except (ApiException, KeyError, AttributeError, TypeError) as e:
            logging.exception(
                f"Unexpected error in PUT request for flowcell {flowcell_id}: {type(e).__name__}"
            )
            self.set_status(500)
            self.write(
                json.dumps(
                    {
                        "error": f"Internal server error: {str(e)}",
                        "error_type": type(e).__name__,
                    }
                )
            )


class SampleDeleteHandler(DemuxSampleInfoDataHandler):
    """Handles sample deletion with traceability."""

    def delete(self, flowcell_id, lane, sample_uuid):
        """Mark a sample as deleted while maintaining version history.

        The sample is not actually removed from the database, but marked as deleted
        and will not appear in generated samplesheets.

        Args:
            flowcell_id: The flowcell identifier
            lane: The lane number
            sample_uuid: The UUID of the sample to delete
        """
        try:
            # Load the active configuration to initialize _config_version
            # This must be called before _config_version is used later in the method
            self._get_sample_classification_config()

            # Fetch the existing document
            try:
                document = self._fetch_document_by_flowcell_id(flowcell_id)

                if not document:
                    self.set_status(404)
                    self.write(
                        json.dumps(
                            {
                                "error": f"No demux sample info found for flowcell {flowcell_id}"
                            }
                        )
                    )
                    return

            except ApiException as db_error:
                self.set_status(500)
                self.write(
                    json.dumps(
                        {"error": f"Database error fetching document: {str(db_error)}"}
                    )
                )
                return

            # Verify the lane and sample exist
            lane_key = str(lane)
            if lane_key not in document.get("calculated", {}).get("lanes", {}):
                self.set_status(404)
                self.write(
                    json.dumps(
                        {"error": f"Lane {lane} not found in flowcell {flowcell_id}"}
                    )
                )
                return

            lane_data = document["calculated"]["lanes"][lane_key]
            if sample_uuid not in lane_data.get("sample_rows", {}):
                self.set_status(404)
                self.write(
                    json.dumps(
                        {"error": f"Sample {sample_uuid} not found in lane {lane}"}
                    )
                )
                return

            sample_row = lane_data["sample_rows"][sample_uuid]

            # Check if sample is already deleted
            if sample_row.get("deleted", False):
                self.set_status(400)
                self.write(json.dumps({"error": "Sample is already deleted"}))
                return

            # Get sample ID for logging
            settings_versions = sorted(
                sample_row.get("settings", {}).keys(), reverse=True
            )
            sample_id = "Unknown"
            if settings_versions:
                latest_settings = sample_row["settings"][settings_versions[0]]
                sample_id = latest_settings.get("per_sample_fields", {}).get(
                    "Sample_ID", "Unknown"
                )

            # Create timestamp for this deletion
            timestamp = datetime.datetime.now(datetime.UTC).isoformat(
                timespec="milliseconds"
            )

            # Mark the sample as deleted
            sample_row["deleted"] = True
            sample_row["deleted_at"] = timestamp
            sample_row["deleted_by"] = (
                self.get_current_user().email if self.get_current_user() else None
            )
            sample_row["last_modified"] = timestamp

            # Update version_history
            if "version_history" not in document["calculated"]:
                document["calculated"]["version_history"] = {}

            document["calculated"]["version_history"][timestamp] = {
                "generated_by": self.get_current_user().email
                if self.get_current_user()
                else None,
                "autogenerated": False,
                "comment": f"Deleted sample: {sample_id} (Lane {lane}, UUID: {sample_uuid})",
                "auto_run": False,
                "config_version": self._config_version,
            }

            # Update top-level config_version to track latest version used
            document["config_version"] = self._config_version

            # Regenerate samplesheets without the deleted sample
            calculated_lanes = document.get("calculated", {}).get("lanes", {})

            samplesheets = self._generate_samplesheets(
                flowcell_id, calculated_lanes, document.get("samplesheets")
            )
            document["samplesheets"] = samplesheets

            # Save the updated document back to the database
            try:
                response = self.application.cloudant.post_document(
                    db="demux_sample_info", document=document
                ).get_result()

                if not response.get("ok"):
                    self.set_status(500)
                    self.write(
                        json.dumps(
                            {
                                "error": "Failed to update document in database",
                                "response": response,
                            }
                        )
                    )
                    return

                # Fetch the updated document to return to the client
                updated_doc = self.application.cloudant.get_document(
                    db="demux_sample_info", doc_id=document["_id"]
                ).get_result()

                # Remove CouchDB-specific fields
                if "_id" in updated_doc:
                    del updated_doc["_id"]
                if "_rev" in updated_doc:
                    del updated_doc["_rev"]

                self.set_status(200)
                self.set_header("Content-type", "application/json")
                self.write(json.dumps(updated_doc))

            except ApiException as db_error:
                self.set_status(500)
                self.write(
                    json.dumps(
                        {"error": f"Database error saving document: {str(db_error)}"}
                    )
                )
                return

        except (ApiException, KeyError, AttributeError, TypeError) as e:
            self.set_status(500)
            self.write(json.dumps({"error": f"Internal server error: {str(e)}"}))


class DemuxConfigurationHandler(SafeHandler):
    """Handler for viewing demux configuration metadata and versions."""

    def get(self):
        """Get current configuration info and list of all versions.

        Query Parameters:
            active (str): If 'true', returns only the active configuration document
        """
        # Check if user wants just the active configuration
        get_active_only = self.get_argument("active", "false").lower() == "true"

        if get_active_only:
            # Use the shared utility function to get active config
            config, version, config_id = load_active_demux_config(
                self.application.cloudant
            )

            if config is None:
                self.set_status(404)
                self.write(json.dumps({"error": "No active configuration found"}))
                return

            # Return the configuration section
            self.set_status(200)
            self.write(json.dumps(config, indent=2))
            return

        # Original behavior: return summary of all versions
        try:
            result = self.application.cloudant.post_view(
                db="demux_configuration",
                ddoc="summary",
                view="active_created_at",
                descending=True,
                include_docs=False,
            ).get_result()

            versions = []
            active_version = None

            for row in result.get("rows", []):
                version_info = {
                    "id": row["value"]["id"],
                    "version": row["value"]["version"],
                    "created_at": row["value"].get("created_at"),
                    "created_by": row["value"].get("created_by"),
                    "comment": row["value"].get("comment"),
                    "active": row["value"].get("active", False),
                }

                versions.append(version_info)

                if row["value"].get("active"):
                    active_version = version_info

            # Get truly active version from database (not stale cache)
            config, version, config_id = load_active_demux_config(
                self.application.cloudant
            )
            current_loaded = {
                "version": version if version else "unknown",
                "id": config_id,
            }

            response = {
                "current_loaded": current_loaded,
                "active_in_database": active_version,
                "all_versions": versions,
            }

            self.set_status(200)
            self.write(json.dumps(response, indent=2))

        except ApiException as e:
            self.set_status(500)
            self.write(json.dumps({"error": f"Database error: {str(e)}"}))


class DemuxConfigurationDetailHandler(SafeHandler):
    """Handler for viewing a specific configuration version."""

    def get(self, config_id):
        """Get a specific configuration version by ID."""
        try:
            doc = self.application.cloudant.get_document(
                db="demux_configuration", doc_id=config_id
            ).get_result()

            if not doc:
                self.set_status(404)
                self.write(json.dumps({"error": "Configuration version not found"}))
                return

            # Return full document including configuration
            self.set_status(200)
            self.write(json.dumps(doc, indent=2))

        except ApiException as e:
            if e.status_code == 404:
                self.set_status(404)
                self.write(json.dumps({"error": "Configuration version not found"}))
            else:
                self.set_status(500)
                self.write(json.dumps({"error": f"Database error: {str(e)}"}))
