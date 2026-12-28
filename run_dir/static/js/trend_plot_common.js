/*
 * Helpers shared by the Chart.js trend plots
 * (fc_trend_plot.js and ont_trend_plot.js). Load before either script.
 */

const unique = arr => [...new Set(arr)];
const isoDate = date => date.toISOString().slice(0, 10);
// '2025-11-12' -> '251112', the date format the trend plot APIs expect
const yymmdd = iso => iso.slice(2).replaceAll('-', '');

// Drops float noise like 0.30000000000000004
const cleanNumber = n => String(parseFloat(n.toPrecision(12)));

const SI_SYMBOLS = ['k', 'M', 'G', 'T', 'P', 'E'];

// Axis tick labels like Highcharts: 5000M, 200G. The unit is picked from the
// spacing between ticks, so every label on the axis uses the same unit.
// Use as `ticks: { callback: abbreviateTick }`.
function abbreviateTick(value, index, ticks) {
    const step = ticks.length > 1 ? Math.abs(ticks[1].value - ticks[0].value) : Math.abs(value);
    for (let i = SI_SYMBOLS.length; i > 0; i--) {
        const multiplier = 1000 ** i;
        if (step >= multiplier && value !== 0) {
            return cleanNumber(value / multiplier) + SI_SYMBOLS[i - 1];
        }
    }
    return cleanNumber(value);
}

// Single value with an SI suffix, two decimals: 1234567 -> '1.23M'.
function formatSI(value) {
    if (!Number.isFinite(value)) return '';
    const i = Math.min(Math.floor(Math.log10(Math.abs(value)) / 3), SI_SYMBOLS.length);
    if (i < 1) return cleanNumber(Math.round(value * 100) / 100);
    return cleanNumber(Math.round(value / 1000 ** i * 100) / 100) + SI_SYMBOLS[i - 1];
}

// Sum of point[field] over the datasets that are visible.
function sumVisible(datasets, field, isVisible = () => true) {
    return datasets
        .filter((_, i) => isVisible(i))
        .flatMap(ds => ds.data)
        .reduce((sum, p) => sum + (Number.isFinite(p[field]) ? p[field] : 0), 0);
}

// Legend click handler that toggles the dataset, then recomputes the chart
// title with `titleFor(datasets, isVisible)` (e.g. a running total).
function retitleOnLegendClick(titleFor) {
    return (event, item, legend) => {
        const chart = legend.chart;
        const i = item.datasetIndex;
        chart.setDatasetVisibility(i, !chart.isDatasetVisible(i));
        chart.options.plugins.title.text = titleFor(chart.data.datasets, j => chart.isDatasetVisible(j));
        chart.update();
    };
}

// Chart.js datasets for the trend plots. `series` is a list of { name, color, data }.
function trendDatasets(series, plotType) {
    const isLine = plotType === 'line';
    return series.map(s => ({
        label: s.name,
        data: s.data,
        borderColor: s.color,
        backgroundColor: s.color,
        showLine: isLine,
        stepped: isLine,
        borderWidth: isLine ? 2 : 1,
        pointRadius: isLine ? 2 : 3,
        pointHoverRadius: 6,
    }));
}

function downloadBlob(blob, filename) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 0);
}

// `rows` is a list of arrays; the first is the header.
function downloadCsv(rows, filename) {
    const csv = rows.map(row => row.join(';')).join('\n');
    downloadBlob(new Blob([csv], { type: 'text/csv' }), filename);
}

function downloadChartPng(chart, filename) {
    chart?.canvas.toBlob(blob => downloadBlob(blob, filename));
}
