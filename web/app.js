import { $, el, getJSON, number, clock } from "./common.js";

const HEALTH = {
  healthy: ["Healthy", "good", 0],
  fair: ["Slower", "warning", 1],
  slow: ["Slow", "serious", 2],
  degraded: ["Partial failure", "serious", 3],
  failed: ["Failed", "critical", 4],
  checking: ["Checking", "neutral", 5],
};
const ERRORS = {
  access_denied: "Access denied",
  rate_limited: "Rate limited",
  not_found: "Not found",
  method_not_allowed: "Method not allowed",
  payload_rejected: "Request rejected",
  server_error: "Server error",
  http_error: "HTTP error",
  api_error: "API returned an error",
  timeout: "Timed out",
  network_error: "Network error",
  network_or_config_error: "Cannot reach the gateway; check the address",
  worker_error: "Internal collector error",
  protocol_error: "Unexpected response format",
  incomplete_stream: "Stream ended early",
  incomplete_response: "Incomplete response",
  token_budget_exhausted: "Used all tokens before answering",
  empty_output: "Empty answer",
};
// `help` receives the live settings, so the limits it mentions are always the real ones.
const COLUMNS = [
  {
    name: "Model", value: (m) => m.id.toLowerCase(), asc: true,
    help: () => "The model's name on the gateway. Click a name to see details of its latest test.",
  },
  {
    name: "Health", value: (m) => HEALTH[m.health][2], asc: true,
    help: ({ thresholds: t }) =>
      "Result of the latest test.\n" +
      `Healthy: first token within ${t.ttft_green_s} s and total within ${t.total_green_s} s.\n` +
      "Slower: over one of those limits.\n" +
      `Slow: first token over ${t.ttft_red_s} s or total over ${t.total_red_s} s.\n` +
      "Partial failure: only some of the test requests worked.\n" +
      "Failed: no usable answer.\n" +
      "Checking: being tested now.",
  },
  {
    name: "Tokens/s", value: (m) => m.summary?.tps, num: true,
    help: ({ thresholds: t }) =>
      "How fast the model writes: output tokens, including reasoning, divided by total time. Higher is better.\n" +
      `Yellow dot: ${t.tps_green} or less. Red dot: ${t.tps_yellow} or less.`,
  },
  {
    name: "First token", value: (m) => m.summary?.ttft_s, num: true, asc: true,
    help: ({ thresholds: t }) =>
      "Wait from sending the request until the first piece of the answer arrives. Reasoning counts as the first piece. Lower is better.\n" +
      `Yellow dot: over ${t.ttft_green_s} s. Red dot: over ${t.ttft_red_s} s.`,
  },
  {
    name: "Total", value: (m) => m.summary?.total_s, num: true, asc: true,
    help: ({ thresholds: t }) =>
      "Time from sending the request until the whole answer is finished. Models that reason more take longer. Lower is better.\n" +
      `Yellow dot: over ${t.total_green_s} s. Red dot: over ${t.total_red_s} s.`,
  },
  {
    name: "Intelligence", value: (m) => m.intelligence.score, num: true,
    help: () =>
      "Overall ability measured by Epoch AI across many public benchmarks. It is not measured here. Higher is better.\n" +
      "For comparison: Claude 3.5 Sonnet is 130 and GPT-5 is 150.\n" +
      "A dash means no match was found for this model.",
  },
  {
    name: "Context", value: (m) => m.context_window_tokens, num: true,
    help: () =>
      "The most tokens the model can handle in one request, counting your input and its answer together.\n" +
      "Unknown means the gateway does not report it and no value is set.",
  },
];

let data = null;
let clockOffset = 0; // server time minus browser time, in seconds
let fetchError = null;
let sort = { column: null, reversed: false };
const open = new Set();

const serverNow = () => Date.now() / 1000 + clockOffset;
const errorText = (code) => ERRORS[code] ?? code;

function level(value, green, red) {
  return value <= green ? "good" : value <= red ? "warning" : "critical";
}
function speedLevel(tps) {
  const t = data.config.thresholds;
  return tps > t.tps_green ? "good" : tps > t.tps_yellow ? "warning" : "critical";
}

function measure(value, unit, colour) {
  const cell = el("td", { className: "num" });
  // Only mark what needs attention; a good value stays plain.
  if (value != null && colour !== "good") cell.append(el("span", { className: `dot ${colour}` }));
  cell.append(number(value, unit));
  return cell;
}

function sorted(models) {
  const rank = { good: 0, warning: 1, critical: 2 };
  const group = (m) => (m.summary?.tps ? rank[speedLevel(m.summary.tps)] : 3);
  const byDefault = (a, b) =>
    group(a) - group(b) ||
    (b.intelligence.score ?? -1) - (a.intelligence.score ?? -1) ||
    (b.summary?.tps ?? 0) - (a.summary?.tps ?? 0) ||
    a.id.localeCompare(b.id);
  if (!sort.column) return [...models].sort(byDefault);
  const { value, asc } = sort.column;
  const direction = (asc ? 1 : -1) * (sort.reversed ? -1 : 1);
  return [...models].sort((a, b) => {
    const [x, y] = [value(a), value(b)];
    if (x == null || y == null) return (x == null) - (y == null) || byDefault(a, b);
    return (x < y ? -1 : x > y ? 1 : 0) * direction || byDefault(a, b);
  });
}

function showHelp(icon, column) {
  if (!data) return;
  const help = $("help");
  help.textContent = column.help(data.config);
  help.showPopover();
  const at = icon.getBoundingClientRect();
  const left = at.left + at.width / 2 - help.offsetWidth / 2;
  help.style.left = `${Math.max(8, Math.min(left, document.documentElement.clientWidth - help.offsetWidth - 8))}px`;
  help.style.top = `${at.bottom + 8}px`;
}
const hideHelp = () => $("help").hidePopover();

function infoIcon(column) {
  const icon = el("button", { type: "button", className: "info" }, "i");
  icon.setAttribute("aria-label", `About ${column.name}`);
  icon.setAttribute("aria-describedby", "help");
  icon.onmouseenter = icon.onfocus = icon.onclick = () => showHelp(icon, column);
  icon.onmouseleave = icon.onblur = hideHelp;
  return icon;
}

function renderHead() {
  $("head").replaceChildren(
    ...COLUMNS.map((column) => {
      const active = sort.column === column;
      const ascending = Boolean(column.asc) !== sort.reversed;
      const button = el("button", { type: "button" }, column.name + (active ? (ascending ? " ↑" : " ↓") : ""));
      button.onclick = () => {
        // First click sorts, second reverses, third returns to the default order.
        if (!active) sort = { column, reversed: false };
        else if (!sort.reversed) sort = { column, reversed: true };
        else sort = { column: null, reversed: false };
        renderHead();
        if (data) renderRows();
        $("head").children[COLUMNS.indexOf(column)].firstChild.focus();
      };
      const th = el("th", { scope: "col", className: column.num ? "num" : "" }, button, infoIcon(column));
      if (active) th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
      return th;
    }),
  );
}

function detailList(model) {
  const pairs = [];
  model.samples.forEach((s, i) => {
    const run = model.samples.length > 1 ? `Run ${i + 1}: ` : "";
    const http = s.http_status ? ` (HTTP ${s.http_status})` : "";
    pairs.push([`${run}Result`, (s.status === "ok" ? "OK" : errorText(s.status)) + http]);
    if (s.output_tokens != null) pairs.push([`${run}Output tokens`, s.output_tokens]);
    if (s.reasoning_tokens != null) pairs.push([`${run}of which reasoning`, s.reasoning_tokens]);
    if (s.cached_input_tokens != null) pairs.push([`${run}Cached input tokens`, s.cached_input_tokens]);
    if (s.text_chars != null) pairs.push([`${run}Answer length`, `${s.text_chars} characters`]);
    if (s.finish_reason) pairs.push([`${run}Finish reason`, s.finish_reason + (s.truncated ? " (truncated)" : "")]);
  });
  if (model.checked_at) pairs.push(["Checked at", clock(model.checked_at)]);
  if (model.context_source) pairs.push(["Context source", model.context_source]);
  const ai = model.intelligence;
  const reference = {
    automatic: `${ai.name} (matched by name)`,
    chosen: `${ai.name} (chosen by hand)`,
    unmatched: "No matching model",
    ambiguous: "Several models match",
  };
  pairs.push(["Intelligence reference", reference[ai.status]]);
  return el("dl", {}, ...pairs.map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, String(v)))));
}

function renderRows() {
  const t = data.config.thresholds;
  const focused = document.activeElement?.dataset?.model;
  const rows = sorted(data.models).flatMap((m) => {
    const [label, colour] = HEALTH[m.health];
    const button = el("button", { type: "button", className: "model" }, m.id);
    button.dataset.model = m.id;
    button.setAttribute("aria-expanded", open.has(m.id));
    button.onclick = () => {
      if (!open.delete(m.id)) open.add(m.id);
      renderRows();
    };
    const failure = m.samples.find((s) => s.status !== "ok");
    const old = m.cycle != null && m.cycle !== data.cycle;
    const note = old ? "Previous sweep" : failure ? errorText(failure.status) : null;
    const s = m.summary ?? {};
    const row = el(
      "tr", {},
      el("td", {}, button, note && el("span", { className: "sub" }, note)),
      el("td", {}, el("span", { className: `dot ${colour}` }), label),
      measure(s.tps, "", s.tps != null && speedLevel(s.tps)),
      measure(s.ttft_s, " s", level(s.ttft_s, t.ttft_green_s, t.ttft_red_s)),
      measure(s.total_s, " s", level(s.total_s, t.total_green_s, t.total_red_s)),
      el("td", { className: "num" }, m.intelligence.score == null ? "–" : String(Math.round(m.intelligence.score))),
      el("td", { className: "num" }, m.context_window_tokens?.toLocaleString("en") ?? "Unknown"),
    );
    if (!open.has(m.id)) return [row];
    return [row, el("tr", { className: "details" }, el("td", { colSpan: COLUMNS.length }, detailList(m)))];
  });
  $("rows").replaceChildren(...rows);
  if (focused) [...document.querySelectorAll(".model")].find((b) => b.dataset.model === focused)?.focus();
}

function tile(label, value, note) {
  return el(
    "div", { className: "tile" },
    el("div", { className: "label" }, label),
    el("div", { className: "value" }, value),
    el("div", { className: "note" }, note),
  );
}

function renderTiles() {
  const working = data.models.filter((m) => m.summary?.successes);
  const top = (value) =>
    working.filter((m) => value(m) != null).sort((a, b) => value(b) - value(a))[0];
  const fastest = top((m) => m.summary.tps);
  const smartest = top((m) => m.intelligence.score);
  $("tiles").replaceChildren(
    tile("Models answering", `${working.length} of ${data.models.length}`, "In their latest test"),
    tile("Fastest", fastest?.id ?? "–", fastest ? `${number(fastest.summary.tps)} tokens/s` : "No result yet"),
    tile("Smartest", smartest?.id ?? "–", smartest ? `Intelligence score ${Math.round(smartest.intelligence.score)}` : "No scores matched"),
  );
}

function renderBanner() {
  let text = null;
  if (fetchError) text = `Update unavailable: ${fetchError}. ${data ? "Showing the last data received." : ""}`;
  else if (data.collector_error) {
    const { error, http_status } = data.collector_error;
    text = `Last sweep failed: ${errorText(error)}${http_status ? ` (HTTP ${http_status})` : ""}. Results below may be out of date.`;
  } else if (data.phase === "idle" && !data.models.length) {
    text = data.hidden_models ? "No models are selected for testing." : "The gateway returned no models.";
  }
  $("banner").hidden = !text;
  $("banner").textContent = text ?? "";
}

function renderState() {
  if (!data) return;
  const { phase, progress, next_run_at } = data;
  let text = "Starting…";
  if (phase === "testing") text = `Testing ${progress.done} of ${progress.total}`;
  else if (phase === "discovering") text = "Looking for models…";
  else if (next_run_at) {
    const left = Math.max(0, Math.round(next_run_at - serverNow()));
    text = `Next sweep in ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  }
  $("state").textContent = text;
}

function render() {
  renderBanner();
  if (!data) return;
  renderState();
  renderTiles();
  renderRows();
  const { config } = data;
  $("footer").replaceChildren(
    `Each model gets ${config.runs === 1 ? "one request" : `${config.runs} requests`} per sweep: “${config.prompt}” ` +
    "Tokens/s is the output tokens reported by the server, including reasoning, divided by total time. " +
    (config.runs === 1 ? "Values are single measurements, not averages." : "Values are averages of the successful runs.") + " Intelligence: ",
    el("a", { href: "https://epoch.ai/eci" }, "Epoch Capabilities Index, Epoch AI"),
    " (CC BY 4.0).",
  );
}

async function poll() {
  try {
    data = await getJSON("api/status");
    clockOffset = data.now - Date.now() / 1000;
    fetchError = null;
  } catch (error) {
    fetchError = error.message;
  }
  render();
  const idle = data && !fetchError && data.next_run_at && data.next_run_at - serverNow() > 1;
  setTimeout(poll, fetchError ? 5000 : idle ? Math.min(15, data.next_run_at - serverNow() + 1) * 1000 : 1500);
}

addEventListener("scroll", hideHelp, true);
addEventListener("pointerdown", (event) => !event.target.closest(".info") && hideHelp());
addEventListener("keydown", (event) => event.key === "Escape" && hideHelp());
renderHead();
setInterval(renderState, 1000);
poll();
