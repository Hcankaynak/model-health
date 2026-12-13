import { $, el } from "./common.js";

// Kept only until the browser tab closes.
const STORE = "model-health.admin";
const PROBLEMS = {
  access_denied: "the gateway rejected the API key",
  timeout: "the gateway did not answer in time",
  network_or_config_error: "the gateway cannot be reached",
  protocol_error: "the gateway sent an unexpected answer",
};

let password = sessionStorage.getItem(STORE) ?? "";
let names = new Set();
let rows = []; // { model, box, input }

function say(text, bad = false) {
  $("banner").textContent = text ?? "";
  $("banner").hidden = !text;
  $("banner").classList.toggle("ok", !bad);
  if (text) $("banner").scrollIntoView({ block: "nearest" });
}

async function api(method, path = "", body) {
  let response;
  try {
    response = await fetch(`api/admin${path}`, {
      method,
      headers: {
        Authorization: `Bearer ${encodeURIComponent(password)}`,
        ...(body && { "Content-Type": "application/json" }),
      },
      body: body && JSON.stringify(body),
      signal: AbortSignal.timeout(45000),
    });
  } catch {
    throw new Error("The Model Health server cannot be reached.");
  }
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  if (response.status === 401) signOut();
  if (response.status === 422) throw new Error("That value is not valid. An API key cannot contain spaces or special letters.");
  throw new Error(data.detail ?? `Server answered HTTP ${response.status}`);
}

// Runs an action with its button disabled and shows any error.
async function run(button, action) {
  button.disabled = true;
  say(null);
  try {
    await action();
  } catch (error) {
    say(error.message, true);
  }
  button.disabled = false;
  updateCount();
}

function signOut() {
  password = "";
  sessionStorage.removeItem(STORE);
  $("admin").hidden = $("logout").hidden = true;
  $("login").hidden = false;
}

function showOverview({ base_url, key, scores }) {
  const ending = key.ending ? ` ending in ${key.ending}` : "";
  $("key-state").textContent = {
    admin: `Using the key saved here${ending}.`,
    env: `Using the key from .env${ending}.`,
  }[key.source] ?? "No API key is set.";
  $("gateway").textContent = `Gateway: ${base_url}`;
  $("forget").hidden = key.source !== "admin";

  names = new Set(scores.names);
  $("names").replaceChildren(...scores.names.map((name) => el("option", { value: name })));
  const date = scores.updated_at ? new Date(scores.updated_at * 1000) : new Date(`${scores.bundled_date}T12:00`);
  $("scores-state").replaceChildren(
    `${scores.names.length} models, downloaded ${date.toLocaleDateString([], { dateStyle: "medium" })}. Source: `,
    el("a", { href: "https://epoch.ai/eci" }, "Epoch Capabilities Index, Epoch AI"),
    " (CC BY 4.0). For comparison, Claude 3.5 Sonnet is 130 and GPT-5 is 150.",
  );
}

const changed = ({ model, box, input }) =>
  box.checked !== model.sweep || input.value.trim() !== (model.reference ?? "");

function updateCount() {
  const on = rows.filter((r) => r.box.checked).length;
  $("count").textContent = rows.length ? `${on} of ${rows.length} models selected` : "";
  $("save").disabled = !rows.some(changed);
}

function modelRow(model) {
  const box = el("input", { type: "checkbox", checked: model.sweep, onchange: updateCount });
  box.setAttribute("aria-label", `Sweep ${model.id}`);
  const { automatic } = model;
  const input = el("input", {
    value: model.reference ?? "",
    placeholder: automatic.name ? `Automatic: ${automatic.name}` : "No match. Type to choose",
    oninput: updateCount,
  });
  input.setAttribute("list", "names");
  input.setAttribute("aria-label", `Score reference for ${model.id}`);
  const score = model.reference ? model.reference_score : automatic.score;
  return {
    model, box, input,
    node: el("tr", {},
      el("td", {}, box),
      el("td", {}, model.id, model.automatic_skip && el("span", { className: "note" }, model.automatic_skip)),
      el("td", {}, input),
      el("td", { className: "num" }, score == null ? "–" : String(Math.round(score)))),
  };
}

async function fetchModels() {
  let models;
  try {
    models = await api("GET", "/models");
  } catch (error) {
    throw new Error(error.message in PROBLEMS ? `Could not fetch models: ${PROBLEMS[error.message]}.` : error.message);
  }
  rows = models.map(modelRow);
  $("models").replaceChildren(...rows.map((r) => r.node));
  updateCount();
}

async function open() {
  showOverview(await api("GET"));
  sessionStorage.setItem(STORE, password);
  $("login").hidden = true;
  $("admin").hidden = $("logout").hidden = false;
  await fetchModels();
}

$("login").onsubmit = (event) => {
  event.preventDefault();
  password = $("password").value;
  $("password").value = "";
  run(event.submitter ?? $("login").querySelector("button"), open);
};
$("logout").onclick = () => {
  signOut();
  say(null);
};

$("key-form").onsubmit = (event) => {
  event.preventDefault();
  run(event.submitter ?? $("key-form").querySelector("button"), async () => {
    const result = await api("PUT", "/key", { api_key: $("key").value.trim() });
    $("key").value = "";
    showOverview(result);
    if (result.warning) {
      say(`Key saved, but it could not be checked: ${PROBLEMS[result.warning] ?? result.warning}.`, true);
      return;
    }
    await fetchModels();
    say("Key accepted by the gateway and saved. A new sweep is starting.");
  });
};
$("forget").onclick = () => {
  if (!confirm("Remove the saved key? The key from .env is used instead, if there is one.")) return;
  run($("forget"), async () => {
    showOverview(await api("DELETE", "/key"));
    say("Saved key removed.");
  });
};

$("fetch").onclick = () => {
  if (rows.some(changed) && !confirm("Discard your unsaved changes?")) return;
  run($("fetch"), fetchModels);
};
for (const [id, checked] of [["all", true], ["none", false]]) {
  $(id).onclick = () => {
    for (const { box } of rows) box.checked = checked;
    updateCount();
  };
}

$("save").onclick = () =>
  run($("save"), async () => {
    const edits = rows.filter(changed);
    const wrong = edits.find((r) => r.input.value.trim() && !names.has(r.input.value.trim()));
    if (wrong) {
      wrong.input.focus();
      throw new Error(`“${wrong.input.value}” is not in the score list. Pick a name from the suggestions or leave it empty.`);
    }
    const selection = edits.some((r) => r.box.checked !== r.model.sweep);
    await api("PUT", "/models", {
      sweep: Object.fromEntries(edits.map((r) => [r.model.id, r.box.checked])),
      references: Object.fromEntries(edits.map((r) => [r.model.id, r.input.value.trim() || null])),
    });
    await fetchModels();
    say(selection ? "Saved. A new sweep is starting." : "Saved.");
  });

$("update").onclick = () =>
  run($("update"), async () => {
    showOverview(await api("POST", "/scores"));
    if (!rows.some(changed)) await fetchModels();
    say("Scores updated.");
  });

if (password) open().catch((error) => say(error.message, true));
else signOut();
