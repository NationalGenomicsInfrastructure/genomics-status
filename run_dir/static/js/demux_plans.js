// Used by demux_plans_tab.html, the Demultiplexing tab of the flowcell page.
// Shows the plan Yggdrasil's demux realm holds for the flowcell and how its latest run went.

const DEMUX_PLAN_REFRESH_MS = 60 * 1000;

// Step graph geometry, in pixels
const DEMUX_PLAN_GRAPH = {
    nodeWidth: 170,
    nodeHeight: 26,
    gapX: 24,
    gapY: 8,
    bandPadding: 12,
    labelWidth: 140,
    labelX: 12,
};

const DEMUX_STEP_STYLES = {
    succeeded:   { label: 'Succeeded',   fill: '#d1e7dd', stroke: '#198754' },
    reused:      { label: 'Reused',      fill: '#cff4fc', stroke: '#0aa2c0' },
    failed:      { label: 'Failed',      fill: '#f8d7da', stroke: '#dc3545' },
    blocked:     { label: 'Blocked',     fill: '#ffe5d0', stroke: '#fd7e14' },
    started:     { label: 'Started',     fill: '#cfe2ff', stroke: '#0d6efd' },
    pending:     { label: 'Pending',     fill: '#f8f9fa', stroke: '#adb5bd' },
    interrupted: { label: 'Interrupted', fill: '#fff3cd', stroke: '#cc9a06' },
    unreached:   { label: 'Unreached',   fill: '#e9ecef', stroke: '#6c757d' },
};
const DEMUX_STEP_STYLE_UNKNOWN = { label: 'No status', fill: '#ffffff', stroke: '#adb5bd' };

// The databases Yggdrasil keeps its plan documents and status documents in
const DEMUX_PLAN_DBS = { plans: 'yggdrasil_plans', ops: 'yggdrasil_ops' };

const vDemuxPlans = {
    name: 'v-demux-plans',
    props: ['flowcell_id', 'statusdb_url'],
    data() {
        return {
            plan_data: null,
            loading: true,
            refreshing: false,
            error: null,
            fetched_at: null,
            selected_step_id: null,
            refresh_timer: null,
        };
    },
    computed: {
        steps() {
            return (this.plan_data && this.plan_data.steps) || [];
        },
        stepsById() {
            const byId = {};
            this.steps.forEach(step => { byId[step.step_id] = step; });
            return byId;
        },
        selectedStep() {
            return this.stepsById[this.selected_step_id] || null;
        },
        failedSteps() {
            return this.steps.filter(step => step.display === 'failed');
        },
        startedSteps() {
            // Started and not yet ended when the status document was written
            return this.steps.filter(step => step.display === 'started');
        },
        noAttemptText() {
            const texts = {
                no_observation: 'No attempt to run this plan has been observed.',
                observation_unavailable: 'The status document could not be read from the database.',
                observation_inspect_only: 'The status document has a schema version this page does not support, so it is not shown.',
                observation_invalid: 'The status document is not structured as a status document, so it is not shown.',
                legacy_projection: 'The status document predates attempts and describes no single attempt.',
                lookup_impossible: 'The plan document does not record what is needed to find its status document.',
            };
            const reason = this.plan_data.observation;
            return texts[reason] || `No attempt is shown (${reason}).`;
        },
        request() {
            return (this.plan_data && this.plan_data.request) || {};
        },
        attempt() {
            return this.plan_data && this.plan_data.attempt;
        },
        isActive() {
            // Worth refreshing: the request has not finished yet
            return ['running', 'pending'].includes(this.request.state);
        },
        requestBadge() {
            const state = this.request.state;
            const outcome = this.request.outcome;
            if (state === 'running') return { css: 'bg-primary', text: 'Running' };
            if (state === 'pending') return { css: 'bg-info text-dark', text: 'Approved, waiting to run' };
            if (state === 'draft') return { css: 'bg-secondary', text: 'Draft, not approved' };
            if (state === 'no_steps') {
                const preview_status = this.plan_data.preview.status;
                return { css: 'bg-warning text-dark', text: preview_status ? this.capitalize(preview_status) : 'No steps' };
            }
            if (state === 'finished') {
                if (outcome === 'succeeded') return { css: 'bg-success', text: 'Succeeded' };
                if (outcome === 'failed') return { css: 'bg-danger', text: 'Failed' };
                return { css: 'bg-secondary', text: 'Finished, outcome ' + (outcome || 'not recorded') };
            }
            if (state === 'invalid') return { css: 'bg-dark', text: 'Invalid execution tokens' };
            return { css: 'bg-dark', text: 'Unknown status' };
        },
        displayCounts() {
            const counts = {};
            this.steps.forEach(step => {
                const key = step.display || '';
                counts[key] = (counts[key] || 0) + 1;
            });
            return Object.keys(counts).map(key => ({ key, count: counts[key], style: this.stepStyle(key) }));
        },
        stepDepths() {
            // Longest dependency chain leading to each step, which is its column in the graph
            const depths = {};
            const visiting = {};
            const depthOf = (step_id) => {
                if (depths[step_id] !== undefined) return depths[step_id];
                if (visiting[step_id]) return 0;
                visiting[step_id] = true;
                let depth = 0;
                this.stepsById[step_id].deps.forEach(dep => {
                    if (this.stepsById[dep]) depth = Math.max(depth, depthOf(dep) + 1);
                });
                visiting[step_id] = false;
                depths[step_id] = depth;
                return depth;
            };
            this.steps.forEach(step => depthOf(step.step_id));
            return depths;
        },
        graph() {
            // One band per group of steps (shared, each lane, each lane/settings branch),
            // one column per dependency depth.
            const g = DEMUX_PLAN_GRAPH;
            const lane_order = [];
            this.steps.forEach(step => {
                if (step.lane !== null && !lane_order.includes(step.lane)) lane_order.push(step.lane);
            });

            const bands_by_key = {};
            this.steps.forEach(step => {
                let key = 'shared';
                let label = 'Shared';
                let sort = [-1, -1];
                if (step.lane !== null) {
                    const lane_index = lane_order.indexOf(step.lane);
                    if (step.settings === null) {
                        key = `lane:${step.lane}`;
                        label = `Lane ${step.lane}`;
                        sort = [lane_index, -1];
                    } else {
                        key = `lane:${step.lane}:${step.settings}`;
                        label = `Lane ${step.lane}, settings ${step.settings}`;
                        sort = [lane_index, Number(step.settings)];
                    }
                }
                if (!bands_by_key[key]) {
                    bands_by_key[key] = { key, label, sort, shaded: sort[0] % 2 === 0, columns: {} };
                }
                const depth = this.stepDepths[step.step_id];
                (bands_by_key[key].columns[depth] = bands_by_key[key].columns[depth] || []).push(step);
            });
            const bands = Object.values(bands_by_key).sort((a, b) => (a.sort[0] - b.sort[0]) || (a.sort[1] - b.sort[1]));

            const positions = {};
            const nodes = [];
            let y = 0;
            let max_depth = 0;
            bands.forEach(band => {
                const rows = Math.max(...Object.values(band.columns).map(column => column.length));
                band.y = y;
                band.height = 2 * g.bandPadding + rows * g.nodeHeight + (rows - 1) * g.gapY;
                Object.entries(band.columns).forEach(([depth, column]) => {
                    max_depth = Math.max(max_depth, Number(depth));
                    column.forEach((step, row) => {
                        const node = {
                            step,
                            x: g.labelWidth + Number(depth) * (g.nodeWidth + g.gapX),
                            y: band.y + g.bandPadding + row * (g.nodeHeight + g.gapY),
                            style: this.stepStyle(step.display),
                        };
                        positions[step.step_id] = node;
                        nodes.push(node);
                    });
                });
                y += band.height;
            });

            const edges = [];
            nodes.forEach(node => {
                node.step.deps.forEach(dep => {
                    const from = positions[dep];
                    if (!from) return;
                    const x1 = from.x + g.nodeWidth;
                    const y1 = from.y + g.nodeHeight / 2;
                    const x2 = node.x;
                    const y2 = node.y + g.nodeHeight / 2;
                    const bend = Math.max(g.gapX / 2, (x2 - x1) / 2);
                    edges.push({
                        key: `${dep}>${node.step.step_id}`,
                        from: dep,
                        to: node.step.step_id,
                        d: `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`,
                    });
                });
            });

            return {
                bands,
                nodes,
                edges,
                width: g.labelWidth + (max_depth + 1) * g.nodeWidth + max_depth * g.gapX + g.labelX,
                height: y,
            };
        },
    },
    mounted() {
        this.fetchData();
        this.refresh_timer = window.setInterval(() => {
            if (this.isActive && !document.hidden) this.fetchData();
        }, DEMUX_PLAN_REFRESH_MS);
    },
    beforeUnmount() {
        if (this.refresh_timer !== null) {
            window.clearInterval(this.refresh_timer);
            this.refresh_timer = null;
        }
    },
    methods: {
        fetchData() {
            this.refreshing = true;
            axios.get(`/api/v1/demux_plans/${this.flowcell_id}`)
                .then(response => {
                    this.plan_data = response.data;
                    this.error = null;
                    this.fetched_at = new Date();
                })
                .catch(error => {
                    console.error('Error fetching demux plan:', error);
                    const detail = error.response && error.response.data && error.response.data.error;
                    this.error = detail || 'Failed to load the demultiplexing plan.';
                })
                .finally(() => {
                    this.loading = false;
                    this.refreshing = false;
                });
        },
        stepStyle(display) {
            return DEMUX_STEP_STYLES[display] || DEMUX_STEP_STYLE_UNKNOWN;
        },
        stepLabel(display) {
            if (DEMUX_STEP_STYLES[display]) return DEMUX_STEP_STYLES[display].label;
            // A value this page does not know is shown as recorded
            return display || DEMUX_STEP_STYLE_UNKNOWN.label;
        },
        nodeText(step) {
            return step.short_name.replace(/_/g, ' ');
        },
        selectStep(step_id) {
            this.selected_step_id = this.selected_step_id === step_id ? null : step_id;
        },
        edgeSelected(edge) {
            return this.selected_step_id !== null && (edge.from === this.selected_step_id || edge.to === this.selected_step_id);
        },
        statusdbLink(db, doc_id) {
            // Same form as the flowcell's own StatusDB link
            return `${this.statusdb_url}/_utils/index.html#/database/${db}/${encodeURIComponent(doc_id)}`;
        },
        capitalize(text) {
            return text.charAt(0).toUpperCase() + text.slice(1);
        },
        formatTime(timestamp) {
            if (!timestamp) return '-';
            const date = new Date(timestamp);
            if (Number.isNaN(date.getTime())) return timestamp;
            return date.toLocaleString('sv-SE');
        },
        duration(start, end) {
            const seconds = Math.round((new Date(end) - new Date(start)) / 1000);
            if (!start || !end || Number.isNaN(seconds) || seconds < 0) return null;
            const hours = Math.floor(seconds / 3600);
            const minutes = Math.floor((seconds % 3600) / 60);
            if (hours > 0) return `${hours} h ${minutes} min`;
            if (minutes > 0) return `${minutes} min ${seconds % 60} s`;
            return `${seconds} s`;
        },
        hasContent(value) {
            return value !== null && value !== undefined && Object.keys(value).length > 0;
        },
        pretty(value) {
            return JSON.stringify(value, null, 2);
        },
    },
    template: /*html*/`
        <div class="mt-3">
            <div class="d-flex align-items-center mb-4">
                <h3 class="mb-0">Demultiplexing plan</h3>
                <span v-if="plan_data && plan_data.plan" class="badge ml-3" :class="requestBadge.css" style="font-size: 1rem;">{{ requestBadge.text }}</span>
                <small v-if="fetched_at" class="text-muted ml-auto mr-3">
                    Fetched {{ formatTime(fetched_at) }}<template v-if="isActive">, refreshes every minute</template>
                </small>
                <button type="button" class="btn btn-sm btn-outline-dark" :class="{ 'ml-auto': !fetched_at }" :disabled="refreshing" @click="fetchData">
                    <i class="fa fa-sync mr-1" :class="{ 'fa-spin': refreshing }"></i>Refresh
                </button>
            </div>

            <div v-if="error" class="alert alert-danger">
                <h4>Error</h4>
                <p class="mb-0">{{ error }}</p>
            </div>

            <div v-if="loading" class="text-center my-4">
                <div class="spinner-border" role="status"></div>
            </div>

            <template v-else-if="plan_data">
                <div v-if="!plan_data.found" class="alert alert-info">
                    Yggdrasil has no demultiplexing plan for flowcell <code>{{ plan_data.flowcell_id }}</code>
                    (looked for <code>{{ plan_data.plan_id }}</code>).
                </div>

                <div v-else-if="!plan_data.usable" class="alert alert-warning">
                    <h4>Plan document not interpreted</h4>
                    <p class="mb-0">
                        The plan document <code>{{ plan_data.plan_id }}</code>
                        <template v-if="plan_data.version_state === 'unversioned'">has no schema version, so this page does not interpret it.</template>
                        <template v-else-if="plan_data.version_state !== 'supported'">has schema version <code>{{ plan_data.schema_version }}</code>, which this page does not support.</template>
                        <template v-else>cannot be interpreted ({{ plan_data.unusable_reason }}).</template>
                        <a :href="statusdbLink('${DEMUX_PLAN_DBS.plans}', plan_data.plan_id)" target="_blank" class="alert-link">Open it in StatusDB</a>.
                    </p>
                </div>

                <template v-else>
                    <div v-if="request.state === 'no_steps'" class="alert alert-warning">
                        <strong>{{ requestBadge.text }}:</strong>
                        {{ plan_data.preview.reason || plan_data.plan.notes || 'The plan has no steps.' }}
                    </div>

                    <div class="row">
                        <div class="col-lg-6">
                            <h4 class="mb-3">Plan</h4>
                            <table class="table table-bordered narrow-headers">
                                <tbody>
                                <tr class="darkth">
                                    <th>Planned:</th>
                                    <td>{{ formatTime(plan_data.plan.created_at) }}</td>
                                </tr>
                                <tr v-if="plan_data.plan.run_requested_at" class="darkth">
                                    <th>Rerun requested:</th>
                                    <td>
                                        {{ formatTime(plan_data.plan.run_requested_at) }}<template v-if="plan_data.plan.run_requested_by"> by {{ plan_data.plan.run_requested_by }}</template>
                                    </td>
                                </tr>
                                <tr v-if="plan_data.preview.hpc_runfolder_path" class="darkth">
                                    <th>Run folder:</th>
                                    <td><code>{{ plan_data.preview.hpc_runfolder_path }}</code></td>
                                </tr>
                                <tr v-if="plan_data.plan.notes" class="darkth">
                                    <th>Notes:</th>
                                    <td>{{ plan_data.plan.notes }}</td>
                                </tr>
                                <tr class="darkth">
                                    <th>External Links:</th>
                                    <td>
                                        <a :href="statusdbLink('${DEMUX_PLAN_DBS.plans}', plan_data.plan_id)" target="_blank" class="btn btn-light btn-xs"
                                            data-toggle="tooltip" title="Opens the plan document in StatusDB"><i class="fa fa-database"></i> StatusDB</a>
                                    </td>
                                </tr>
                                </tbody>
                            </table>
                        </div>

                        <div class="col-lg-6">
                            <h4 class="mb-3">Latest observed attempt</h4>
                            <div v-if="!attempt" class="alert alert-secondary">{{ noAttemptText }}</div>
                            <template v-else>
                                <div v-if="attempt.relation === 'earlier_request'" class="alert alert-info">
                                    A rerun has been requested and has not started yet, so the step states below are from the previous attempt.
                                </div>
                                <div v-if="attempt.relation === 'other_generation'" class="alert alert-info">
                                    This attempt ran an earlier version of the plan. The plan has been regenerated since, so its step states are not shown.
                                </div>
                                <div v-if="attempt.relation === 'unknown'" class="alert alert-info">
                                    The documents do not establish whether this attempt ran the current version of the plan, so its step states are not shown.
                                </div>
                                <table class="table table-bordered narrow-headers">
                                    <tbody>
                                    <tr class="darkth">
                                        <th>State:</th>
                                        <td>
                                            {{ attempt.state }}<template v-if="attempt.outcome">, outcome <strong>{{ attempt.outcome }}</strong></template>
                                            <template v-if="attempt.termination_reason"> ({{ attempt.termination_reason }})</template>
                                            <div v-if="attempt.state === 'running'" class="text-muted small">
                                                An attempt that was killed keeps showing as running until a new attempt starts.
                                            </div>
                                        </td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>Started:</th>
                                        <td>{{ formatTime(attempt.started_at) }}</td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>Ended:</th>
                                        <td>
                                            {{ formatTime(attempt.ended_at) }}
                                            <template v-if="duration(attempt.started_at, attempt.ended_at)"> (took {{ duration(attempt.started_at, attempt.ended_at) }})</template>
                                        </td>
                                    </tr>
                                    <tr v-if="startedSteps.length > 0" class="darkth">
                                        <th>Started steps:</th>
                                        <td>
                                            <div v-for="step in startedSteps" :key="step.step_id">
                                                <a href="#" @click.prevent="selected_step_id = step.step_id">{{ step.name || step.step_id }}</a>
                                                <span class="text-muted"> since {{ formatTime(step.ts) }}</span>
                                            </div>
                                        </td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>External Links:</th>
                                        <td>
                                            <a :href="statusdbLink('${DEMUX_PLAN_DBS.ops}', plan_data.snapshot_id)" target="_blank" class="btn btn-light btn-xs"
                                                data-toggle="tooltip" title="Opens the status document of this attempt in StatusDB"><i class="fa fa-database"></i> StatusDB</a>
                                        </td>
                                    </tr>
                                    </tbody>
                                </table>
                                <div v-if="attempt.diagnostic" class="alert alert-danger">
                                    <h5>The attempt itself failed<template v-if="attempt.diagnostic.error_type"> ({{ attempt.diagnostic.error_type }})</template></h5>
                                    <pre class="mb-0" style="white-space: pre-wrap;">{{ attempt.diagnostic.message }}</pre>
                                    <pre v-if="hasContent(attempt.diagnostic.details)" class="mb-0 mt-2">{{ pretty(attempt.diagnostic.details) }}</pre>
                                </div>
                            </template>
                        </div>
                    </div>

                    <template v-if="failedSteps.length > 0">
                        <h4 class="mt-3 mb-3">Failed steps</h4>
                        <div v-for="step in failedSteps" :key="step.step_id" class="alert alert-danger">
                            <h5 class="mb-2">
                                <a href="#" class="alert-link" @click.prevent="selected_step_id = step.step_id">{{ step.name || step.step_id }}</a>
                                <span v-if="step.error && step.error.error_type" class="badge bg-danger ml-2">{{ step.error.error_type }}</span>
                                <span v-if="step.error && step.error.kind" class="badge bg-secondary ml-2">{{ step.error.kind }}</span>
                                <span v-if="step.error && step.error.code" class="badge bg-dark ml-2">{{ step.error.code }}</span>
                            </h5>
                            <div class="small mb-3">Step <code>{{ step.step_id }}</code><template v-if="step.ts">, failed {{ formatTime(step.ts) }}</template></div>
                            <pre v-if="step.error" class="mb-0" style="white-space: pre-wrap;">{{ step.error.error }}</pre>
                            <p v-if="step.error && step.error.advice" class="mb-0 mt-3"><strong>Advice:</strong> <span style="white-space: pre-wrap;">{{ step.error.advice }}</span></p>
                        </div>
                    </template>

                    <template v-if="steps.length > 0">
                        <h4 class="mt-4 mb-3">Steps</h4>
                        <div class="d-flex flex-wrap align-items-center mb-3">
                            <span v-for="entry in displayCounts" :key="entry.key" class="badge text-dark mr-2"
                                :style="{ backgroundColor: entry.style.fill, border: '1px solid ' + entry.style.stroke }">
                                {{ stepLabel(entry.key) }}: {{ entry.count }}
                            </span>
                            <small class="text-muted ml-2">Select a step for details. Arrows point from a step to the steps that depend on it.</small>
                        </div>
                        <div style="overflow-x: auto;" class="border rounded mb-4">
                            <svg :width="graph.width" :height="graph.height" style="display: block; font-size: 11px;">
                                <g v-for="band in graph.bands" :key="band.key">
                                    <rect x="0" :y="band.y" :width="graph.width" :height="band.height" :fill="band.shaded ? '#f4f6f8' : '#ffffff'"></rect>
                                    <text x="${DEMUX_PLAN_GRAPH.labelX}" :y="band.y + band.height / 2" dominant-baseline="middle" font-weight="bold">{{ band.label }}</text>
                                </g>
                                <path v-for="edge in graph.edges" :key="edge.key" :d="edge.d" fill="none"
                                    :stroke="edgeSelected(edge) ? '#212529' : '#adb5bd'"
                                    :stroke-width="edgeSelected(edge) ? 2 : 1"></path>
                                <g v-for="node in graph.nodes" :key="node.step.step_id" style="cursor: pointer;" @click="selectStep(node.step.step_id)">
                                    <title>{{ node.step.name || node.step.step_id }}: {{ stepLabel(node.step.display) }}</title>
                                    <rect :x="node.x" :y="node.y" rx="4" :width="${DEMUX_PLAN_GRAPH.nodeWidth}" :height="${DEMUX_PLAN_GRAPH.nodeHeight}"
                                        :fill="node.style.fill"
                                        :stroke="node.step.step_id === selected_step_id ? '#212529' : node.style.stroke"
                                        :stroke-width="node.step.step_id === selected_step_id || node.step.display === 'started' ? 3 : 1"></rect>
                                    <text :x="node.x + ${DEMUX_PLAN_GRAPH.nodeWidth / 2}" :y="node.y + ${DEMUX_PLAN_GRAPH.nodeHeight / 2}"
                                        text-anchor="middle" dominant-baseline="middle">{{ nodeText(node.step) }}</text>
                                </g>
                            </svg>
                        </div>

                        <div v-if="selectedStep" class="card mb-4">
                            <div class="card-header d-flex align-items-center">
                                <strong>{{ selectedStep.name || selectedStep.step_id }}</strong>
                                <span class="badge text-dark ml-2"
                                    :style="{ backgroundColor: stepStyle(selectedStep.display).fill, border: '1px solid ' + stepStyle(selectedStep.display).stroke }">
                                    {{ stepLabel(selectedStep.display) }}
                                </span>
                                <button type="button" class="btn-close ml-auto" aria-label="Close" @click="selected_step_id = null"></button>
                            </div>
                            <div class="card-body">
                                <table class="table table-bordered narrow-headers mb-0">
                                    <tbody>
                                    <tr class="darkth">
                                        <th>Step ID:</th>
                                        <td><code>{{ selectedStep.step_id }}</code></td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>Function:</th>
                                        <td><code>{{ selectedStep.fn_ref }}</code></td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>State:</th>
                                        <td>
                                            {{ selectedStep.state || '-' }}<template v-if="selectedStep.outcome">, outcome {{ selectedStep.outcome }}</template>
                                            <div v-if="selectedStep.contradiction" class="text-danger small">{{ selectedStep.contradiction }}</div>
                                        </td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>Latest event:</th>
                                        <td>{{ formatTime(selectedStep.ts) }}</td>
                                    </tr>
                                    <tr class="darkth">
                                        <th>Depends on:</th>
                                        <td>
                                            <template v-if="selectedStep.deps.length === 0">-</template>
                                            <a v-for="dep in selectedStep.deps" :key="dep" href="#" class="mr-2" @click.prevent="selected_step_id = dep"><code>{{ dep }}</code></a>
                                        </td>
                                    </tr>
                                    <tr v-if="selectedStep.failed_ancestors && selectedStep.failed_ancestors.length > 0" class="darkth">
                                        <th>Blocked by failure of:</th>
                                        <td>
                                            <a v-for="ancestor in selectedStep.failed_ancestors" :key="ancestor" href="#" class="mr-2" @click.prevent="selected_step_id = ancestor"><code>{{ ancestor }}</code></a>
                                        </td>
                                    </tr>
                                    <tr v-if="selectedStep.run_id" class="darkth">
                                        <th>Run ID:</th>
                                        <td><code>{{ selectedStep.run_id }}</code></td>
                                    </tr>
                                    </tbody>
                                </table>
                                <div v-if="selectedStep.error" class="alert alert-danger mt-3 mb-0">
                                    <h5 class="mb-3">
                                        Error
                                        <span v-if="selectedStep.error.error_type" class="badge bg-danger ml-2">{{ selectedStep.error.error_type }}</span>
                                        <span v-if="selectedStep.error.kind" class="badge bg-secondary ml-2">{{ selectedStep.error.kind }}</span>
                                        <span v-if="selectedStep.error.code" class="badge bg-dark ml-2">{{ selectedStep.error.code }}</span>
                                    </h5>
                                    <pre class="mb-0" style="white-space: pre-wrap;">{{ selectedStep.error.error }}</pre>
                                    <p v-if="selectedStep.error.advice" class="mb-0 mt-3"><strong>Advice:</strong> <span style="white-space: pre-wrap;">{{ selectedStep.error.advice }}</span></p>
                                </div>
                                <template v-if="hasContent(selectedStep.metrics)">
                                    <h5 class="mt-4">Metrics</h5>
                                    <pre class="mb-0" style="max-height: 300px; overflow: auto;">{{ pretty(selectedStep.metrics) }}</pre>
                                </template>
                                <template v-if="hasContent(selectedStep.artifacts)">
                                    <h5 class="mt-4">Artifacts</h5>
                                    <pre class="mb-0" style="max-height: 300px; overflow: auto;">{{ pretty(selectedStep.artifacts) }}</pre>
                                </template>
                            </div>
                        </div>
                    </template>
                </template>
            </template>
        </div>
    `,
};

// Links from the flowcell list open this tab directly. Bootstrap is loaded
// at the end of the page, so the tab can only be switched once it has loaded.
window.addEventListener('load', () => {
    if (window.location.hash === '#tab_demux_plans_content') {
        document.querySelector('a[href="#tab_demux_plans_content"]').click();
    }
});

const demux_plans_main = document.querySelector('#demux_plans_main');
Vue.createApp(vDemuxPlans, {
    flowcell_id: demux_plans_main.dataset.flowcell,
    statusdb_url: demux_plans_main.dataset.statusdbUrl,
}).mount(demux_plans_main);
