/*
 * Dashboard charts. Each chart's spec is printed as JSON inside its [data-chart] element by
 * templates/charts.html, along with a legend and a table of every value, so the page reads
 * fine without this script. This file draws the SVG and the hover/keyboard readout.
 *
 * The page's security policy forbids inline styles: colours come from CSS classes (k-<series key>),
 * geometry from SVG attributes, and the tooltip is moved through the CSSOM, which the policy allows.
 * Money values are USD cents.
 */
(() => {
  const hosts = [...document.querySelectorAll("[data-chart]")];
  if (!hosts.length) return;
  const NS = "http://www.w3.org/2000/svg";
  const shortDate = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const longDate = new Intl.DateTimeFormat("en-US", { weekday: "short", month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
  const asDate = (iso) => new Date(`${iso}T00:00:00Z`);

  const valueText = {
    money: (cents) => {
      const d = cents / 100;
      return Math.abs(d) >= 1000
        ? `$${Math.round(d).toLocaleString("en-US")}`
        : `$${d.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    },
    count: (n) => n.toLocaleString("en-US", { maximumFractionDigits: 1 }),
    percent: (v) => `${(v * 100).toFixed(1)}%`,
  };
  const axisText = {
    money: (cents) => {
      const d = cents / 100;
      if (d >= 1000) return `$${+(d / 1000).toFixed(1)}K`;
      return Number.isInteger(d) ? `$${d}` : `$${d.toFixed(2)}`;
    },
    count: (n) => (n >= 10000 ? `${+(n / 1000).toFixed(1)}K` : n.toLocaleString("en-US")),
    percent: (v) => `${+(v * 100).toFixed(2)}%`,
  };

  function el(name, attrs = {}, parent) {
    const node = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (parent) parent.appendChild(node);
    return node;
  }

  /* Round the top of the axis up to 1, 2, 2.5 or 5 × a power of ten; counts step by whole numbers. */
  function scale(max, format) {
    if (!(max > 0)) max = { money: 100, percent: 0.01 }[format] || 1;
    const raw = max / 4;
    const magnitude = 10 ** Math.floor(Math.log10(raw));
    const n = raw / magnitude;
    let step = (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * magnitude;
    if (format === "count") step = Math.max(1, Math.ceil(step));
    if (format === "money") step = Math.max(1, Math.round(step));
    const top = Math.ceil(max / step - 1e-9) * step;
    const ticks = [];
    for (let t = 0; t <= top + step / 2; t += step) ticks.push(t);
    return { top, ticks };
  }

  /* A column square at the baseline and rounded at its top. */
  function columnPath(x, y, w, h, rounded) {
    const r = rounded ? Math.min(4, h, w / 2) : 0;
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
  }

  function draw(host) {
    const spec = JSON.parse(host.querySelector('script[type="application/json"]').textContent);
    host.querySelector(".chart-fallback")?.remove();
    host.querySelector("svg")?.remove();
    const width = Math.floor(host.clientWidth);
    if (!width) return;
    const height = host.closest(".chart-tall") ? 260 : 200;
    const labels = spec.labels;
    const n = labels.length;
    const series = spec.series;
    const refs = spec.refs || [];
    const fmt = spec.format || "count";
    const stacked = spec.kind === "columns" && spec.stacked;

    let max = 0;
    for (let i = 0; i < n; i += 1) {
      const values = series.map((s) => s.values[i]).filter((v) => v != null);
      max = Math.max(max, stacked ? values.reduce((a, b) => a + b, 0) : Math.max(0, ...values));
    }
    refs.forEach((r) => { max = Math.max(max, r.value); });
    const { top: yTop, ticks } = scale(max, fmt);
    const tickLabels = ticks.map((t) => axisText[fmt](t));
    const left = Math.max(...tickLabels.map((t) => t.length)) * 6.6 + 14;
    // Lines can name their series at the right edge, so the reader needn't match colours to the legend.
    const endLabels = spec.kind === "lines" && spec.end_labels && width >= 360
      ? series.filter((s) => s.values.some((v) => v != null)) : [];
    const right = endLabels.length ? Math.max(...endLabels.map((s) => (s.short || s.name).length)) * 6.4 + 18 : 10;
    const top = 14;
    const bottom = 26;
    const plotW = Math.max(40, width - left - right);
    const plotH = height - top - bottom;
    const band = plotW / n;
    const x = (i) => left + band * (i + 0.5);
    const y = (v) => top + plotH - (v / yTop) * plotH;

    const svg = el("svg", { class: "chart-svg", width, height, viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true", focusable: "false" });
    ticks.forEach((t, k) => {
      el("line", { class: k ? "grid" : "baseline", x1: left, x2: left + plotW, y1: Math.round(y(t)) + 0.5, y2: Math.round(y(t)) + 0.5 }, svg);
      el("text", { class: "axis", x: left - 8, y: y(t) + 4, "text-anchor": "end" }, svg).textContent = tickLabels[k];
    });
    const room = Math.max(2, Math.floor(plotW / 64));
    const every = Math.ceil(n / room);
    for (let i = n - 1; i >= 0; i -= every) {
      const anchor = i === n - 1 && n > 1 ? "end" : i - every < 0 && n > 1 ? "start" : "middle";
      const at = anchor === "end" ? x(i) + Math.min(band / 2, 14) : anchor === "start" ? x(i) - Math.min(band / 2, 14) : x(i);
      el("text", { class: "axis", x: at, y: height - 6, "text-anchor": anchor }, svg).textContent = shortDate.format(asDate(labels[i]));
    }
    if (spec.band && spec.band.from != null) {
      el("rect", { class: "band-fill", x: left + band * spec.band.from, y: top, width: band * (n - spec.band.from), height: plotH }, svg);
    }
    const hoverBand = el("rect", { class: "hover-band", y: top, width: band, height: plotH, visibility: "hidden" }, svg);

    const dots = [];
    if (spec.kind === "columns") {
      const barW = Math.max(1, Math.min(24, band * 0.68));
      for (let i = 0; i < n; i += 1) {
        let base = 0;
        const positive = series.map((s) => s.values[i] || 0);
        const last = positive.reduce((acc, v, k) => (v > 0 ? k : acc), -1);
        positive.forEach((v, k) => {
          if (v <= 0) return;
          const y0 = y(base);
          const y1 = y(base + v);
          const gap = base > 0 ? 2 : 0;
          const h = Math.max(0.5, y0 - y1 - gap);
          el("path", { class: `mark k-${series[k].key}`, d: columnPath(x(i) - barW / 2, y1, barW, h, k === last) }, svg);
          base += v;
        });
      }
    } else {
      series.forEach((s) => {
        let line = "";
        let area = "";
        let run = [];
        const flush = () => {
          if (run.length > 1) {
            line += `M${run.map(([i, v]) => `${x(i)},${y(v)}`).join("L")}`;
            if (s.area) area += `M${x(run[0][0])},${y(0)}L${run.map(([i, v]) => `${x(i)},${y(v)}`).join("L")}L${x(run[run.length - 1][0])},${y(0)}Z`;
          } else if (run.length === 1) {
            el("circle", { class: `dot k-${s.key}`, cx: x(run[0][0]), cy: y(run[0][1]), r: 3 }, svg);
          }
          run = [];
        };
        s.values.forEach((v, i) => (v == null ? flush() : run.push([i, v])));
        flush();
        if (area) el("path", { class: `area k-${s.key}`, d: area }, svg);
        if (line) el("path", { class: `line k-${s.key}${s.dashed ? " dashed" : ""}`, d: line }, svg);
      });
      series.forEach((s) => dots.push(el("circle", { class: `dot k-${s.key}`, r: 4, visibility: "hidden" }, svg)));
      // Each label sits level with its series' latest value, nudged apart so none overlap.
      const placed = endLabels.map((s) => {
        const last = s.values.reduce((at, v, i) => (v == null ? at : i), -1);
        return { s, last, at: y(s.values[last]) };
      }).sort((a, b) => a.at - b.at);
      placed.forEach((p, k) => { if (k) p.at = Math.max(p.at, placed[k - 1].at + 13); });
      const overflow = placed.length ? placed[placed.length - 1].at - (top + plotH) : 0;
      if (overflow > 0) placed.forEach((p) => { p.at -= overflow; });
      placed.forEach(({ s, last, at }) => {
        el("circle", { class: `dot k-${s.key}`, cx: x(last), cy: y(s.values[last]), r: 3 }, svg);
        el("text", { class: "end-label", x: left + plotW + 8, y: at + 4 }, svg).textContent = s.short || s.name;
      });
    }
    refs.forEach((r) => {
      const ry = Math.round(y(r.value)) + 0.5;
      el("line", { class: "ref", x1: left, x2: left + plotW, y1: ry, y2: ry }, svg);
      el("text", { class: "ref-label", x: left + plotW, y: ry - 5, "text-anchor": "end" }, svg).textContent = `${r.label} ${valueText[fmt](r.value)}`;
    });
    const crosshair = el("line", { class: "crosshair", y1: top, y2: top + plotH, visibility: "hidden" }, svg);
    host.appendChild(svg);

    let tip = host.querySelector(".chart-tip");
    if (!tip) {
      tip = document.createElement("div");
      tip.className = "chart-tip";
      tip.hidden = true;
      host.appendChild(tip);
    }
    let current = null;

    function show(i) {
      current = i;
      const cx = x(i);
      if (spec.kind === "columns") {
        hoverBand.setAttribute("x", left + band * i);
        hoverBand.setAttribute("visibility", "visible");
      } else {
        crosshair.setAttribute("x1", cx);
        crosshair.setAttribute("x2", cx);
        crosshair.setAttribute("visibility", "visible");
        series.forEach((s, k) => {
          const v = s.values[i];
          if (v == null) dots[k].setAttribute("visibility", "hidden");
          else {
            dots[k].setAttribute("cx", cx);
            dots[k].setAttribute("cy", y(v));
            dots[k].setAttribute("visibility", "visible");
          }
        });
      }
      tip.replaceChildren();
      const head = document.createElement("div");
      head.className = "chart-tip-date";
      head.textContent = longDate.format(asDate(labels[i]));
      tip.appendChild(head);
      // Columns list only the series present that day; lines list every series with a value.
      const rows = series.map((s) => [s, s.values[i]]).filter(([, v]) => v != null && (spec.kind !== "columns" || v !== 0));
      if (!rows.length) {
        const none = document.createElement("div");
        none.className = "chart-tip-note";
        none.textContent = "No value";
        tip.appendChild(none);
      }
      rows.forEach(([s, v]) => {
        const row = document.createElement("div");
        row.className = "chart-tip-row";
        const key = document.createElement("span");
        key.className = `key key-line k-${s.key}${s.dashed ? " key-dashed" : ""}`;
        const value = document.createElement("strong");
        value.textContent = valueText[fmt](v);
        const name = document.createElement("span");
        name.textContent = s.name;
        row.append(key, value, name);
        tip.appendChild(row);
      });
      if (stacked && rows.length > 1) {
        const row = document.createElement("div");
        row.className = "chart-tip-row chart-tip-total";
        const value = document.createElement("strong");
        value.textContent = valueText[fmt](rows.reduce((a, [, v]) => a + v, 0));
        const name = document.createElement("span");
        name.textContent = "Total";
        row.append(document.createElement("span"), value, name);
        tip.appendChild(row);
      }
      if (spec.band && spec.band.from != null && i >= spec.band.from) {
        const note = document.createElement("div");
        note.className = "chart-tip-note";
        note.textContent = spec.band.label;
        tip.appendChild(note);
      }
      tip.hidden = false;
      const tw = tip.offsetWidth;
      const px = cx + 14 + tw > width ? Math.max(0, cx - 14 - tw) : cx + 14;
      tip.style.transform = `translate(${Math.round(px)}px, ${top}px)`;
    }

    function hide() {
      current = null;
      tip.hidden = true;
      hoverBand.setAttribute("visibility", "hidden");
      crosshair.setAttribute("visibility", "hidden");
      dots.forEach((d) => d.setAttribute("visibility", "hidden"));
    }

    host.onpointermove = (event) => {
      const box = svg.getBoundingClientRect();
      const px = event.clientX - box.left;
      if (px < left - 4 || px > left + plotW + 4) return hide();
      show(Math.min(n - 1, Math.max(0, Math.floor((px - left) / band))));
    };
    host.onpointerleave = () => { if (document.activeElement !== host) hide(); };
    host.onfocus = () => show(current ?? n - 1);
    host.onblur = hide;
    host.onkeydown = (event) => {
      const moves = { ArrowLeft: -1, ArrowRight: 1, Home: -n, End: n };
      if (!(event.key in moves)) return;
      event.preventDefault();
      show(Math.min(n - 1, Math.max(0, (current ?? n - 1) + moves[event.key])));
    };
  }

  // Redraw only when a chart's width changes; drawing itself changes the height.
  const drawn = new Map();
  const redraw = (host) => {
    const width = Math.floor(host.clientWidth);
    if (drawn.get(host) === width) return;
    drawn.set(host, width);
    draw(host);
  };
  hosts.forEach(redraw);
  let frame;
  const observer = new ResizeObserver(() => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => hosts.forEach(redraw));
  });
  hosts.forEach((host) => observer.observe(host));
})();
