/*
 * Flowcell trend plot (Vue 3, global build).
 * Mounted from design/flowcell_trend_plot.html.
 */

// ---------------------------------------------------------------------------
// Static configuration
// ---------------------------------------------------------------------------

// Order here is the display order of the "Include instrument types" checkboxes.
const INSTRUMENT_TYPES = [
    { code: 'M',  label: 'MiSeq',        color: '#90ee90', test: id => id.includes('M') },
    { code: 'VH', label: 'NextSeq 2000', color: '#ad00af', test: id => id.includes('VH') },
    { code: 'A',  label: 'NovaSeq 6000', color: '#7866df', test: id => id.startsWith('A') && !id.startsWith('AV') },
    { code: 'LH', label: 'NovaSeqXPlus', color: '#ff0000', test: id => id.includes('LH') },
    { code: 'AV', label: 'Aviti',        color: '#ffa500', test: id => id.startsWith('AV') },
];

// First match wins, so more specific entries come first
// ('25B' and '1.5B' must come before '5B').
const CHEMISTRY_NAMES = [
    ['C8',       'C8'],
    ['25B',      '25B'],
    ['1.5B',     '1.5B'],
    ['5B',       '5B'],
    ['10B',      '10B'],
    ['P3',       'NextSeq P3'],
    ['P2',       'NextSeq P2'],
    ['P1',       'NextSeq P1'],
    [fc => fc.mode == '4', 'MiSeq Micro'],
    [fc => fc.mode == '2', 'MiSeq Nano'],
    ['Version3', 'MiSeq v3'],
    ['Version2', 'MiSeq v2'],
    ['SP',       'SP'],
    ['S1',       'S1'],
    ['S2',       'S2'],
    ['S4',       'S4'],
];

const CHEMISTRY_COLORS = [
    '#ff00ae', '#0080ff', '#cf3d08', '#11ad11', '#ffb700', '#4a4847', '#e65c00',
    '#8400ff', '#1B9E97', '#00b7d4', '#a34929', '#a84da8', '#575757', '#0300bf',
];

// Cluster thresholds drawn when colouring by chemistry and plotting clusters.
// `flowcell` and `lane` are the threshold values for each display type.
const THRESHOLDS = [
    { type: 'M',  label: 'MiSeq Nano',        color: '#696868', flowcell: 0.75e6,  lane: 0.75e6, align: 'left' },
    { type: 'M',  label: 'MiSeq Micro',       color: '#696868', flowcell: 3e6,     lane: 3e6,    align: 'left' },
    { type: 'M',  label: 'MiSeq v2',          color: '#696868', flowcell: 10e6,    lane: 10e6,   align: 'left' },
    { type: 'M',  label: 'MiSeq v3',          color: '#696868', flowcell: 18e6,    lane: 18e6 },
    { type: 'VH', label: 'NextSeq P1',        color: '#696868', flowcell: 100e6,   lane: 100e6 },
    { type: 'VH', label: 'NextSeq P2',        color: '#696868', flowcell: 400e6,   lane: 400e6 },
    { type: 'VH', label: 'NextSeq P3',        color: '#696868', flowcell: 1100e6,  lane: 550e6 },
    { type: 'A',  label: 'NovaSeq SP',        color: '#ffb700', flowcell: 650e6,   lane: 325e6 },
    { type: 'A',  label: 'NovaSeq S1',        color: '#ff00ae', flowcell: 1300e6,  lane: 650e6 },
    { type: 'A',  label: 'NovaSeq S2',        color: '#0080ff', flowcell: 3300e6,  lane: 1650e6 },
    { type: 'A',  label: 'NovaSeq S4',        color: '#11ad11', flowcell: 8000e6,  lane: 2000e6 },
    { type: 'LH', label: 'NovaSeqXPlus 10B',  color: '#8400ff', flowcell: 10000e6, lane: 1200e6 },
    { type: 'LH', label: 'NovaSeqXPlus 1.5B', color: '#e65c00', flowcell: 1500e6,  lane: 750e6 },
    { type: 'LH', label: 'NovaSeqXPlus 5B',   color: '#1B9E97', flowcell: 600e6,   lane: 600e6 },
    { type: 'LH', label: 'NovaSeqXPlus 25B',  color: '#00d4ff', flowcell: 24000e6, lane: 3000e6 },
];

const PLOT_KEYS = [
    { value: 'total_clusters',   label: 'Clusters' },
    { value: 'total_yield',      label: 'Yield' },
    { value: 'overeq_q30_pc',    label: '% >= Q30',           laneOnly: true },
    { value: 'mqs',              label: 'Mean Quality Score', laneOnly: true },
    { value: 'perfect_match_pc', label: '% perfect match',    laneOnly: true },
    { value: 'one_mismatch_pc',  label: '% 1 mismatch',       laneOnly: true },
];

const COLOR_OPTIONS = [
    { value: 'chemver',   label: 'Chemistry Version' },
    { value: 'inst_type', label: 'Instrument Type' },
    { value: 'inst',      label: 'Instrument' },
    { value: 'month',     label: 'Month' },
];

const DISPLAY_OPTIONS = [
    { value: 'flowcell', label: 'Flowcell' },
    { value: 'lane',     label: 'Lane' },
];

const PLOT_TYPES = [
    { value: 'line',    label: 'Lines' },
    { value: 'scatter', label: 'Scatter' },
];

const OLD_INSTRUMENTS = ['D00415', 'ST-E00269', 'ST-E00198', 'ST-E00201', 'D00410', 'ST-E00214', 'ST-E00266'];

// Used when /api/v1/instrument_names has no entry for an instrument.
const FALLBACK_NAMES = {
    A01901: 'Esther', A00621: 'Greta', A00689: 'Barbara', A00187: 'Ingrid',
    M01320: 'Bombur', VH00203: 'Jarda', LH00202: 'Ada', LH00188: 'Karolina', LH00217: 'Alice',
};

const HIDDEN_COLOR = '#c3c3c3';

// ---------------------------------------------------------------------------
// Helpers (shared ones are in trend_plot_common.js)
// ---------------------------------------------------------------------------

const instrumentType = id => INSTRUMENT_TYPES.find(t => t.test(id));

// Run IDs start with either YYMMDD or YYYYMMDD; returns 'YYYY-MM'.
function runMonth(id) {
    const date = id.split('_')[0];
    const yyyymm = date.length === 8 ? date.slice(0, 6) : '20' + date.slice(0, 4);
    return yyyymm.slice(0, 4) + '-' + yyyymm.slice(4);
}

function chemistryName(fc) {
    const aviti = fc.cver.match(/(600|300|150)Cycles_(High|Med|Low)/);
    if (aviti) return 'Aviti ' + aviti[0];
    const hit = CHEMISTRY_NAMES.find(([match]) =>
        typeof match === 'function' ? match(fc) : fc.cver.includes(match)
    );
    return hit ? hit[1] : '';
}

// Key used to give each chemistry a stable colour.
// MiSeq Nano/Micro share a cver with MiSeq v2, so they get their own keys.
function chemistryKey(fc) {
    if (fc.mode == '2') return 'Mnano';
    if (fc.mode == '4') return 'Mmicro';
    return (instrumentType(fc.instrument)?.code || '') + fc.cver;
}

function flowcellLink(fc) {
    if (fc.instrument.startsWith('AV')) {
        return { fcid: fc.id, url: '/flowcells_element/' + fc.id };
    }
    const parts = fc.id.split('_');
    const fcid = parts[0] + '_' + parts[parts.length - 1];
    return { fcid, url: '/flowcells/' + fcid };
}

// Title showing the summed yield of the visible datasets.
function yieldTitle(datasets, isVisible = () => true) {
    const total = sumVisible(datasets, 'bp_yield', isVisible);
    return 'Accumulated yield in Gbp: ' + Math.round(total).toLocaleString();
}

// Chart.js plugin drawing dashed horizontal threshold lines with labels.
// `lines` is a list of { value, color, text, align }.
function thresholdLinesPlugin(lines) {
    return {
        id: 'thresholdLines',
        afterDatasetsDraw(chart) {
            const { ctx, chartArea, scales: { y } } = chart;
            ctx.save();
            ctx.lineWidth = 1;
            ctx.font = '11px sans-serif';
            ctx.textBaseline = 'bottom';
            for (const line of lines) {
                if (line.value < y.min || line.value > y.max) continue;
                const py = y.getPixelForValue(line.value);
                ctx.strokeStyle = ctx.fillStyle = line.color;
                ctx.setLineDash([8, 6]);
                ctx.beginPath();
                ctx.moveTo(chartArea.left, py);
                ctx.lineTo(chartArea.right, py);
                ctx.stroke();
                const left = line.align === 'left';
                ctx.textAlign = left ? 'left' : 'right';
                ctx.fillText(line.text, left ? chartArea.left + 4 : chartArea.right - 4, py - 2);
            }
            ctx.restore();
        },
    };
}

// ---------------------------------------------------------------------------
// App
// ---------------------------------------------------------------------------

const vFcTrendPlot = {
    data() {
        const today = new Date();
        const yearAgo = new Date();
        yearAgo.setFullYear(today.getFullYear() - 1);
        return {
            dateFrom: isoDate(yearAgo),
            dateTo: isoDate(today),
            displayBy: 'lane',
            plotType: 'scatter',
            key: 'total_clusters',
            colorBy: 'chemver',
            includedInstTypes: ['LH'],
            hiddenInstruments: [],
            flowcells: null,
            instrumentNames: [],
            loading: false,
            error: null,
            // Static option lists, exposed to the template
            INSTRUMENT_TYPES, PLOT_KEYS, COLOR_OPTIONS, DISPLAY_OPTIONS, PLOT_TYPES, HIDDEN_COLOR,
        };
    },
    computed: {
        keyLabel() {
            return PLOT_KEYS.find(k => k.value === this.key)?.label || this.key;
        },
        instruments() {
            return unique((this.flowcells || []).map(fc => fc.instrument));
        },
        months() {
            return unique((this.flowcells || []).map(fc => runMonth(fc.id))).sort();
        },
        chemistries() {
            return unique((this.flowcells || []).map(chemistryKey)).sort();
        },
        colorScales() {
            const domain = n => [0, Math.max(n - 1, 1)];
            return {
                inst: chroma.scale(['lightgreen', 'blue', 'red']).domain(domain(this.instruments.length)),
                chem: chroma.scale(CHEMISTRY_COLORS).domain([0, CHEMISTRY_COLORS.length - 1]),
                month: chroma.scale(['yellow', 'lightblue', 'pink', 'orange']).domain(domain(this.months.length)),
            };
        },
        instrumentGroups() {
            const items = this.instruments.map(id => ({
                id,
                name: this.instrumentName(id),
                color: this.instrumentColor(id),
                hidden: this.hiddenInstruments.includes(id),
            }));
            return [
                { title: 'Filter out instruments', items: items.filter(i => !OLD_INSTRUMENTS.includes(i.id)) },
                { title: 'Filter out old instruments', items: items.filter(i => OLD_INSTRUMENTS.includes(i.id)) },
            ].filter(group => group.items.length);
        },
        seriesData() {
            const series = {};
            const categories = [];
            // Every point gets a global x position, so all series share one x axis
            const addPoint = (seriesInfo, point) => {
                series[seriesInfo.name] ??= { name: seriesInfo.name, color: seriesInfo.color, data: [] };
                series[seriesInfo.name].data.push({ x: categories.length, ...point });
                categories.push(point.name);
            };

            for (const fc of this.flowcells || []) {
                const type = instrumentType(fc.instrument);
                if (type && !this.includedInstTypes.includes(type.code)) continue;
                const seriesInfo = this.seriesFor(fc, type);
                if (!seriesInfo) continue;
                const { fcid, url } = flowcellLink(fc);

                if (this.displayBy === 'lane') {
                    for (const lane of Object.values(fc.lanes || {})) {
                        const laneYield = lane.total_yield || 0;
                        addPoint(seriesInfo, {
                            y: lane[this.key] ?? null,
                            name: `${fcid}:${lane.lane}`,
                            ownURL: url,
                            bp_yield: laneYield / 1e9,  // Gbp, for the accumulated yield title
                            mbp_yield: laneYield / 1e6, // Mbp, for the tooltip
                        });
                    }
                } else {
                    addPoint(seriesInfo, {
                        y: fc[this.key] ?? null,
                        name: fcid,
                        ownURL: url,
                        bp_yield: fc.total_yield / 1000, // flowcell total_yield is in Mbp
                        mbp_yield: fc.total_yield,
                    });
                }
            }
            return { categories, series: Object.values(series) };
        },
        showThresholds() {
            return this.colorBy === 'chemver' && this.key === 'total_clusters';
        },
        thresholdLines() {
            if (!this.showThresholds) return [];
            return THRESHOLDS
                .filter(t => this.includedInstTypes.includes(t.type))
                .map(t => ({
                    value: t[this.displayBy],
                    color: t.color,
                    text: `${t.label} threshold to pass`,
                    align: t.align || 'right',
                }));
        },
        chartConfig() {
            if (!this.flowcells) return null;
            const { categories, series } = this.seriesData;
            const datasets = trendDatasets(series, this.plotType);
            return {
                type: 'scatter',
                data: { datasets },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: 'nearest', intersect: true },
                    onClick: (event, elements) => {
                        if (!elements.length) return;
                        const { datasetIndex, index } = elements[0];
                        window.open(series[datasetIndex].data[index].ownURL);
                    },
                    onHover: (event, elements) => {
                        event.native.target.style.cursor = elements.length ? 'pointer' : 'default';
                    },
                    scales: {
                        x: {
                            type: 'linear',
                            min: 0,
                            max: Math.max(categories.length - 1, 1),
                            ticks: { display: false },
                            grid: { display: false },
                        },
                        y: {
                            beginAtZero: !this.showThresholds,
                            title: { display: true, text: this.keyLabel },
                            ticks: { callback: abbreviateTick },
                        },
                    },
                    plugins: {
                        title: {
                            display: true,
                            text: yieldTitle(datasets),
                            font: { size: 16 },
                        },
                        legend: {
                            position: 'bottom',
                            title: { display: true, text: 'Click to hide:' },
                            // Toggle the dataset, then refresh the yield sum in the title
                            onClick: retitleOnLegendClick(yieldTitle),
                        },
                        tooltip: {
                            callbacks: {
                                title: items => items[0].raw.name,
                                label: ctx => `${ctx.dataset.label} : ${ctx.parsed.y?.toLocaleString()}`,
                                afterLabel: ctx => `Mbp: ${Math.round(ctx.raw.mbp_yield || 0).toLocaleString()}`,
                            },
                        },
                    },
                },
                plugins: [thresholdLinesPlugin(this.thresholdLines)],
            };
        },
    },
    watch: {
        displayBy(value) {
            // Lane-only metrics don't exist per flowcell
            if (value !== 'lane' && PLOT_KEYS.find(k => k.value === this.key)?.laneOnly) {
                this.key = 'total_clusters';
            }
        },
        chartConfig: {
            handler: 'renderChart',
            flush: 'post',
        },
    },
    created() {
        // Kept off `data` so Vue doesn't make the Chart.js instance reactive
        this.chart = null;
    },
    mounted() {
        this.fetchInstrumentNames();
        this.fetchData();
    },
    beforeUnmount() {
        this.chart?.destroy();
    },
    methods: {
        async fetchData() {
            this.loading = true;
            this.error = null;
            try {
                const url = `/api/v1/flowcell_yield/${yymmdd(this.dateFrom)}-${yymmdd(this.dateTo)}`;
                const { data } = await axios.get(url);
                // markRaw: this can be thousands of records and is never mutated
                this.flowcells = Vue.markRaw(Object.values(data));
            } catch (e) {
                this.error = 'Failed to load flowcell data: ' + e.message;
            } finally {
                this.loading = false;
            }
        },
        async fetchInstrumentNames() {
            try {
                const { data } = await axios.get('/api/v1/instrument_names');
                this.instrumentNames = Object.values(data);
            } catch (e) {
                console.error('Failed to load instrument names', e);
            }
        },
        seriesFor(fc, type) {
            switch (this.colorBy) {
                case 'chemver':
                    return {
                        name: chemistryName(fc),
                        color: this.colorScales.chem(this.chemistries.indexOf(chemistryKey(fc))).hex(),
                    };
                case 'month': {
                    const month = runMonth(fc.id);
                    return { name: month, color: this.colorScales.month(this.months.indexOf(month)).hex() };
                }
                case 'inst':
                    if (this.hiddenInstruments.includes(fc.instrument)) return null;
                    return { name: fc.instrument, color: this.instrumentColor(fc.instrument) };
                default: // inst_type
                    return type ? { name: type.label, color: type.color } : null;
            }
        },
        instrumentName(id) {
            return this.instrumentNames.find(n => id.includes(n.key))?.value || FALLBACK_NAMES[id] || id;
        },
        instrumentColor(id) {
            return this.colorScales.inst(this.instruments.indexOf(id)).hex();
        },
        toggleInstrument(id) {
            const i = this.hiddenInstruments.indexOf(id);
            if (i === -1) this.hiddenInstruments.push(id);
            else this.hiddenInstruments.splice(i, 1);
        },
        renderChart(config) {
            this.chart?.destroy();
            this.chart = config ? new Chart(this.$refs.chart, config) : null;
        },
        downloadCsv() {
            const rows = [['Name', 'Series', this.keyLabel, 'Mbp']];
            for (const s of this.seriesData.series) {
                for (const p of s.data) rows.push([p.name, s.name, p.y ?? '', p.mbp_yield]);
            }
            downloadCsv(rows, 'flowcell_trend.csv');
        },
        downloadPng() {
            downloadChartPng(this.chart, 'flowcell_trend.png');
        },
    },
    template: /*html*/`
    <h1>Flowcells Trend Plot</h1>
    <p>The default view shows 1 year worth of flowcells.</p>
    <div v-if="error" class="alert alert-danger">{{ error }}</div>
    <div v-if="loading" class="text-center my-5">
        <span class="fa fa-sync fa-spin"></span> Loading plot..
    </div>
    <div style="position: relative; height: 700px;">
        <canvas ref="chart"></canvas>
    </div>
    <div v-if="flowcells" class="d-flex justify-content-end gap-2 mt-2">
        <button type="button" class="btn btn-outline-secondary btn-sm" @click="downloadCsv">
            <span class="fa fa-download"></span> CSV
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" @click="downloadPng">
            <span class="fa fa-download"></span> PNG
        </button>
    </div>

    <div class="p-5">
        <div class="row p-3 justify-content-center align-items-center">
            <div class="col-md-3 mx-4 d-flex justify-content-center align-items-center border border-secondary p-3 rounded-3">
                <form @submit.prevent="fetchData">
                    <div class="row">
                        <div class="col-10">
                            Select flowcells from
                            <input type="date" class="form-control form-control-sm" v-model="dateFrom" :max="dateTo" required>
                            to
                            <input type="date" class="form-control form-control-sm" v-model="dateTo" :min="dateFrom" required>
                        </div>
                        <div class="col-2 d-flex justify-content-center align-self-center">
                            <button type="submit" class="btn btn-primary btn-sm mt-3" :disabled="loading">Search</button>
                        </div>
                    </div>
                </form>
            </div>

            <div class="col-md-3 d-flex justify-content-center align-items-center mx-4">
                <div class="d-flex justify-content-center align-items-center border border-secondary p-3 rounded-3">
                    <div class="px-4 py-4">
                        Display type:
                        <div class="btn-group btn-group-sm">
                            <button v-for="opt in DISPLAY_OPTIONS" :key="opt.value" type="button"
                                    class="btn btn-outline-dark btn-sm" :class="{ active: displayBy === opt.value }"
                                    @click="displayBy = opt.value">{{ opt.label }}</button>
                        </div>
                    </div>
                    <div class="px-4 py-4">
                        Plot type:
                        <div class="btn-group btn-group-sm">
                            <button v-for="opt in PLOT_TYPES" :key="opt.value" type="button"
                                    class="btn btn-outline-dark btn-sm" :class="{ active: plotType === opt.value }"
                                    @click="plotType = opt.value">{{ opt.label }}</button>
                        </div>
                    </div>
                </div>
            </div>

            <div class="col-md-3 d-flex justify-content-center align-items-center border border-secondary p-3 rounded-3 mx-4">
                <div class="px-4 py-3">
                    Display:
                    <select class="form-select" v-model="key">
                        <option v-for="k in PLOT_KEYS" :key="k.value" :value="k.value"
                                :disabled="k.laneOnly && displayBy !== 'lane'">{{ k.label }}</option>
                    </select>
                </div>
                <div class="px-4 py-3">
                    Color by:
                    <select class="form-select" v-model="colorBy">
                        <option v-for="c in COLOR_OPTIONS" :key="c.value" :value="c.value">{{ c.label }}</option>
                    </select>
                </div>
            </div>
        </div>

        <div class="row p-3 justify-content-center align-items-center">
            <div v-if="colorBy === 'inst'" class="row col-md-6 mx-1 p-3 justify-content-center align-items-center">
                <div class="border border-secondary p-3 rounded-3">
                    <template v-for="group in instrumentGroups" :key="group.title">
                        <label class="mb-2">{{ group.title }}</label>
                        <ul class="list-inline">
                            <li v-for="inst in group.items" :key="inst.id"
                                class="list-inline-item pl-1" style="cursor: pointer;"
                                :style="{ borderLeft: '5px solid ' + (inst.hidden ? HIDDEN_COLOR : inst.color) }"
                                @click="toggleInstrument(inst.id)">{{ inst.name }}</li>
                        </ul>
                    </template>
                </div>
            </div>
            <div class="mx-1" :class="colorBy === 'inst' ? 'col-md-5' : 'col-md-8'">
                <div class="border border-secondary p-3 rounded-3 pb-4">
                    <label class="mb-2 d-flex justify-content-center align-items-center">Include instrument types</label>
                    <div class="d-flex justify-content-center pb-1">
                        <div v-for="t in INSTRUMENT_TYPES" :key="t.code" class="form-check form-check-inline">
                            <input class="form-check-input" type="checkbox" :id="'filter_' + t.code"
                                   :value="t.code" v-model="includedInstTypes">
                            <label class="form-check-label" :for="'filter_' + t.code">{{ t.label }}</label>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>
    `,
};

Vue.createApp(vFcTrendPlot).mount('#fc_trend_plot_app');
