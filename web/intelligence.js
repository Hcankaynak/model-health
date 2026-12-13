import { $, el, getJSON } from "./common.js";

const ORDERS = {
  score: (a, b) => a.rank - b.rank,
  released: (a, b) => (b.released ?? "").localeCompare(a.released ?? "") || a.rank - b.rank,
  name: (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base", numeric: true }),
};
let models = [];

const day = (iso) => (iso ? new Date(`${iso}T12:00`).toLocaleDateString([], { dateStyle: "medium" }) : "–");
const whole = (value) => (value == null ? "–" : String(Math.round(value)));

function render() {
  // "qwen3 30b" finds "Qwen3-30B-A3B": every word must appear, ignoring punctuation.
  const plain = (text) => text.toLowerCase().replace(/[^\p{L}\p{N}.]+/gu, " ");
  const words = plain($("search").value).split(" ").filter(Boolean);
  const shown = models
    .filter((m) => words.every((word) => plain(`${m.name} ${m.organization ?? ""}`).includes(word)))
    .filter((m) => !$("weights").value || m.weights === $("weights").value)
    .filter((m) => !$("ours").checked || m.tested_as.length)
    .sort(ORDERS[$("order").value]);
  $("count").textContent = `${shown.length} of ${models.length} models`;
  $("rows").replaceChildren(
    ...shown.map((m) =>
      el("tr", {},
        el("td", { className: "num" }, String(m.rank)),
        el("td", {}, m.name, m.tested_as.length ? el("span", { className: "note" }, `Tested here as ${m.tested_as.join(", ")}`) : null),
        el("td", { className: "wrap" }, m.organization ?? "–"),
        el("td", { className: "num" }, whole(m.score)),
        el("td", { className: "num" }, m.low == null || m.high == null ? "–" : `${whole(m.low)}–${whole(m.high)}`),
        el("td", {}, day(m.released)),
        el("td", {}, m.weights?.replace(" weights", "") ?? "–"))),
  );
  if (!shown.length) {
    $("rows").append(el("tr", {}, el("td", { colSpan: 7, className: "muted" }, "No models match these filters.")));
  }
}

for (const id of ["search", "weights", "order", "ours"]) $(id).oninput = render;

try {
  const data = await getJSON("api/scores");
  models = data.models;
  $("footer").replaceChildren(
    "Source: ",
    el("a", { href: "https://epoch.ai/eci" }, "Epoch Capabilities Index, Epoch AI"),
    ", licensed ",
    el("a", { href: "https://creativecommons.org/licenses/by/4.0/" }, "CC BY 4.0"),
    `. Downloaded ${day(data.downloaded)}. The likely range is Epoch AI's 90% interval, so models whose ranges overlap may be equally capable.`,
  );
  render();
} catch (error) {
  $("banner").textContent = `The scores could not be loaded: ${error.message}. Refresh the page to try again.`;
  $("banner").hidden = false;
}
