const $ = (selector) => document.querySelector(selector);
const activeStatuses = new Set(["queued", "pending", "running", "retry_wait"]);
const kinds = new Map([
  ["normalize", "Normalize text"], ["word_count", "Count words"],
  ["combine", "Combine outputs"], ["agent", "Model call"],
  ["json_extract", "Extract JSON"], ["validate", "Validate output"],
]);
const policies = {
  cheapest: "Lowest cost", strongest: "Highest capability",
  rules: "Rule-based", adaptive: "Adaptive (LinUCB)",
};
const defaultModels = ["mock-small", "mock-large"];
const validViews = ["studio", "runs", "benchmarks"];
const storageName = "agentos-api-key";
const storageMode = "agentos-credential-mode";
const state = {
  projectId: "", projects: [], workflows: [], agents: [], models: [],
  workflowId: "", draft: null, dirty: false, selectedStep: -1,
  view: "studio", runId: "", runs: [], runBusy: false,
  projectGeneration: 0, studioBusy: false,
};

function el(tag, classes = "", content) {
  const node = document.createElement(tag);
  if (classes) node.className = classes;
  if (content !== undefined) node.textContent = String(content);
  return node;
}

function setText(selector, value) {
  $(selector).textContent = value;
}

function makeButton(label, variant = "quiet") {
  const button = el("button", "button " + variant, label);
  button.type = "button";
  return button;
}

function option(value, text) {
  const node = el("option", "", text);
  node.value = value;
  return node;
}

function apiError(data, status) {
  if (Array.isArray(data?.detail)) {
    return data.detail.map((item) => [item.loc?.slice(1).join("."), item.msg].filter(Boolean).join(" ")).join("; ");
  }
  if (typeof data?.detail === "string") return data.detail;
  if (status === 401 || status === 403) return "Access denied. Check the key in API access.";
  return "Request failed (" + status + ").";
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json" };
  const key = sessionStorage.getItem(storageName);
  if (key) headers.Authorization = "Bearer " + key;
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch("/api/v1" + path, {
    method: options.method || "GET",
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    headers,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(apiError(data, response.status));
  return data;
}

function asList(data, key) {
  if (Array.isArray(data)) return data;
  if (Array.isArray(data?.[key])) return data[key];
  if (Array.isArray(data?.items)) return data.items;
  return [];
}

function routeProject(suffix, id = state.projectId) {
  return "/projects/" + encodeURIComponent(id) + suffix;
}

function routeRun(id, suffix = "") {
  return "/runs/" + encodeURIComponent(id) + suffix;
}

function showNotice(message, type = "") {
  const notice = $("#notice");
  notice.textContent = message;
  notice.hidden = !message;
  notice.classList.toggle("error", type === "error");
}

function reportError(error) {
  showNotice(error instanceof Error ? error.message : String(error), "error");
}

function actionButton(button, handler) {
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await handler();
    } catch (error) {
      reportError(error);
    } finally {
      if (button.isConnected) button.disabled = false;
    }
  });
}

function getId(record, key = "id") {
  return String(record?.[key] ?? record?.id ?? "");
}

function humanize(value) {
  return String(value ?? "").replaceAll("_", " ").replaceAll("-", " ");
}

function displayTime(value) {
  if (value == null || value === "") return "";
  const millis = typeof value === "number" && value < 1e11 ? value * 1000 : value;
  const candidate = new Date(millis);
  return Number.isNaN(candidate.getTime()) ? String(value) : candidate.toLocaleString();
}

function costLabel(value) {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  return new Intl.NumberFormat("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 6,
  }).format(Number(value) / 1_000_000);
}

function durationLabel(ms) {
  if (ms == null || !Number.isFinite(Number(ms))) return "—";
  return Number(ms) < 1000 ? Math.round(ms) + " ms" : (Number(ms) / 1000).toFixed(2) + " s";
}

function statusBadge(status) {
  const node = el("span", "status", humanize(status || "unknown"));
  if (/^[a-z_]+$/.test(status ?? "")) node.classList.add(status);
  return node;
}

function demoDraft() {
  return {
    name: "Text analysis",
    steps: [
      { id: "clean", kind: "normalize", depends_on: [] },
      { id: "count", kind: "word_count", depends_on: [] },
      { id: "report", kind: "combine", depends_on: ["clean", "count"] },
    ],
  };
}

function defaultStep(id) {
  return { id, kind: "normalize", depends_on: [] };
}

function getModelIds() {
  const ids = state.models.map((model) => typeof model === "string" ? model : getId(model, "model_id")).filter(Boolean);
  return ids.length ? ids : defaultModels;
}

function projectOption(project) {
  return option(getId(project, "project_id"), project.name ?? getId(project, "project_id"));
}

async function loadProjects(preferredId = state.projectId) {
  const generation = ++state.projectGeneration;
  const projects = asList(await api("/projects"), "projects");
  if (generation !== state.projectGeneration) return;
  state.projects = projects;
  const selected = projects.find((project) => getId(project, "project_id") === preferredId) ?? projects[0];
  state.projectId = getId(selected, "project_id");
  const projectSelect = $("#project-select");
  projectSelect.replaceChildren(...projects.map(projectOption));
  if (projects.length) projectSelect.value = state.projectId;
  else projectSelect.append(option("", "No projects"));
  projectSelect.disabled = !projects.length;
  await loadProject(generation);
}

async function loadProject(generation = ++state.projectGeneration) {
  state.runs = [];
  state.runId = "";
  state.workflowId = "";
  state.workflows = [];
  state.agents = [];
  state.models = [];
  state.draft = demoDraft();
  state.dirty = false;
  state.selectedStep = -1;
  renderStudio();
  renderRuns();
  lastRunDetail = "";
  $("#run-detail").replaceChildren(el("p", "empty", "Select a run to inspect its execution."));
  if (!state.projectId) return;
  const projectId = state.projectId;
  const results = await Promise.allSettled([
    api(routeProject("/workflows", projectId)),
    api(routeProject("/agents", projectId)),
    api("/models"),
  ]);
  if (generation !== state.projectGeneration) return;
  const [workflowResult, agentResult, modelResult] = results;
  if (workflowResult.status === "fulfilled") {
    state.workflows = asList(workflowResult.value, "workflows");
  } else {
    reportError(workflowResult.reason);
  }
  if (agentResult.status === "fulfilled") state.agents = asList(agentResult.value, "agents");
  if (modelResult.status === "fulfilled") state.models = asList(modelResult.value, "models");
  const selected = state.workflows.find((workflow) => workflow.steps?.length) ?? state.workflows[0];
  openWorkflow(getId(selected, "workflow_id"));
  if (state.view === "runs") await refreshRuns();
}

function canEditProject() {
  const project = state.projects.find((entry) => getId(entry, "project_id") === state.projectId);
  return Boolean(project && project.role !== "viewer");
}

function openWorkflow(id) {
  const workflow = state.workflows.find((item) => getId(item, "workflow_id") === id);
  state.workflowId = id;
  state.draft = workflow ? structuredClone({ name: workflow.name, steps: workflow.steps ?? [] }) : demoDraft();
  state.dirty = !workflow;
  state.selectedStep = -1;
  renderStudio();
}

function startNewWorkflow() {
  state.workflowId = "";
  state.draft = { name: "", steps: [defaultStep("task-1")] };
  state.dirty = true;
  state.selectedStep = 0;
  renderStudio();
  $("#workflow-name").focus();
}

function renderStudio() {
  const workflowSelect = $("#workflow-select");
  workflowSelect.replaceChildren(option("", "Unsaved workflow"));
  for (const workflow of state.workflows) {
    const version = workflow.version ? " · v" + workflow.version : "";
    workflowSelect.append(option(getId(workflow, "workflow_id"), workflow.name + version));
  }
  workflowSelect.value = state.workflowId;
  $("#workflow-name").value = state.draft?.name ?? "";
  $("#new-agent").disabled = !canEditProject();
  $("#new-workflow").disabled = !canEditProject();
  $("#workflow-name").readOnly = !canEditProject();
  renderSteps();
  updateStudioControls();
}

function updateStudioControls() {
  const count = state.draft?.steps.length ?? 0;
  const version = state.workflows.find((workflow) => getId(workflow, "workflow_id") === state.workflowId)?.version;
  setText("#graph-summary", count ? count + (count === 1 ? " task" : " tasks") + (version ? " · Version " + version : "") : "No tasks");
  $("#add-step").disabled = !canEditProject() || count >= 32;
  $("#save-workflow").disabled = !canEditProject() || !count || state.studioBusy;
  $("#save-workflow").textContent = state.workflowId ? "Save new version" : "Save workflow";
  $("#launch-run").disabled = !canEditProject() || !state.workflowId || state.dirty || state.studioBusy;
  setText("#workflow-state", state.dirty ? "Unsaved changes" : version ? "Version " + version : "");
  let launchMessage = "";
  if (!state.projectId) launchMessage = "Create a project to get started.";
  else if (!canEditProject()) launchMessage = "Your project role allows viewing runs.";
  else if (state.dirty || !state.workflowId) launchMessage = "Save the workflow to run this version.";
  setText("#launch-state", launchMessage);
  renderGraph();
}

function splitList(value) {
  return Array.from(new Set(value.split(",").map((item) => item.trim()).filter(Boolean)));
}

function labeled(label, input) {
  const wrapper = el("label");
  wrapper.append(el("span", "", label), input);
  return wrapper;
}

function textInput(value, placeholder = "") {
  const input = el("input");
  input.value = value ?? "";
  input.placeholder = placeholder;
  return input;
}

function numericField(value, min, max) {
  const input = textInput(value);
  input.type = "number";
  input.min = min;
  input.max = max;
  return input;
}

function addStepField(control, step, field, parse = (value) => value) {
  control.addEventListener("input", () => {
    step[field] = parse(control.value);
    state.dirty = true;
    updateStudioControls();
  });
  return control;
}

function renderSteps() {
  const editor = $("#step-editor");
  editor.replaceChildren();
  for (const [index, step] of (state.draft?.steps ?? []).entries()) {
    const card = el("details", "step-card");
    card.dataset.stepIndex = index;
    card.open = state.selectedStep === index || state.draft.steps.length === 1;
    const title = el("span", "step-title", step.id || "Unnamed task");
    const summary = el("summary");
    summary.append(title, el("span", "step-kind", kinds.get(step.kind) ?? step.kind));
    const content = el("div", "step-card-content");
    const fieldRow = el("div", "step-controls");
    const id = addStepField(textInput(step.id), step, "id", (value) => value.trim());
    id.required = true;
    id.maxLength = 50;
    id.pattern = "[a-zA-Z][a-zA-Z0-9_\\-]*";
    id.addEventListener("input", () => {
      title.textContent = step.id || "Unnamed task";
    });
    const kind = el("select");
    kind.append(...Array.from(kinds, ([key, description]) => option(key, description)));
    kind.value = step.kind;
    kind.addEventListener("change", () => {
      step.kind = kind.value;
      state.dirty = true;
      state.selectedStep = index;
      renderSteps();
      updateStudioControls();
      $("#step-editor [data-step-index='" + index + "'] select")?.focus();
    });
    fieldRow.append(labeled("Task ID", id), labeled("Task type", kind));
    const deps = addStepField(textInput(step.depends_on?.join(", "), "e.g. clean, count"), step, "depends_on", splitList);
    content.append(fieldRow, labeled("Dependency IDs (comma-separated)", deps));

    if (step.kind === "agent") content.append(modelConfig(step));
    if (step.kind === "validate") content.append(validateConfig(step));

    const remove = makeButton("Remove task", "danger");
    remove.addEventListener("click", () => {
      state.draft.steps.splice(index, 1);
      for (const other of state.draft.steps) {
        other.depends_on = other.depends_on?.filter((dependency) => dependency !== step.id) ?? [];
      }
      state.dirty = true;
      state.selectedStep = -1;
      renderSteps();
      updateStudioControls();
      $("#add-step").focus();
    });
    content.append(remove);
    for (const control of content.querySelectorAll("input, textarea, button, select")) {
      control.disabled = !canEditProject();
    }
    card.append(summary, content);
    editor.append(card);
  }
  if (!editor.children.length) editor.append(el("p", "muted", "Add a task to define the workflow."));
}

function validateConfig(step) {
  const target = textInput(step.expected, "Optional reference output");
  target.maxLength = 4_000;
  return labeled("Expected value", addStepField(target, step, "expected"));
}

function modelConfig(step) {
  const settings = el("div", "step-model-config");
  const agent = el("select");
  agent.append(option("", "Configure task directly"));
  for (const item of state.agents) agent.append(option(getId(item, "agent_id"), item.name));
  agent.value = step.agent_id ?? "";
  if (step.agent_id && !agent.value) {
    agent.append(option(step.agent_id, step.agent_id));
    agent.value = step.agent_id;
  }
  settings.append(labeled("Agent", addStepField(agent, step, "agent_id")));
  const prompt = el("textarea");
  prompt.rows = 3;
  prompt.maxLength = 8_000;
  prompt.value = step.prompt ?? "";
  prompt.placeholder = "Describe what the model should do";
  settings.append(labeled("Prompt", addStepField(prompt, step, "prompt")));
  const models = el("select");
  models.multiple = true;
  models.size = Math.min(4, Math.max(2, getModelIds().length));
  const selectedModels = step.models ?? [];
  for (const id of new Set([...getModelIds(), ...selectedModels])) {
    const entry = option(id, id);
    entry.selected = selectedModels.includes(id);
    models.append(entry);
  }
  models.addEventListener("change", () => {
    step.models = Array.from(models.selectedOptions, (entry) => entry.value);
    state.dirty = true;
    updateStudioControls();
  });
  settings.append(labeled("Allowed models", models));
  const limits = el("div", "step-controls");
  const numericFields = [
    ["Timeout (s)", "timeout_seconds", 0.01, 300, 0.01],
    ["Retries", "retries", 0, 5, 1],
    ["Max output tokens", "max_output_tokens", 1, 4096, 1],
    ["Complexity", "complexity", 0, 1, 0.01],
    ["Target quality", "quality", 0, 1, 0.01],
  ];
  for (const [label, field, min, max, stepSize] of numericFields) {
    const input = numericField(step[field] ?? "", min, max);
    input.step = stepSize;
    limits.append(labeled(label, addStepField(input, step, field, (value) => value ? Number(value) : undefined)));
  }
  settings.append(limits);
  return settings;
}

function workflowPayload() {
  return {
    name: $("#workflow-name").value.trim(),
    steps: state.draft.steps.map((step) => {
      const fields = {
        id: step.id, kind: step.kind, depends_on: step.depends_on ?? [],
      };
      if (step.kind === "agent") {
        if (step.agent_id) fields.agent_id = step.agent_id;
        if (step.prompt) fields.prompt = step.prompt;
        if (step.models?.length) fields.models = step.models;
      }
      for (const field of ["timeout_seconds", "retries", "max_output_tokens", "complexity", "quality"]) {
        if (step[field] !== undefined && step[field] !== null) fields[field] = step[field];
      }
      if (step.kind === "validate" && step.expected !== undefined && step.expected !== "") fields.expected = step.expected;
      return fields;
    }),
  };
}

function renderGraph() {
  graphObserver?.disconnect();
  const graph = $("#graph");
  const steps = state.draft?.steps ?? [];
  graph.replaceChildren();
  if (!steps.length) {
    graph.append(el("p", "empty", "Tasks appear here as you add them."));
    return;
  }

  const indexById = new Map(steps.map((step, index) => [step.id, index]));
  const levels = new Map();
  const columns = new Map();
  function level(index, path = new Set()) {
    if (levels.has(index)) return levels.get(index);
    if (path.has(index)) return 0;
    const nextPath = new Set([...path, index]);
    const upstream = (steps[index].depends_on ?? []).map((id) => indexById.get(id));
    const result = upstream.reduce((highest, dependency) => {
      return dependency === undefined ? highest : Math.max(highest, level(dependency, nextPath) + 1);
    }, 0);
    levels.set(index, result);
    return result;
  }

  const surface = el("div", "graph-surface");
  const canvas = el("canvas", "graph-lines");
  canvas.setAttribute("aria-hidden", "true");
  surface.append(canvas);
  for (const [index] of steps.entries()) {
    const band = level(index);
    if (!columns.has(band)) columns.set(band, []);
    columns.get(band).push(index);
  }

  const nodes = new Map();
  for (const band of Array.from(columns.keys()).sort((a, b) => a - b)) {
    const column = el("div", "graph-column");
    for (const index of columns.get(band)) {
      const step = steps[index];
      const node = el("button", "graph-node");
      node.type = "button";
      node.setAttribute("aria-label", (step.id || "Unnamed task") + ", " + (kinds.get(step.kind) ?? step.kind));
      node.classList.toggle("selected", state.selectedStep === index);
      node.append(
        el("span", "node-id", step.id || "Unnamed task"),
        el("span", "node-kind", kinds.get(step.kind) ?? step.kind),
      );
      node.addEventListener("click", () => {
        state.selectedStep = index;
        for (const [key, sibling] of nodes) sibling.classList.toggle("selected", key === index);
        const card = $("#step-editor [data-step-index='" + index + "']");
        if (card) {
          card.open = true;
          card.scrollIntoView({ block: "nearest" });
          card.querySelector("input")?.focus({ preventScroll: true });
        }
      });
      column.append(node);
      nodes.set(index, node);
    }
    surface.append(column);
  }
  graph.append(surface);

  function draw() {
    if (!surface.isConnected || !surface.offsetWidth) return;
    const width = surface.offsetWidth;
    const height = surface.offsetHeight;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    canvas.style.width = width + "px";
    canvas.style.height = height + "px";
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.scale(scale, scale);
    ctx.strokeStyle = "#7c8d9f";
    ctx.fillStyle = "#7c8d9f";
    ctx.lineWidth = 1.3;
    const origin = surface.getBoundingClientRect();

    for (const [index, step] of steps.entries()) {
      const target = nodes.get(index).getBoundingClientRect();
      for (const dependency of (step.depends_on ?? [])) {
        const dependencyIndex = indexById.get(dependency);
        const source = nodes.get(dependencyIndex)?.getBoundingClientRect();
        if (!source || dependencyIndex === index) continue;
        const x1 = source.right - origin.left;
        const x2 = target.left - origin.left - 1;
        const y1 = source.top + source.height / 2 - origin.top;
        const y2 = target.top + target.height / 2 - origin.top;
        const bend = Math.max((x2 - x1) / 2, 14);
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.bezierCurveTo(x1 + bend, y1, x2 - bend, y2, x2, y2);
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(x2, y2);
        ctx.lineTo(x2 - 6, y2 - 3);
        ctx.lineTo(x2 - 6, y2 + 3);
        ctx.closePath();
        ctx.fill();
      }
    }
  }

  graphObserver = new ResizeObserver(draw);
  graphObserver.observe(surface);
  requestAnimationFrame(draw);
}

let graphObserver;
let lastRunList = "";
let lastRunDetail = "";

function renderRuns() {
  const list = $("#run-list");
  const listKey = JSON.stringify([state.projectId, state.runId, state.runs]);
  if (listKey === lastRunList) return;
  lastRunList = listKey;
  list.replaceChildren();
  if (!state.runs.length) {
    list.append(el("p", "empty", state.projectId ? "Launch a workflow to see its runs here." : "Create a project to get started."));
    return;
  }
  for (const run of state.runs) {
    const id = getId(run, "run_id");
    const button = el("button", "run-select");
    const label = el("span", "run-row");
    const labelId = run.workflow_name ?? run.workflow?.name ?? id.slice(0, 12);
    label.append(el("strong", "mono", labelId), statusBadge(run.status));
    button.type = "button";
    button.setAttribute("aria-pressed", String(id === state.runId));
    button.setAttribute("aria-label", "Inspect run " + id);
    button.append(label);
    const time = displayTime(run.created_at ?? run.created ?? run.started_at);
    if (time) button.append(el("time", "", time));
    button.addEventListener("click", () => selectRun(id));
    list.append(button);
  }
}

function makeMetrics(run) {
  const metrics = el("dl", "run-metrics");
  const tasks = run.steps?.length ?? run.tasks?.length;
  const values = [
    ["Spent", costLabel(run.spent_micros ?? run.cost_micros)],
    ["Budget", costLabel(run.budget_micros)],
    ["Tasks", tasks == null ? "—" : tasks],
  ];
  for (const [label, value] of values) {
    const metric = el("div");
    metric.append(el("dt", "", label), el("dd", "", value));
    metrics.append(metric);
  }
  return metrics;
}

function makeTable(columns, rows) {
  const wrapper = el("div", "data-scroll");
  const table = el("table", "data-table");
  const thead = el("thead");
  const title = el("tr");
  for (const name of columns) {
    const head = el("th", "", name);
    head.scope = "col";
    title.append(head);
  }
  thead.append(title);
  const tbody = el("tbody");
  for (const row of rows) {
    const entry = el("tr");
    for (const value of row) {
      const cell = el("td");
      if (value instanceof Node) cell.append(value);
      else cell.textContent = String(value ?? "—");
      entry.append(cell);
    }
    tbody.append(entry);
  }
  table.append(thead, tbody);
  wrapper.append(table);
  return wrapper;
}

function jsonPanel(data) {
  return el("pre", "", JSON.stringify(data, null, 2));
}

function stepDuration(step) {
  if (step.duration_ms != null) return durationLabel(step.duration_ms);
  if (step.latency_ms != null) return durationLabel(step.latency_ms);
  const attempt = step.attempt_history?.at(-1) ?? step;
  if (typeof attempt.started_at !== "number" || typeof attempt.finished_at !== "number") return "—";
  const delta = attempt.finished_at - attempt.started_at;
  return durationLabel(attempt.started_at < 1e11 ? delta * 1000 : delta);
}

function makeSteps(run) {
  const steps = run.steps ?? run.tasks ?? [];
  if (!steps.length) return el("p", "muted", "No tasks recorded yet.");
  const rows = steps.map((step) => {
    const name = el("div");
    name.append(el("span", "mono", step.task_id ?? step.step_id ?? step.id ?? step.name ?? "Task"));
    const calls = step.model_calls ?? [];
    const history = step.attempt_history ?? [];
    const lastCall = calls.at(-1);
    const details = [step.model_id ?? step.model ?? lastCall?.model_id, step.error?.message ?? step.error].filter(Boolean);
    if (details.length) name.append(el("p", "muted", details.join(" · ")));
    if (history.length || calls.length) {
      const trace = el("details", "step-trace");
      trace.append(el("summary", "", "Attempt details"));
      if (history.length) trace.append(jsonPanel(history));
      if (calls.length) trace.append(jsonPanel({ model_calls: calls }));
      name.append(trace);
    }
    const attempts = step.attempt ?? (Array.isArray(step.attempts) ? step.attempts.length : step.attempts) ?? step.attempt_count;
    return [name, statusBadge(step.status), attempts, stepDuration(step)];
  });
  return makeTable(["Task", "Status", "Attempts", "Duration"], rows);
}

function makeEventLog(events) {
  if (!events.length) return el("p", "muted", "No events recorded yet.");
  const list = el("ol", "event-log");
  for (const event of events) {
    const item = el("li");
    const heading = el("div", "run-row");
    heading.append(el("strong", "", humanize(event.type ?? event.event ?? "Event")));
    if (event.task_id) heading.append(el("span", "mono", event.task_id));
    const time = displayTime(event.at ?? event.created_at ?? event.timestamp);
    if (time) heading.append(el("time", "event-time", time));
    item.append(heading);
    if (event.data && Object.keys(event.data).length) {
      const detail = el("details");
      detail.append(el("summary", "", "Details"), jsonPanel(event.data));
      item.append(detail);
    }
    list.append(item);
  }
  return list;
}

async function refreshRuns(options = {}) {
  if (!state.projectId || state.runBusy) return;
  const projectId = state.projectId;
  state.runBusy = true;
  try {
    const runs = asList(await api(routeProject("/runs", projectId)), "runs");
    if (projectId !== state.projectId) return;
    state.runs = runs;
    if (!state.runId && runs.length) state.runId = getId(runs[0], "run_id");
    renderRuns();
    if (state.runId) await refreshRunDetail(state.runId);
    else {
      lastRunDetail = "";
      $("#run-detail").replaceChildren(el("p", "empty", "Select a run to inspect its execution."));
    }
  } catch (error) {
    if (!options.silent) reportError(error);
  } finally {
    state.runBusy = false;
  }
}

async function selectRun(id) {
  state.runId = id;
  lastRunDetail = "";
  renderRuns();
  $("#run-detail").replaceChildren(el("p", "empty", "Loading run…"));
  try {
    await refreshRunDetail(id);
  } catch (error) {
    if (state.runId === id) reportError(error);
  }
}

async function refreshRunDetail(id) {
  const [run, eventData] = await Promise.all([
    api(routeRun(id)), api(routeRun(id, "/events")),
  ]);
  if (state.runId !== id) return;
  const events = asList(eventData, "events");
  const key = JSON.stringify([id, run, events]);
  if (key === lastRunDetail) return;
  lastRunDetail = key;
  const expanded = new Set(
    Array.from($("#run-detail").querySelectorAll("li details"), (item, index) => item.open ? index : null).filter(Number.isInteger),
  );
  const header = el("div", "panel-header");
  const heading = el("div");
  heading.append(el("h2", "", "Run details"), el("p", "panel-note mono", id));
  const actions = el("div", "button-group");
  const editable = canEditProject();
  if (editable && activeStatuses.has(run.status)) {
    const cancel = makeButton("Cancel run", "danger");
    actionButton(cancel, async () => {
      await api(routeRun(id, "/cancel"), { method: "POST" });
      await refreshRuns();
    });
    actions.append(cancel);
  } else if (editable) {
    const replay = makeButton("Replay", "secondary");
    actionButton(replay, async () => {
      const replayed = await api(routeRun(id, "/replay"), { method: "POST" });
      const newId = getId(replayed, "run_id");
      if (newId) await selectRun(newId);
      await refreshRuns();
    });
    actions.append(replay);
  }
  header.append(heading, actions);

  const panel = el("div", "panel-body detail-sections");
  const context = el("div", "run-row");
  context.append(statusBadge(run.status));
  if (run.policy) context.append(el("span", "muted", policies[run.policy] ?? run.policy));
  panel.append(context, makeMetrics(run));
  const steps = el("section");
  steps.append(el("h3", "", "Task execution"), makeSteps(run));
  panel.append(steps);
  if (run.result != null || run.error) {
    const output = el("section");
    output.append(el("h3", "", run.result != null ? "Output" : "Run error"), jsonPanel(run.result ?? run.error));
    panel.append(output);
  }
  const eventSection = el("section");
  eventSection.append(el("h3", "", "Events"), makeEventLog(events));
  panel.append(eventSection);
  $("#run-detail").replaceChildren(header, panel);
  Array.from(eventSection.querySelectorAll("details")).forEach((item, index) => {
    if (expanded.has(index)) item.open = true;
  });
}

async function refreshBenchmarks() {
  const results = $("#benchmark-results");
  try {
    const benchmark = await api("/benchmarks");
    const entries = asList(benchmark, "policies");
    if (!entries.length) {
      results.replaceChildren(el("p", "empty", "No benchmark results are available yet."));
      return;
    }
    const rows = entries.map((entry) => {
      const quality = entry.quality == null ? "—" : new Intl.NumberFormat("en-US", {
        style: "percent", maximumFractionDigits: 1,
      }).format(entry.quality);
      const models = entry.model_counts == null ? "" : Object.entries(entry.model_counts)
        .map(([id, count]) => id + " × " + count).join(", ");
      const label = el("div");
      label.append(el("strong", "", policies[entry.policy] ?? entry.policy));
      if (models) label.append(el("p", "muted", models));
      return [
        label, quality, costLabel(entry.mean_cost_micros),
        durationLabel(entry.p50_latency_ms), durationLabel(entry.p95_latency_ms),
        entry.failures,
      ];
    });
    const body = el("div", "panel-body");
    if (benchmark.synthetic) {
      body.append(el("p", "muted", "These results use a seeded synthetic workload with simulated model cost and latency."));
    }
    if (benchmark.datasets?.test_cases != null) {
      body.append(el("p", "muted", benchmark.datasets.test_cases + " held-out cases per policy"));
    }
    body.append(makeTable(["Policy", "Quality", "Mean cost", "Median latency", "P95 latency", "Failures"], rows));
    results.replaceChildren(body);
  } catch (error) {
    results.replaceChildren(el("p", "empty", error instanceof Error ? error.message : String(error)));
  }
}

function selectView(view = location.hash.slice(1)) {
  if (!validViews.includes(view)) return;
  state.view = view;
  for (const name of validViews) {
    $("#view-" + name).hidden = name !== view;
    const link = $("[data-view='" + name + "']");
    if (name === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (view === "studio") renderGraph();
  if (view === "runs") void refreshRuns();
  if (view === "benchmarks") void refreshBenchmarks();
}

function dialogMessage(dialog, message) {
  const messageNode = dialog.querySelector(".dialog-message");
  messageNode.textContent = message;
  messageNode.hidden = !message;
  messageNode.classList.toggle("error", Boolean(message));
}

function bindDialogSubmit(selector, handler) {
  $(selector).addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const submit = event.submitter ?? form.querySelector("button[type='submit']");
    const dialog = form.closest("dialog");
    dialogMessage(dialog, "");
    submit.disabled = true;
    try {
      await handler(form, submit);
      dialog.close();
      form.reset();
    } catch (error) {
      dialogMessage(dialog, error instanceof Error ? error.message : String(error));
    } finally {
      submit.disabled = false;
    }
  });
}

async function openAccess() {
  const dialog = $("#access-dialog");
  dialogMessage(dialog, "");
  $("#access-key").value = sessionStorage.getItem(storageName) ?? "";
  $("#sign-out").hidden = !sessionStorage.getItem(storageName);
  dialog.showModal();
  try {
    const mode = await api("/auth/mode");
    $("#auth-register").hidden = !mode?.registration;
    $("#auth-form").hidden = mode?.required === false && !mode?.registration;
    if (mode?.required === false) {
      setText("#auth-mode-text", "Authentication is optional on this server.");
    } else {
      setText("#auth-mode-text", "Sign in or apply an existing API key.");
    }
  } catch {
    $("#auth-register").hidden = true;
  }
}

function openAgents() {
  const dialog = $("#agent-dialog");
  dialogMessage(dialog, "");
  const list = $("#agent-list");
  list.replaceChildren(...state.agents.map((agent) => el("li", "", agent.name)));
  list.hidden = !state.agents.length;
  const picker = $("#agent-models");
  picker.replaceChildren(...getModelIds().map((id) => {
    const entry = option(id, id);
    entry.selected = defaultModels.includes(id);
    return entry;
  }));
  dialog.showModal();
}

async function reloadWithCredential(token, mode = "key") {
  const previous = sessionStorage.getItem(storageName);
  sessionStorage.setItem(storageName, token);
  try {
    await loadProjects();
  } catch (error) {
    if (previous) sessionStorage.setItem(storageName, previous);
    else sessionStorage.removeItem(storageName);
    throw error;
  }
  if (token !== previous || mode === "session") sessionStorage.setItem(storageMode, mode);
  showNotice("API credentials updated.");
  if (state.view === "benchmarks") await refreshBenchmarks();
}

async function signOut() {
  let revokeError = false;
  if (sessionStorage.getItem(storageMode) === "session") {
    try {
      await api("/auth/logout", { method: "POST" });
    } catch {
      revokeError = true;
    }
  }
  sessionStorage.removeItem(storageName);
  sessionStorage.removeItem(storageMode);
  state.projectId = "";
  state.projects = [];
  $("#project-select").replaceChildren(option("", "No project selected"));
  $("#project-select").disabled = true;
  $("#benchmark-results").replaceChildren(el("p", "empty", "Refresh to load benchmark results."));
  await loadProject();
  $("#access-dialog").close();
  const mode = await api("/auth/mode").catch(() => null);
  if (mode?.required === false) await loadProjects();
  showNotice(revokeError ? "Signed out in this tab. Session revocation failed." : "Signed out.",
    revokeError ? "error" : "");
}

function initialize() {
  state.draft = demoDraft();
  renderStudio();
  selectView(validViews.includes(location.hash.slice(1)) ? location.hash.slice(1) : "studio");
  window.addEventListener("hashchange", () => selectView());
  window.setInterval(() => {
    if (state.view === "runs" && !document.hidden) void refreshRuns({ silent: true });
  }, 1500);

  $("#project-select").addEventListener("change", (event) => {
    state.projectId = event.currentTarget.value;
    showNotice("");
    void loadProject().catch(reportError);
  });
  $("#new-project").addEventListener("click", () => {
    const dialog = $("#project-dialog");
    dialogMessage(dialog, "");
    dialog.showModal();
  });
  $("#new-agent").addEventListener("click", openAgents);
  $("#new-workflow").addEventListener("click", startNewWorkflow);
  $("#access-button").addEventListener("click", openAccess);
  actionButton($("#sign-out"), signOut);
  $("#workflow-select").addEventListener("change", (event) => openWorkflow(event.currentTarget.value));
  $("#workflow-name").addEventListener("input", (event) => {
    state.draft.name = event.currentTarget.value;
    state.dirty = true;
    updateStudioControls();
  });
  $("#add-step").addEventListener("click", () => {
    let index = state.draft.steps.length + 1;
    const used = new Set(state.draft.steps.map((step) => step.id));
    while (used.has("task-" + index)) index += 1;
    state.draft.steps.push(defaultStep("task-" + index));
    state.dirty = true;
    state.selectedStep = state.draft.steps.length - 1;
    renderSteps();
    updateStudioControls();
    $("#step-editor [data-step-index='" + state.selectedStep + "'] input")?.focus();
  });

  $("#workflow-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!canEditProject() || state.studioBusy) return;
    if (state.draft.steps.some((step) => !step.id)) {
      reportError(new Error("Every task needs an ID."));
      return;
    }
    const projectId = state.projectId;
    const oldId = state.workflowId;
    const path = oldId ? "/workflows/" + encodeURIComponent(oldId) + "/versions" : "/workflows";
    state.studioBusy = true;
    updateStudioControls();
    try {
      const workflow = await api(routeProject(path, projectId), { method: "POST", body: workflowPayload() });
      if (projectId !== state.projectId) return;
      const id = getId(workflow, "workflow_id") || oldId;
      const index = state.workflows.findIndex((entry) => getId(entry, "workflow_id") === id);
      const saved = { ...workflowPayload(), ...workflow, id };
      if (index >= 0) state.workflows[index] = saved;
      else state.workflows.push(saved);
      openWorkflow(id);
      showNotice("Workflow saved.");
    } catch (error) {
      reportError(error);
    } finally {
      state.studioBusy = false;
      updateStudioControls();
    }
  });

  $("#run-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!canEditProject() || !state.workflowId || state.dirty || state.studioBusy) return;
    const projectId = state.projectId;
    state.studioBusy = true;
    updateStudioControls();
    try {
      const body = {
        workflow_id: state.workflowId,
        workflow_version: state.workflows.find((workflow) => getId(workflow, "workflow_id") === state.workflowId)?.version,
        input: { text: $("#run-input").value },
        budget_micros: Math.round(Number($("#run-budget").value) * 1_000_000),
        deadline_seconds: Number($("#run-deadline").value),
        policy: $("#run-policy").value,
      };
      const run = await api(routeProject("/runs", projectId), { method: "POST", body });
      if (projectId !== state.projectId) return;
      showNotice("");
      state.runId = getId(run, "run_id");
      if (state.view === "runs") await refreshRuns();
      else location.hash = "runs";
    } catch (error) {
      reportError(error);
    } finally {
      state.studioBusy = false;
      updateStudioControls();
    }
  });

  $("#refresh-runs").addEventListener("click", () => refreshRuns());
  $("#refresh-benchmarks").addEventListener("click", () => refreshBenchmarks());
  for (const button of document.querySelectorAll("[data-close-dialog]")) {
    button.addEventListener("click", () => button.closest("dialog").close());
  }
  bindDialogSubmit("#project-form", async () => {
    const project = await api("/projects", {
      method: "POST", body: { name: $("#project-name").value.trim() },
    });
    await loadProjects(getId(project, "project_id"));
    showNotice("Project created.");
  });
  bindDialogSubmit("#agent-form", async () => {
    const agent = await api(routeProject("/agents"), {
      method: "POST", body: {
        name: $("#agent-name").value.trim(),
        prompt: $("#agent-prompt").value.trim(),
        models: Array.from($("#agent-models").selectedOptions, (entry) => entry.value),
      },
    });
    state.agents.push(agent);
    renderSteps();
    showNotice("Agent created.");
  });
  bindDialogSubmit("#auth-form", async (_form, submit) => {
    const result = await api("/auth/" + submit.value, {
      method: "POST", body: {
        username: $("#auth-username").value.trim(),
        password: $("#auth-password").value,
      },
    });
    if (!result?.token) throw new Error("The server did not return a sign-in token.");
    await reloadWithCredential(result.token, "session");
  });
  bindDialogSubmit("#access-form", async () => reloadWithCredential($("#access-key").value.trim()));

  void loadProjects().catch((error) => {
    reportError(error);
    const select = $("#project-select");
    select.replaceChildren(option("", "Projects unavailable"));
    select.disabled = true;
  });
}

initialize();
