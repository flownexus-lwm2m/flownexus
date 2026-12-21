// Charts from ui.charts specs, drawn with uPlot. Colours come from the CSS tokens and follow
// the theme; times use the display zone of ui.js. Drag zooms: either the loaded data
// (double-click or "Reset zoom" returns), or, with zoom "#form", the custom period of that form.
(() => {
  "use strict";

  const { fmt, strings } = window.ui;
  const charts = new Map();
  const zooms = new Map();
  const within = (root, selector) => [
    ...(root.matches?.(selector) ? [root] : []),
    ...(root.querySelectorAll?.(selector) || []),
  ];

  // ---------- colours ----------

  let palette = null;
  const probe = document.createElement("canvas").getContext("2d", { willReadFrequently: true });

  function resolve(token) {
    const span = document.createElement("span");
    span.hidden = true;
    span.style.color = token.startsWith("--") ? "var(" + token + ")" : token;
    document.body.append(span);
    const color = getComputedStyle(span).color;
    span.remove();
    return color;
  }

  // Any CSS colour (oklch, light-dark, color-mix) as rgba, which canvas always accepts.
  function rgba(color, alpha = 1) {
    probe.clearRect(0, 0, 1, 1);
    probe.fillStyle = "#000";
    probe.fillStyle = color;
    probe.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = probe.getImageData(0, 0, 1, 1).data;
    return "rgba(" + r + "," + g + "," + b + "," + ((a / 255) * alpha).toFixed(3) + ")";
  }

  function getPalette() {
    if (!palette) {
      const body = getComputedStyle(document.body);
      palette = {
        font: "12px " + body.fontFamily,
        text: rgba(resolve("--tblr-secondary-color")),
        grid: rgba(resolve("--fnx-border"), 0.6),
        surface: rgba(resolve("--tblr-bg-surface")),
        cache: new Map(),
      };
    }
    return palette;
  }

  function color(token, alpha = 1) {
    const p = getPalette();
    const key = token + "/" + alpha;
    if (!p.cache.has(key)) {
      p.cache.set(key, rgba(resolve(token), alpha));
    }
    return p.cache.get(key);
  }

  // Opaque hatch (surface plus diagonal lines) so stacked layers never show through.
  function hatch(u, token) {
    const ratio = devicePixelRatio || 1;
    const size = Math.round(6 * ratio);
    const tile = document.createElement("canvas");
    tile.width = tile.height = size;
    const ctx = tile.getContext("2d");
    ctx.fillStyle = getPalette().surface;
    ctx.fillRect(0, 0, size, size);
    ctx.strokeStyle = color(token);
    ctx.lineWidth = 1.5 * ratio;
    ctx.beginPath();
    for (const offset of [-size, 0, size]) {
      ctx.moveTo(offset, size);
      ctx.lineTo(offset + size, 0);
    }
    ctx.stroke();
    return u.ctx.createPattern(tile, "repeat");
  }

  function gradient(u, token, top, bottom) {
    const { top: y0, height } = u.bbox;
    const fill = u.ctx.createLinearGradient(0, y0, 0, y0 + height);
    fill.addColorStop(0, color(token, top));
    fill.addColorStop(1, color(token, bottom));
    return fill;
  }

  // ---------- formatting ----------

  const zoneOpts = { timeZone: fmt.timeZone, hourCycle: "h23" };
  const dayFormat = new Intl.DateTimeFormat(undefined, { ...zoneOpts, month: "short", day: "numeric" });
  const clockFormat = new Intl.DateTimeFormat(undefined, { ...zoneOpts, hour: "2-digit", minute: "2-digit" });
  const secondFormat = new Intl.DateTimeFormat(undefined, {
    ...zoneOpts, hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const numberFormats = new Map();

  function number(value, decimals) {
    if (!numberFormats.has(decimals)) {
      numberFormats.set(decimals, new Intl.NumberFormat(undefined, { maximumFractionDigits: decimals }));
    }
    return numberFormats.get(decimals).format(value);
  }

  function valueText(spec, value) {
    if (value == null) {
      return "–";
    }
    if (spec.yLabels[String(value)] !== undefined) {
      return spec.yLabels[String(value)];
    }
    const text = number(value, spec.decimals);
    return spec.unit ? text + (spec.unit === "%" ? " %" : " " + spec.unit) : text;
  }

  // Clock ticks under a day, with the date under the first tick of each day; dates above.
  function timeTicks(u, splits, _axis, _space, increment) {
    let previous = null;
    return splits.map((seconds) => {
      const date = new Date(seconds * 1000);
      const day = dayFormat.format(date);
      if (increment >= 86400) {
        return day;
      }
      const clock = (increment < 60 ? secondFormat : clockFormat).format(date);
      const label = day !== previous ? clock + "\n" + day : clock;
      previous = day;
      return label;
    });
  }

  function axisSize(u, values, axisIdx, cycleNum) {
    const axis = u.axes[axisIdx];
    if (cycleNum > 1) {
      return axis._size;
    }
    let width = 0;
    if (values) {
      u.ctx.font = axis.font[0];
      for (const value of values) {
        width = Math.max(width, u.ctx.measureText(String(value)).width / (devicePixelRatio || 1));
      }
    }
    return Math.ceil(width) + 14;
  }

  // ---------- tooltip ----------

  function tooltip(spec) {
    let tip;
    return {
      hooks: {
        init(u) {
          tip = document.createElement("div");
          tip.className = "fnx-chart-tip";
          tip.hidden = true;
          u.over.append(tip);
        },
        setCursor(u) {
          const index = u.cursor.idx;
          const values = index == null ? [] : spec.series.map((s) => s.values[index]);
          if (index == null || values.every((value) => value == null)) {
            tip.hidden = true;
            return;
          }
          const head = document.createElement("div");
          head.className = "fnx-chart-tip-time";
          head.textContent = fmt.event(new Date(spec.x[index] * 1000));
          const rows = [];
          spec.series.forEach((series, i) => {
            if (values[i] == null) {
              return;
            }
            const row = document.createElement("div");
            row.className = "fnx-chart-tip-row";
            const swatch = document.createElement("span");
            swatch.className = "fnx-chart-tip-swatch";
            swatch.style.background = series.hatch ? getPalette().text : color(series.color);
            const name = document.createElement("span");
            name.textContent = series.label;
            const value = document.createElement("strong");
            value.textContent = valueText(spec, values[i]);
            row.append(swatch, name, value);
            if (spec.band && spec.band[0][index] != null && spec.band[0][index] !== spec.band[1][index]) {
              const range = document.createElement("span");
              range.className = "fnx-chart-tip-range";
              range.textContent = valueText(spec, spec.band[0][index]) + " – " + valueText(spec, spec.band[1][index]);
              row.append(range);
            }
            rows.push(row);
          });
          tip.replaceChildren(head, ...rows);
          tip.hidden = false;
          const left = u.cursor.left;
          const width = tip.offsetWidth;
          const room = u.over.clientWidth;
          tip.style.left = (left + 14 + width > room ? Math.max(0, left - 14 - width) : left + 14) + "px";
        },
      },
    };
  }

  // ---------- options per kind ----------

  function axes(spec) {
    const p = getPalette();
    const common = {
      stroke: p.text,
      font: p.font,
      ticks: { show: false },
      grid: { stroke: p.grid, width: 1 },
      border: { show: false },
    };
    const x = { ...common, grid: { show: false }, space: 72, size: 40, gap: 6, values: timeTicks };
    const y = {
      ...common,
      space: 36,
      gap: 8,
      size: axisSize,
      values: (u, splits) => splits.map((value) => valueText(spec, value)),
    };
    if (Object.keys(spec.yLabels).length) {
      y.splits = () => Object.keys(spec.yLabels).map(Number);
    } else if (spec.decimals === 0) {
      y.incrs = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1e3, 2e3, 5e3, 1e4, 2e4, 5e4, 1e5, 2e5, 5e5, 1e6];
    }
    return [x, y];
  }

  function isolatedPoints(u, seriesIdx, show) {
    if (show) {
      return null;
    }
    const values = u.data[seriesIdx];
    const [from, to] = u.series[0].idxs;
    const indices = [];
    for (let i = from; i <= to; i++) {
      if (values[i] != null && values[i - 1] == null && values[i + 1] == null) {
        indices.push(i);
      }
    }
    return indices.length ? indices : null;
  }

  function lineSeries(spec, step) {
    const token = spec.series[0].color;
    const few = spec.series[0].values.filter((value) => value != null).length <= 60;
    const series = {
      label: spec.series[0].label,
      stroke: color(token),
      width: 1.75,
      fill: (u) => gradient(u, token, step ? 0.22 : 0.18, 0.02),
      points: {
        show: few,
        filter: isolatedPoints,
        size: 5,
        width: 1.5,
        stroke: color(token),
        fill: getPalette().surface,
      },
      paths: step ? uPlot.paths.stepped({ align: 1 }) : undefined,
      spanGaps: false,
    };
    if (!spec.band) {
      return { series: [series], data: [spec.series[0].values], bands: [] };
    }
    const edge = { stroke: "transparent", width: 0, points: { show: false }, spanGaps: false };
    return {
      series: [series, { ...edge, label: "max" }, { ...edge, label: "min" }],
      data: [spec.series[0].values, spec.band[1], spec.band[0]],
      bands: [{ series: [2, 3], fill: color(token, 0.16) }],
    };
  }

  // Cumulative shares; drawn top layer first so each lower, opaque layer covers the rest.
  function stackSeries(spec) {
    const sums = spec.series.map(() => []);
    spec.x.forEach((_x, j) => {
      let total = 0;
      spec.series.forEach((series, i) => {
        const value = series.values[j];
        total = value == null ? null : total == null ? null : total + value;
        sums[i][j] = total;
      });
    });
    const order = spec.series.map((_s, i) => i).reverse();
    const surface = getPalette().surface;
    return {
      series: order.map((i) => ({
        label: spec.series[i].label,
        stroke: surface,
        width: 1,
        fill: spec.series[i].hatch ? (u) => hatch(u, spec.series[i].color) : color(spec.series[i].color),
        points: { show: false },
        spanGaps: false,
      })),
      data: order.map((i) => sums[i]),
      bands: [],
    };
  }

  function options(element, spec, size) {
    const built = spec.kind === "stack" ? stackSeries(spec) : lineSeries(spec, spec.kind === "step");
    const scales = { x: { time: true } };
    if (spec.kind === "stack") {
      scales.y = { range: [0, 100] };
    } else if (spec.kind === "step") {
      scales.y = { range: [-0.08, 1.08] };
    }
    if (spec.yRange) {
      scales.y = { range: spec.yRange };
    }
    const zoomable = Boolean(spec.zoom);
    const opts = {
      ...size,
      tzDate: (seconds) => uPlot.tzDate(new Date(seconds * 1000), fmt.timeZone),
      legend: { show: false },
      padding: [10, 8, 0, 0],
      scales,
      axes: axes(spec),
      series: [{}, ...built.series],
      bands: built.bands,
      // Without zoom the chart is a static sparkline: no cursor or tooltip.
      cursor: {
        show: zoomable,
        y: false,
        points: { size: 8, width: 2, fill: getPalette().surface },
        drag: { x: zoomable, y: false, setScale: spec.zoom === "local" },
        bind: { dblclick: () => () => null },
      },
      select: { show: zoomable },
      plugins: zoomable ? [tooltip(spec)] : [],
      hooks: { setSelect: [(u) => selected(element, spec, u)] },
    };
    return { opts, data: [spec.x, ...built.data] };
  }

  // ---------- zoom ----------

  function selected(element, spec, u) {
    const { left, width } = u.select;
    if (width < 4) {
      return;
    }
    const min = u.posToVal(left, "x");
    const max = u.posToVal(left + width, "x");
    if (spec.zoom !== "local" && Math.floor(max) - Math.floor(min) < 1) {
      u.setSelect({ left: 0, width: 0, top: 0, height: 0 }, false);
      return;
    }
    if (spec.zoom === "local") {
      if (spec.key) {
        zooms.set(spec.key, [min, max]);
      }
      element.classList.add("fnx-chart-zoomed");
      return;
    }
    u.setSelect({ left: 0, width: 0, top: 0, height: 0 }, false);
    const form = document.querySelector(spec.zoom);
    if (!form) {
      return;
    }
    const period = form.elements.period;
    if (period) {
      period.value = "custom";
    }
    const bounds = { from: new Date(min * 1000), to: new Date(max * 1000) };
    for (const name of ["from", "to"]) {
      const local = window.ui.localInput(bounds[name]);
      if (form.elements[name]) {
        form.elements[name].value = local;
      }
      const shown = form.querySelector('[data-ui-instant="' + name + '"]');
      if (shown) {
        shown.value = local;
      }
    }
    if (form.elements.tz) {
      form.elements.tz.value = fmt.timeZone;
    }
    element.classList.add("fnx-chart-loading");
    const done = () => element.classList.remove("fnx-chart-loading");
    form.addEventListener("htmx:afterRequest", done, { once: true });
    if (!form.checkValidity()) {
      done();
    }
    form.requestSubmit();
  }

  function resetZoom(element) {
    const entry = charts.get(element);
    if (!entry) {
      return;
    }
    zooms.delete(entry.spec.key);
    element.classList.remove("fnx-chart-zoomed");
    const x = entry.spec.x;
    entry.plot.setScale("x", { min: x[0], max: x[x.length - 1] });
  }

  // ---------- lifecycle ----------

  const resizer = new ResizeObserver((entries) => {
    for (const { target } of entries) {
      const entry = charts.get(target);
      const size = { width: target.clientWidth, height: target.clientHeight };
      if (entry && size.width > 0 && size.height > 0 && (size.width !== entry.plot.width || size.height !== entry.plot.height)) {
        entry.plot.setSize(size);
      }
    }
  });

  function create(element) {
    const spec = charts.get(element)?.spec || JSON.parse(element.dataset.uiChart || "null");
    if (!spec || !spec.x.length) {
      return;
    }
    destroy(element);
    const size = { width: element.clientWidth || 600, height: element.clientHeight || 200 };
    const { opts, data } = options(element, spec, size);
    const plot = new uPlot(opts, data, element);
    charts.set(element, { plot, spec });
    resizer.observe(element);
    if (spec.zoom === "local") {
      const reset = document.createElement("button");
      reset.type = "button";
      reset.className = "btn btn-sm fnx-chart-reset";
      reset.textContent = strings.resetZoom || "Reset zoom";
      reset.addEventListener("click", () => resetZoom(element));
      element.append(reset);
      plot.over.addEventListener("dblclick", () => resetZoom(element));
      const zoom = spec.key && zooms.get(spec.key);
      const inside = zoom && zoom[0] >= spec.x[0] && zoom[1] <= spec.x[spec.x.length - 1];
      if (zoom && !inside) {
        zooms.delete(spec.key);
      }
      if (inside) {
        plot.setScale("x", { min: zoom[0], max: zoom[1] });
        element.classList.add("fnx-chart-zoomed");
      }
    }
  }

  function destroy(element) {
    const entry = charts.get(element);
    if (entry) {
      resizer.unobserve(element);
      entry.plot.destroy();
      element.querySelector(".fnx-chart-reset")?.remove();
      charts.delete(element);
    }
  }

  function sweep() {
    for (const element of [...charts.keys()]) {
      if (!element.isConnected) {
        destroy(element);
      }
    }
  }

  function init(root) {
    sweep();
    for (const element of within(root, "[data-ui-chart]")) {
      if (!charts.has(element)) {
        create(element);
      }
    }
  }

  function redraw() {
    palette = null;
    for (const element of [...charts.keys()]) {
      if (element.isConnected) {
        create(element);
      }
    }
    sweep();
  }

  document.addEventListener("htmx:beforeCleanupElement", (event) => {
    within(event.target, "[data-ui-chart]").forEach(destroy);
  });
  document.addEventListener("ui:theme", () => requestAnimationFrame(redraw));
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => requestAnimationFrame(redraw));

  init(document.body);
  htmx.onLoad(init);
})();
