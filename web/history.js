import { $, el, getJSON, number, clock } from "./common.js";

const MAX_LINES = 8; // one per colour in the palette
const HEIGHT = 360;
const PAD = { left: 46, right: 12, top: 12, bottom: 28 };

let data = null;
let hover = null; // index of the sweep under the pointer
let timer;
const slots = new Map(); // model -> colour slot; kept while the model is selected
let known = new Set(); // models already offered, so new ones can be shown automatically

const svgEl = (tag, attributes, text) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text != null) node.textContent = text;
  return node;
};
const mean = (values) => values.reduce((a, b) => a + b, 0) / values.length;
const present = (values) => values.filter((v) => v != null);
const colour = (model) => `var(--s${slots.get(model) + 1})`;
const when = (t) =>
  Number($("hours").value) > 24
    ? `${new Date(t * 1000).toLocaleDateString([], { day: "numeric", month: "short" })} ${clock(t)}`
    : clock(t);

function select(model) {
  const used = new Set(slots.values());
  for (let i = 0; i < MAX_LINES; i++) {
    if (!used.has(i)) return slots.set(model, i);
  }
}

// Trailing average. Failed sweeps stay empty so smoothing never hides a gap.
function smooth(values) {
  const size = Number($("window").value);
  return values.map((v, i) => (v == null ? null : mean(present(values.slice(Math.max(0, i - size + 1), i + 1)))));
}

function niceStep(max) {
  const raw = max / 4;
  const power = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 5, 10].map((n) => n * power).find((step) => step >= raw);
}

let scale = null;

function renderChart() {
  const svg = $("svg");
  const width = svg.clientWidth;
  const { sweeps } = data;
  const lines = [...slots.keys()].filter((m) => data.series[m]).map((m) => [m, smooth(data.series[m])]);
  const values = lines.flatMap(([, v]) => present(v));
  svg.replaceChildren();
  scale = null;
  $("tooltip").hidden = true;
  if (!values.length) {
    svg.append(svgEl("text", { x: width / 2, y: HEIGHT / 2, "text-anchor": "middle" },
      sweeps.length ? "No successful measurements to show" : "No completed sweeps in this period yet"));
    return;
  }

  const step = niceStep(Math.max(...values));
  const top = Math.ceil(Math.max(...values) / step) * step;
  const [start, end] = [sweeps[0], sweeps.at(-1)];
  const x = (t) => end === start ? (PAD.left + width - PAD.right) / 2
    : PAD.left + ((t - start) / (end - start)) * (width - PAD.left - PAD.right);
  const y = (v) => HEIGHT - PAD.bottom - (v / top) * (HEIGHT - PAD.top - PAD.bottom);
  scale = { x, y, lines, width };

  for (let i = 0; i * step <= top * 1.0001; i++) {
    const v = i * step;
    svg.append(svgEl("line", { class: "grid", x1: PAD.left, x2: width - PAD.right, y1: y(v), y2: y(v) }));
    svg.append(svgEl("text", { x: PAD.left - 8, y: y(v) + 4, "text-anchor": "end" }, +v.toPrecision(4)));
  }
  const ticks = end === start ? 0 : Math.max(1, Math.min(6, Math.floor(width / 130)));
  for (let i = 0; i <= ticks; i++) {
    const t = ticks ? start + ((end - start) * i) / ticks : start;
    const anchor = !ticks ? "middle" : i === 0 ? "start" : i === ticks ? "end" : "middle";
    svg.append(svgEl("text", { x: x(t), y: HEIGHT - 6, "text-anchor": anchor }, when(t)));
  }
  for (const [model, series] of lines) {
    let path = "";
    series.forEach((v, i) => {
      if (v == null) return;
      const gapBefore = series[i - 1] == null;
      path += `${gapBefore ? "M" : "L"}${x(sweeps[i])},${y(v)}`;
      // A point between two gaps has no line, so draw it as a dot.
      if (gapBefore && series[i + 1] == null) {
        svg.append(svgEl("circle", { cx: x(sweeps[i]), cy: y(v), r: 4, style: `fill:${colour(model)}` }));
      }
    });
    svg.append(svgEl("path", { class: "series", d: path, style: `stroke:${colour(model)}` }));
  }
  svg.append(svgEl("g", { id: "cross" }));
  if (hover != null) showSweep(Math.min(hover, sweeps.length - 1));
}

function showSweep(index) {
  if (!scale) return;
  hover = index;
  const { x, y, lines, width } = scale;
  const t = data.sweeps[index];
  const cross = document.getElementById("cross");
  cross.replaceChildren(svgEl("line", { class: "cross", x1: x(t), x2: x(t), y1: PAD.top, y2: HEIGHT - PAD.bottom }));
  const readings = lines.map(([model, v]) => [model, v[index]]).sort((a, b) => (b[1] ?? -1) - (a[1] ?? -1));
  for (const [model, v] of readings) {
    if (v != null) cross.append(svgEl("circle", { cx: x(t), cy: y(v), r: 4, style: `fill:${colour(model)};stroke:var(--surface);stroke-width:2` }));
  }
  const tooltip = $("tooltip");
  tooltip.replaceChildren(
    el("div", { className: "muted" }, when(t)),
    ...readings.map(([model, v]) =>
      el("div", {},
        el("span", { className: "key", style: `background:${colour(model)}` }),
        el("strong", {}, v == null ? "No result" : number(v)),
        el("span", { className: "muted" }, model))),
  );
  tooltip.hidden = false;
  const left = x(t);
  const flip = x(t) > width / 2;
  tooltip.style.left = `${Math.max(0, flip ? left - tooltip.offsetWidth - 12 : left + 12)}px`;
}

function hideSweep() {
  hover = null;
  $("tooltip").hidden = true;
  document.getElementById("cross")?.replaceChildren();
}

function renderLegend() {
  $("legend").replaceChildren(
    ...Object.keys(data.series).map((model) => {
      const on = slots.has(model);
      const box = el("input", { type: "checkbox", checked: on, disabled: !on && slots.size >= MAX_LINES });
      box.onchange = () => {
        if (box.checked) select(model);
        else slots.delete(model);
        render();
      };
      const key = el("span", { className: "key", style: on ? `background:${colour(model)}` : "" });
      return el("label", { className: on ? "" : "off" }, box, key, model);
    }),
  );
}

function renderTable() {
  $("rows").replaceChildren(
    ...Object.entries(data.series).map(([model, values]) => {
      const good = present(values);
      const cells = good.length
        ? [values.at(-1), mean(good), Math.min(...good), Math.max(...good)]
        : [null, null, null, null];
      return el("tr", {},
        el("td", {}, model),
        ...cells.map((v) => el("td", { className: "num" }, number(v))),
        el("td", { className: "num" }, `${good.length} of ${values.length} sweeps`));
    }),
  );
}

function render() {
  renderChart();
  renderLegend();
  renderTable();
}

async function load() {
  clearTimeout(timer);
  $("chart").style.opacity = data ? 0.6 : 1;
  try {
    const hours = $("hours").value;
    const fresh = await getJSON(`api/history?hours=${hours}`);
    if (hours !== $("hours").value) return; // a newer request is on its way
    data = fresh;
    for (const model of slots.keys()) if (!data.series[model]) slots.delete(model);
    const speed = (m) => (present(data.series[m]).length ? mean(present(data.series[m])) : -1);
    Object.keys(data.series)
      .filter((m) => !known.has(m) && speed(m) >= 0)
      .sort((a, b) => speed(b) - speed(a))
      .forEach(select); // does nothing once every colour is used
    known = new Set(Object.keys(data.series));
    $("banner").hidden = true;
    $("state").textContent = `Updated ${clock(data.generated_at)}`;
    render();
  } catch (error) {
    $("banner").textContent = `Update unavailable: ${error.message}.`;
    $("banner").hidden = false;
  }
  $("chart").style.opacity = 1;
  clearTimeout(timer);
  timer = setTimeout(load, 60000);
}

$("hours").onchange = load;
$("window").onchange = () => data && render();
$("svg").onpointermove = (event) => {
  if (!scale) return;
  const px = event.clientX - $("svg").getBoundingClientRect().left;
  let nearest = 0;
  data.sweeps.forEach((t, i) => {
    if (Math.abs(scale.x(t) - px) < Math.abs(scale.x(data.sweeps[nearest]) - px)) nearest = i;
  });
  showSweep(nearest);
};
$("svg").onpointerleave = hideSweep;
$("svg").onblur = hideSweep;
$("svg").onkeydown = (event) => {
  const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
  if (!move || !scale) return;
  event.preventDefault();
  const last = data.sweeps.length - 1;
  showSweep(hover == null ? last : Math.max(0, Math.min(last, hover + move)));
};
new ResizeObserver(() => data && renderChart()).observe($("chart"));
load();
