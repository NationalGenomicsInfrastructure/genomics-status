/*
 * ONT flowcell trend plot (Vue 3 global build + Chart.js).
 * Mounted from design/ont_trend_plot.html; needs trend_plot_common.js.
 */

// ---------------------------------------------------------------------------
// Static configuration
// ---------------------------------------------------------------------------

// The nanopore view sets `instrument` to "PromethION 24" or a MinION device id.
const ONT_INSTRUMENT_TYPES = [
    { code: 'P', label: 'PromethION 24', color: '#00cccc', test: id => id.includes('P') },
    { code: 'M', label: 'MN19414',       color: '#7866df', test: id => id.includes('M') },
];

const FLOWCELL_TYPE_COLORS = {
    'FLO-FLG001':  '#11ad11',
    'FLO-PRO002':  '#ff00ae',
    'FLO-PRO114M': '#0052cc',
};
const OTHER_FLOWCELL_TYPE_COLOR = '#ffb700';

const ONT_PLOT_KEYS = [
    { value: 'basecalled_pass_read_count', label: 'Reads' },
    { value: 'basecalled_pass_bases',      label: 'Bases' },
];

const ONT_COLOR_OPTIONS = [
    { value: 'fcver', label: 'Flowcell Type' },
    { value: 'inst',  label: 'Instrument Type' },
    { value: 'month', label: 'Month' },
];

const ONT_PLOT_TYPES = [
    { value: 'line',    label: 'Lines' },
    { value: 'scatter', label: 'Scatter' },
];

const TEN_DAYS_MS = 10 * 24 * 3600 * 1000;

// ---------------------------------------------------------------------------
// Helpers (shared ones are in trend_plot_common.js)
// ---------------------------------------------------------------------------

const ontInstrumentType = id => ONT_INSTRUMENT_TYPES.find(t => t.test(id));

// Run names start with YYYYMMDD, e.g. 20240105_1103_3F_PAQ12345_abcd1234
const runName = run => run.TACA_run_path.split('/').filter(Boolean).pop();
const runDateMs = name => Date.UTC(+name.slice(0, 4), +name.slice(4, 6) - 1, +name.slice(6, 8));
const runMonthOnt = name => name.slice(0, 4) + '-' + name.slice(4, 6);

const toNumber = v => (v === null || v === undefined || v === '' || isNaN(v) ? null : Number(v));

// PRO114M variants are grouped under one name; other types are shown as-is.
const flowcellTypeName = type => (type.includes('PRO114M') ? 'FLO-PRO114M' : type);

// ---------------------------------------------------------------------------
// App
// ---------------------------------------------------------------------------

const vOntTrendPlot = {
    data() {
        const today = new Date();
        const yearAgo = new Date();
        yearAgo.setFullYear(today.getFullYear() - 1);
        return {
            dateFrom: isoDate(yearAgo),
            dateTo: isoDate(today),
            plotType: 'line',
            key: 'basecalled_pass_read_count',
            colorBy: 'fcver',
            includedInstTypes: ['P', 'M'],
            runs: null,
            loading: false,
            error: null,
            // Static option lists, exposed to the template
            ONT_INSTRUMENT_TYPES, ONT_PLOT_KEYS, ONT_COLOR_OPTIONS, ONT_PLOT_TYPES,
        };
    },
    computed: {
        keyLabel() {
            return ONT_PLOT_KEYS.find(k => k.value === this.key)?.label || this.key;
        },
        months() {
            return unique((this.runs || []).map(run => runMonthOnt(runName(run)))).sort();
        },
        monthScale() {
            return chroma.scale(['yellow', 'lightblue', 'pink', 'orange'])
                .domain([0, Math.max(this.months.length - 1, 1)]);
        },
        series() {
            const series = {};
            for (const run of this.runs || []) {
                const type = run.instrument ? ontInstrumentType(run.instrument) : undefined;
                if (type && !this.includedInstTypes.includes(type.code)) continue;
                const seriesInfo = this.seriesFor(run, type);
                if (!seriesInfo) continue;

                const name = runName(run);
                series[seriesInfo.name] ??= { name: seriesInfo.name, color: seriesInfo.color, data: [] };
                series[seriesInfo.name].data.push({
                    x: runDateMs(name),
                    y: toNumber(run[this.key]),
                    name,
                    ownURL: '/flowcells_ont/' + name,
                    passed_reads: toNumber(run.basecalled_pass_read_count),
                    passed_bases: toNumber(run.basecalled_pass_bases),
                    sample_name: run.sample_name || '',
                });
            }
            return Object.values(series);
        },
        chartConfig() {
            if (!this.runs) return null;
            const series = this.series;
            const datasets = trendDatasets(series, this.plotType);
            const titleFor = (sets, isVisible) =>
                `Accumulated ${this.keyLabel}: ${formatSI(sumVisible(sets, 'y', isVisible))}`;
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
                            ticks: {
                                stepSize: TEN_DAYS_MS,
                                maxRotation: 45,
                                minRotation: 45,
                                callback: value => isoDate(new Date(value)),
                            },
                        },
                        y: {
                            beginAtZero: true,
                            title: { display: true, text: this.keyLabel },
                            ticks: { callback: abbreviateTick },
                        },
                    },
                    plugins: {
                        title: {
                            display: true,
                            text: titleFor(datasets),
                            font: { size: 16 },
                        },
                        legend: {
                            position: 'bottom',
                            title: { display: true, text: 'Click to hide:' },
                            onClick: retitleOnLegendClick(titleFor),
                        },
                        tooltip: {
                            callbacks: {
                                title: items => items[0].raw.name,
                                label: ctx => `${ctx.dataset.label}: ${ctx.parsed.y?.toLocaleString()}`,
                                afterLabel: ctx => [
                                    `Basecalled Pass Read Count: ${formatSI(ctx.raw.passed_reads)}`,
                                    `Basecalled Pass Base Count: ${formatSI(ctx.raw.passed_bases)}`,
                                    `Sample Name: ${ctx.raw.sample_name}`,
                                ],
                            },
                        },
                    },
                },
            };
        },
    },
    watch: {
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
                const url = `/api/v1/ont_plot/${yymmdd(this.dateFrom)}-${yymmdd(this.dateTo)}`;
                const { data } = await axios.get(url);
                // markRaw: large, read-only data that doesn't need to be reactive
                this.runs = Vue.markRaw(Object.values(data));
            } catch (e) {
                this.error = 'Failed to load ONT run data: ' + e.message;
            } finally {
                this.loading = false;
            }
        },
        seriesFor(run, type) {
            switch (this.colorBy) {
                case 'fcver': {
                    if (!run.flow_cell_type) return null;
                    const name = flowcellTypeName(run.flow_cell_type);
                    return { name, color: FLOWCELL_TYPE_COLORS[name] || OTHER_FLOWCELL_TYPE_COLOR };
                }
                case 'month': {
                    const month = runMonthOnt(runName(run));
                    return { name: month, color: this.monthScale(this.months.indexOf(month)).hex() };
                }
                default: // inst
                    if (!run.instrument) return null;
                    return type
                        ? { name: type.label, color: type.color }
                        : { name: 'Undefined series', color: '#c3c3c3' };
            }
        },
        renderChart(config) {
            this.chart?.destroy();
            this.chart = config ? new Chart(this.$refs.chart, config) : null;
        },
        downloadCsv() {
            const rows = [['Run', 'Series', 'Date', this.keyLabel, 'Sample Name']];
            for (const s of this.series) {
                for (const p of s.data) {
                    rows.push([p.name, s.name, isoDate(new Date(p.x)), p.y ?? '', p.sample_name]);
                }
            }
            downloadCsv(rows, 'ont_trend.csv');
        },
        downloadPng() {
            downloadChartPng(this.chart, 'ont_trend.png');
        },
    },
    template: /*html*/`
    <h1>ONT Flowcells Trend Plot</h1>
    <p>The default view shows 1 year worth of flowcells.</p>
    <div v-if="error" class="alert alert-danger">{{ error }}</div>
    <div v-if="loading" class="text-center my-5">
        <span class="fa fa-sync fa-spin"></span> Loading plot..
    </div>
    <div style="position: relative; height: 700px;">
        <canvas ref="chart"></canvas>
    </div>
    <div v-if="runs" class="d-flex justify-content-end gap-2 mt-2">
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
                <div class="border border-secondary p-3 rounded-3 px-4 py-4">
                    Plot type:
                    <div class="btn-group btn-group-sm">
                        <button v-for="opt in ONT_PLOT_TYPES" :key="opt.value" type="button"
                                class="btn btn-outline-dark btn-sm" :class="{ active: plotType === opt.value }"
                                @click="plotType = opt.value">{{ opt.label }}</button>
                    </div>
                </div>
            </div>

            <div class="col-md-3 d-flex justify-content-center align-items-center border border-secondary p-3 rounded-3 mx-4">
                <div class="px-4 py-3">
                    Display:
                    <select class="form-select" v-model="key">
                        <option v-for="k in ONT_PLOT_KEYS" :key="k.value" :value="k.value">{{ k.label }}</option>
                    </select>
                </div>
                <div class="px-4 py-3">
                    Color by:
                    <select class="form-select" v-model="colorBy">
                        <option v-for="c in ONT_COLOR_OPTIONS" :key="c.value" :value="c.value">{{ c.label }}</option>
                    </select>
                </div>
            </div>
        </div>

        <div class="row p-3 justify-content-center align-items-center">
            <div class="col-md-5 mx-1">
                <div class="border border-secondary p-3 rounded-3 pb-4">
                    <label class="mb-2 d-flex justify-content-center align-items-center">Include instrument types</label>
                    <div class="d-flex justify-content-center pb-1">
                        <div v-for="t in ONT_INSTRUMENT_TYPES" :key="t.code" class="form-check form-check-inline">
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

Vue.createApp(vOntTrendPlot).mount('#ont_trend_plot_app');
