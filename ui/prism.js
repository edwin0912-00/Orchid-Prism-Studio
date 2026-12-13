import {
  button,
  clear,
  createActionButton,
  createOrchidShell,
  makeElement,
  observedTime,
  renderCatalog,
  renderDetailRail,
  renderEmptyState,
  renderEvidenceRail,
  renderPrimaryNav,
  statusBadge,
} from "./orchid.js";

const SCREEN_COPY = {
  project: "Проєкт",
  execution: "Виконання",
  providers: "Провайдери",
  workers: "Монітор",
  github: "GitHub",
};

const ACTION_COPY = {
  "project.create": "Створити проєкт",
  "project.attach": "Підключити проєкт",
  "project.rename": "Перейменувати",
  "project.rebind": "Перепідключити теку",
  "task.create": "Нове завдання",
  "task.start": "Запустити завдання",
  "attempt.observe": "Оновити спробу",
  "attempt.cancel": "Скасувати спробу",
  "queue.pause": "Призупинити чергу",
  "source.attach": "Додати джерело",
  "conversation.attach": "Пов’язати нативний чат",
  "context.update": "Зберегти контекст",
  "handoff.prepare": "Підготувати наступника",
  "handoff.activate": "Передати керування",
  "handoff.fail": "Відхилити кандидата",
  "owner.continue": "Продовжити як власник",
  "review.request": "Запросити перевірку",
  "review.decide": "Зберегти рішення",
  "repository.bind": "Підключити репозиторій",
  "github.sync": "Оновити GitHub",
  "github.worktree": "Підготувати worktree",
  "github.draft": "Створити draft PR",
  "github.commit": "Зафіксувати зміни",
  "github.merge": "Злити перевірений PR",
  "github.release": "Створити реліз",
  "github.initialize": "Ініціалізувати репозиторій",
};

const ACTION_TITLES = {
  "project.create": "Новий проєкт",
  "project.attach": "Підключити існуючий проєкт",
  "task.create": "Нове завдання",
  "task.start": "Запуск завдання",
  "source.attach": "Додати джерело контексту",
  "conversation.attach": "Пов’язати нативний чат із проєктом",
  "context.update": "Редагувати контекст",
  "task.resume": "Продовжити завдання",
  "task.retry": "Повторити завдання",
  "handoff.prepare": "Обрати нового агента",
  "owner.continue": "Продовжити як активний власник",
  "review.request": "Незалежна перевірка",
  "repository.bind": "Підключити репозиторій",
};

const ACTION_CONSEQUENCES = {
  "attempt.cancel": "Зупинить саме цю активну спробу. Вже збережені результати залишаться в історії.",
  "handoff.activate": "Передасть право керування перевіреному наступнику. Поточний власник втратить право змінювати проєкт.",
  "handoff.fail": "Відхилить підготовленого кандидата. Поточний власник продовжить роботу.",
  "review.decide": "Рішення стосується лише поточної версії результату та її відбитка.",
  "queue.pause": "Змінить приймання нових завдань у черзі. Вже запущені агенти продовжать свою роботу.",
  "github.merge": "Зіллє перевірений pull request у віддалений репозиторій, якщо політика проєкту це дозволяє.",
  "github.release": "Створить реліз у віддаленому репозиторії, якщо політика проєкту це дозволяє.",
};

const STATE_COPY = {
  unknown: "Не перевірено",
  stale: "Дані застаріли",
  available: "Доступний",
  unavailable: "Недоступний",
  auth_required: "Потрібен вхід",
  incompatible: "Профіль несумісний",
  quota_exhausted: "Ліміт вичерпано",
  adapter_unverified: "Адаптер не перевірено",
  configured: "Налаштовано",
  unconfigured: "Не налаштовано",
  local: "Локально",
  draft: "Чернетка",
  merged: "Злито",
  released: "Реліз створено",
  queued: "Заплановано",
  planned: "Заплановано",
  dispatching: "Передача",
  running: "У роботі",
  awaiting_review: "На перевірці",
  review: "На перевірці",
  accepted: "Прийнято",
  completed: "Завершено",
  integrated: "Інтегровано",
  failed: "Помилка",
  blocked: "Заблоковано",
  needs_reconcile: "Потрібна звірка",
  cancelled: "Скасовано",
  prepared: "Підготовлено",
  ready: "Готово",
  activated: "Активно",
  active: "Активно",
  committed: "Закріплено",
};

const STATE_KIND = {
  configured: "unknown",
  local: "current",
  draft: "updating",
  merged: "current",
  released: "current",
  queued: "current",
  planned: "current",
  dispatching: "updating",
  running: "updating",
  awaiting_review: "unknown",
  review: "unknown",
  accepted: "current",
  completed: "current",
  integrated: "current",
  failed: "error",
  blocked: "denied",
  needs_reconcile: "unknown",
  cancelled: "stale",
  prepared: "updating",
  ready: "current",
  activated: "current",
  active: "current",
  committed: "current",
};

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
let requestSequence = 0;

function uuid() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  const random = () => Math.floor(Math.random() * 0x10000).toString(16).padStart(4, "0");
  return `${random()}${random()}-${random()}-4${random().slice(1)}-${(8 + Math.floor(Math.random() * 4)).toString(16)}${random().slice(1)}-${random()}${random()}${random()}`;
}

function safeValue(value, fallback = "Невідомо") {
  return value === null || value === undefined || value === "" ? fallback : String(value);
}

function list(value) {
  return Array.isArray(value) ? value : [];
}

function dataOf(snapshot) {
  return snapshot && snapshot.data && typeof snapshot.data === "object" ? snapshot.data : {};
}

function allActions(scope) {
  return list(scope?.actions);
}

function actionFrom(scope, actionId) {
  return allActions(scope).find((action) => action.action_id === actionId) || null;
}

function stateLabel(value) {
  const normalized = String(value || "unknown").toLowerCase();
  return STATE_COPY[normalized] || safeValue(value);
}

function stateKind(value) {
  return STATE_KIND[String(value || "").toLowerCase()] || "unknown";
}

function actionTargetGate(actionId, target) {
  if (!target) return { allowed: true, reason: "" };
  const state = String(target.state || "").toLowerCase();
  if (actionId === "task.start") {
    if (!["queued", "planned"].includes(state)) return { allowed: false, reason: "Запуск доступний лише для запланованого завдання" };
    if (target.worktreeRequired && !target.worktreeReady) return { allowed: false, reason: "Підготуйте Git worktree перед запуском" };
    return { allowed: true, reason: "" };
  }
  if (actionId === "attempt.observe") {
    return ["queued", "dispatching", "running", "awaiting_review", "needs_reconcile"].includes(state)
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Спроба вже має завершений стан" };
  }
  if (actionId === "attempt.cancel") {
    return ["dispatching", "running", "waiting_on_approval", "needs_reconcile"].includes(state) && Boolean(target.native_handle)
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Скасувати можна лише підтверджену активну спробу" };
  }
  if (actionId === "review.request") {
    return state === "awaiting_review"
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Перевірка доступна після завершення завдання" };
  }
  if (actionId === "review.decide") {
    return ["awaiting_review", "review"].includes(state)
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Рішення доступне лише для завдання на перевірці" };
  }
  if (actionId === "task.resume") {
    return ["awaiting_review", "accepted", "rejected", "failed", "cancelled"].includes(state) && target.hasNativeSession
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Продовження потребує завершеної сесії" };
  }
  if (actionId === "task.retry") {
    return ["failed", "cancelled", "rejected"].includes(state)
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Повтор доступний після помилки, скасування або відхилення" };
  }
  if (actionId === "github.worktree") {
    return ["running", "dispatching"].includes(state)
      ? { allowed: false, reason: "Поточне виконання ще працює у своїй теці" }
      : { allowed: true, reason: "" };
  }
  if (actionId === "handoff.activate") {
    return state === "ready"
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Передати можна лише готового кандидата" };
  }
  if (actionId === "handoff.fail") {
    return ["prepared", "ready"].includes(state)
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Відхилити можна лише підготовленого кандидата" };
  }
  if (actionId === "owner.continue") {
    return state === "committed"
      ? { allowed: true, reason: "" }
      : { allowed: false, reason: "Продовжити можна лише закріпленого кандидата" };
  }
  return { allowed: true, reason: "" };
}

function heading(kicker, title, description) {
  const node = makeElement("div", { className: "view-heading" });
  if (kicker) node.append(makeElement("span", { className: "eyebrow", textContent: kicker }));
  node.append(makeElement("h1", { textContent: title }));
  if (description) node.append(makeElement("p", { className: "view-description", textContent: description }));
  return node;
}

function section(title, subtitle, children = [], className = "") {
  const node = makeElement("section", { className: `orchid-section ${className}`.trim() });
  const head = makeElement("div", { className: "section-heading" }, [
    makeElement("div", {}, [makeElement("h2", { textContent: title }), subtitle ? makeElement("p", { textContent: subtitle }) : null]),
  ]);
  node.append(head, ...children);
  return node;
}

function card(children = [], className = "") {
  return makeElement("article", { className: `orchid-card ${className}`.trim() }, children);
}

function dataNote(data) {
  if (!data.is_fixture) return null;
  return makeElement("span", { className: "demo-note", role: "note" }, [
    makeElement("span", { className: "status-dot", "aria-hidden": "true" }),
    "Демонстраційні дані",
  ]);
}

function stateBadge(state) {
  return statusBadge(stateKind(state), stateLabel(state));
}

function routeReasonText(reason) {
  if (reason === "model_not_in_account_catalog") return "Модель недоступна в цьому акаунті";
  if (reason === "model_catalog_unavailable") return "Доступ до моделі не підтверджено";
  return safeValue(reason, "немає перевіреного адаптера");
}

function routeBadge(route) {
  if (route?.enabled === false) return statusBadge("denied", "Вимкнено");
  if (route?.reason === "model_not_in_account_catalog")
    return statusBadge("error", routeReasonText(route.reason));
  if (route?.reason === "model_catalog_unavailable")
    return statusBadge("unknown", routeReasonText(route.reason));
  const availability = String(route?.availability || "").toLowerCase();
  if (["auth_required", "unavailable", "incompatible", "offline"].includes(availability))
    return statusBadge("error", stateLabel(availability));
  if (availability && !["available", "ready", "healthy", "current"].includes(availability))
    return statusBadge("unknown", stateLabel(availability));
  const state = String(route?.state || route?.availability || "unknown").toLowerCase();
  if (["available", "ready", "healthy", "current", "local", "merged", "released"].includes(state)) return statusBadge("current", stateLabel(state));
  if (state === "draft") return statusBadge("updating", stateLabel(state));
  if (["failed", "error", "offline", "unavailable", "auth_required", "incompatible", "quota_exhausted"].includes(state)) return statusBadge("error", stateLabel(state));
  return statusBadge("unknown", stateLabel(state));
}

function routeUsage(route) {
  if (typeof route?.quota?.remaining_percent === "number") return `${route.quota.remaining_percent}% залишилось`;
  const windows = list(route?.windows);
  if (!windows.length) return "Ліміт невідомий";
  return windows.map((window) => `${safeValue(window.kind || window.window_id, "вікно")}: ${typeof window.remaining === "number" ? `${window.remaining}%` : "невідомо"}`).join(" · ");
}

function handoffRoute(handoff, routes) {
  return list(routes).find((route) => route.id === handoff?.target_route_id) || null;
}

function selectedHandoff(data) {
  const handoffs = list(data.handoffs).slice().sort((a, b) => Number(b.observed_at || 0) - Number(a.observed_at || 0));
  return handoffs.find((handoff) => ["committed", "ready", "prepared"].includes(String(handoff.state).toLowerCase())) || handoffs[0] || null;
}

function evidenceValue(value, fallback = "Unknown") {
  if (value === null || value === undefined || value === "") return fallback;
  if (typeof value === "object") {
    try { return JSON.stringify(value); } catch { return fallback; }
  }
  return String(value);
}

function metaRow(entries = []) {
  const row = makeElement("div", { className: "meta-row" });
  entries.forEach((entry) => {
    if (entry === null || entry === undefined) return;
    row.append(makeElement("span", { className: "meta-item", textContent: safeValue(entry) }));
  });
  return row;
}

function metric(label, value, detail) {
  return makeElement("div", { className: "metric" }, [
    makeElement("span", { className: "metric-label", textContent: label }),
    makeElement("strong", { className: "metric-value", textContent: safeValue(value, "—") }),
    detail ? makeElement("small", { textContent: detail }) : null,
  ]);
}

function listItems(values, empty = "Немає даних") {
  const listNode = makeElement("ul", { className: "plain-list" });
  if (!list(values).length) listNode.append(makeElement("li", { className: "muted", textContent: empty }));
  else list(values).forEach((value) => listNode.append(makeElement("li", { textContent: typeof value === "string" ? value : safeValue(value?.name || value?.path || value?.id) })));
  return listNode;
}

function projectUri(project) {
  const uri = project?.uri;
  return typeof uri === "string" && /^prism:\/\/project\/[0-9a-f-]{36}$/i.test(uri) ? uri : null;
}

function copyButton(value, announce) {
  const valid = projectUri({ uri: value }) || (typeof value === "string" && value.length < 512 ? value : null);
  const node = button("Копіювати", { variant: "link", icon: "external", title: "Скопіювати безпечне посилання" });
  node.addEventListener("click", async () => {
    if (!valid) return;
    try {
      await navigator.clipboard.writeText(valid);
      announce?.("Посилання скопійовано");
    } catch {
      announce?.("Посилання не скопійовано");
    }
  });
  return node;
}

function ownerLabel(project, data) {
  const owner = project?.owner_session_id;
  if (!owner) return "Керівник не визначений";
  if (String(owner).startsWith("owner-")) return "Керуєте ви";
  const committed = list(data.handoffs).find((handoff) => ["committed", "activated", "active"].includes(String(handoff.state).toLowerCase()));
  const route = committed ? handoffRoute(committed, data.routes) : list(data.routes).find((item) => item.id === owner);
  if (route) return `Керує ${safeValue(route.provider)} · ${safeValue(route.model)}`;
  return "Керівник не підтверджений";
}

function projectHeader(project, data, callbacks) {
  const header = makeElement("div", { className: "project-header" });
  const copy = projectUri(project);
  header.append(
    makeElement("div", { className: "project-heading-copy" }, [
      makeElement("span", { className: "eyebrow", textContent: "Робочий простір" }),
      makeElement("h1", { textContent: safeValue(project?.name, "Без назви") }),
      makeElement("p", { className: "project-goal", textContent: safeValue(project?.goal, "Мета проєкту невідома") }),
      metaRow([project?.workspace ? `Тека: ${String(project.workspace).split("/").filter(Boolean).at(-1)}` : null, ownerLabel(project, data)]),
    ]),
    makeElement("div", { className: "project-heading-actions" }, [
      dataNote(data),
      copy ? makeElement("div", { className: "project-link-row" }, [makeElement("a", { className: "project-uri", href: copy, textContent: "Посилання проєкту", title: "Відкрити проєкт у Prism" }), copyButton(copy, callbacks.announce)]) : null,
      project?.availability && project.availability !== "available" ? callbacks.rebindProject : null,
      callbacks.newTask,
    ]),
  );
  return header;
}

function modeTabs(active, onSelect, labels = {}) {
  const nav = makeElement("div", { className: "mode-tabs", role: "tablist", "aria-label": "Розділ проєкту" });
  for (const [id, fallback] of Object.entries(labels)) {
    const tab = button(fallback, { variant: active === id ? "tab-active" : "tab", icon: id === "board" ? "grid" : id === "list" ? "layers" : "external" });
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", active === id ? "true" : "false");
    tab.tabIndex = active === id ? 0 : -1;
    tab.addEventListener("click", () => onSelect(id));
    nav.append(tab);
  }
  return nav;
}

function taskAttempts(task, attempts) {
  return list(attempts).filter((item) => item.job_id === task.id || item.task_id === task.id)
    .sort((left, right) => Number(right.created_at || 0) - Number(left.created_at || 0) ||
      String(right.id || "").localeCompare(String(left.id || "")));
}

function taskOwner(task, attempts, routes) {
  const attempt = taskAttempts(task, attempts)[0];
  const route = list(routes).find((item) => item.id === attempt?.route_id);
  if (route?.provider) return `${route.provider === "claude" ? "Claude" : route.provider === "codex" ? "Codex" : "Antigravity"}${route.model ? ` · ${route.model}` : ""}`;
  return attempt?.runtime || "Не призначено";
}

function taskRepository(task, data) {
  const binding = list(data.github).find((entry) => entry.job_id === task?.id || entry.task_id === task?.id);
  const repositoryId = task?.repository_id || binding?.repository_id;
  const repositories = list(data.repositories);
  return repositories.find((repository) => repository.id === repositoryId) || (repositories.length === 1 ? repositories[0] : null);
}

function taskWorktreeReady(task, data) {
  const binding = list(data.github).find((entry) => entry.job_id === task?.id || entry.task_id === task?.id);
  return hasWorktree(binding);
}

function hasWorktree(binding) {
  const local = binding?.binding?.local || binding?.binding?.local_binding;
  return typeof local?.worktree === "string" && local.worktree.startsWith("/");
}

function taskCard(task, attempts, routes, selected, onSelect) {
  const item = makeElement("button", { type: "button", className: `task-card ${selected ? "is-selected" : ""}`, "aria-pressed": selected ? "true" : "false", "aria-label": `Відкрити ${safeValue(task.title, "завдання")} — ${stateLabel(task.state)}`, dataset: { taskId: task.id } });
  item.append(
    makeElement("strong", { className: "task-title", textContent: safeValue(task.title, "Без назви") }),
    makeElement("span", { className: "task-state" }, [stateBadge(task.state)]),
    makeElement("span", { className: "task-owner", textContent: taskOwner(task, attempts, routes) }),
  );
  item.addEventListener("click", () => onSelect(task.id, item));
  return item;
}

function tasksBoard(tasks, data, selectedId, callbacks) {
  const columns = [
    ["queued", "Заплановано"],
    ["running", "У роботі"],
    ["awaiting_review", "Перевірка"],
    ["accepted", "Прийнято"],
  ];
  const board = makeElement("div", { className: "task-board" });
  columns.forEach(([state, label]) => {
    const matching = tasks.filter((task) => state === "accepted" ? ["accepted", "completed", "integrated"].includes(String(task.state)) : state === "running" ? ["running", "dispatching"].includes(String(task.state)) : state === "awaiting_review" ? ["awaiting_review", "review"].includes(String(task.state)) : ["queued", "planned"].includes(String(task.state)));
    const column = makeElement("section", { className: `task-column${matching.length ? "" : " is-empty"}`, "aria-labelledby": `column-${state}` }, [
      makeElement("div", { className: "column-heading" }, [makeElement("h3", { id: `column-${state}`, textContent: label }), makeElement("span", { textContent: String(matching.length) })]),
    ]);
    if (!matching.length) column.append(makeElement("p", { className: "column-empty", textContent: "Немає завдань" }));
    else matching.forEach((task) => column.append(taskCard(task, data.attempts, data.routes, selectedId === task.id, callbacks.selectTask)));
    board.append(column);
  });
  return board;
}

function tasksList(tasks, data, selectedId, callbacks) {
  const wrap = makeElement("div", { className: "table-wrap" });
  const table = makeElement("table", { className: "orchid-table", "aria-label": "Список завдань" });
  const headers = ["Завдання", "Виконавець", "Стан", "Версія"];
  table.append(makeElement("thead", {}, [makeElement("tr", {}, headers.map((label) => makeElement("th", { scope: "col", textContent: label })))]));
  const body = makeElement("tbody");
  if (!tasks.length) body.append(makeElement("tr", {}, [makeElement("td", { colSpan: "4", className: "table-empty", textContent: "Завдань ще немає." })]));
  tasks.forEach((task) => {
    const row = makeElement("tr", { className: selectedId === task.id ? "is-selected" : "" });
    const select = button(safeValue(task.title, "Без назви"), { variant: "table-link", onClick: () => callbacks.selectTask(task.id) });
    select.dataset.taskId = task.id;
    row.append(makeElement("td", {}, [select]), makeElement("td", { "data-label": "Виконавець", textContent: taskOwner(task, data.attempts, data.routes) }), makeElement("td", { "data-label": "Стан" }, [stateBadge(task.state)]), makeElement("td", { "data-label": "Версія", textContent: safeValue(task.version, "—") }));
    body.append(row);
  });
  table.append(body);
  wrap.append(table);
  return wrap;
}

function contextView(data, callbacks) {
  const context = data.context || {};
  const sourceRows = list(context.sources).map((source) => makeElement("li", { className: "context-source" }, [
    makeElement("strong", { textContent: safeValue(source.location || source.path || source.name || source.id, "Невідоме джерело") }),
    makeElement("span", { className: "source-meta" }, [
      statusBadge(source.availability === "available" ? "current" : source.availability === "stale" ? "stale" : "unknown", safeValue(source.availability, "unknown")),
      source.kind ? makeElement("small", { textContent: source.kind }) : null,
    ]),
    source.kind === "conversation" && source.availability === "available"
      ? callbacks.linkConversationSource?.(source) : null,
  ]));
  const grid = makeElement("div", { className: "context-grid" }, [
    card([makeElement("span", { className: "eyebrow", textContent: "Мета" }), makeElement("p", { textContent: safeValue(context.goal, "Мета невідома") }), callbacks.editContext]),
    card([makeElement("span", { className: "eyebrow", textContent: "План" }), listItems(context.plan)]),
    card([makeElement("span", { className: "eyebrow", textContent: "Рішення" }), listItems(context.decisions)]),
    card([makeElement("span", { className: "eyebrow", textContent: "Джерела" }), sourceRows.length ? makeElement("ul", { className: "plain-list" }, sourceRows) : makeElement("p", { className: "muted", textContent: "Джерел ще немає." }), callbacks.attachSource]),
  ]);
  if (list(context.blockers).length) grid.append(card([makeElement("span", { className: "eyebrow", textContent: "Блокери" }), listItems(context.blockers)], "card-danger"));
  return grid;
}

function taskDetail(task, data, callbacks) {
  if (!task) return null;
  const attempts = list(data.attempts).filter((attempt) => attempt.job_id === task.id || attempt.task_id === task.id);
  const controls = [callbacks.startTask, callbacks.resumeTask, callbacks.retryTask,
    callbacks.reviewTask, callbacks.decideReview, callbacks.prepareWorktreeForTask].filter(Boolean);
  const available = controls.filter((control) => !control.disabled);
  const unavailable = controls.filter((control) => control.disabled);
  const railHost = makeElement("div", { className: "detail-evidence" });
  renderEvidenceRail(railHost, [
    { label: "Завдання", detail: stateLabel(task.state), state: stateKind(task.state) },
    ...attempts.map((attempt, index) => ({ label: `Спроба ${index + 1}`, detail: stateLabel(attempt.state), state: stateKind(attempt.state), observedAt: attempt.updated_at || attempt.created_at })),
    { label: "Перевірка", detail: task.state === "awaiting_review" ? "Очікує рішення" : "Немає підтвердження", state: task.state === "awaiting_review" ? "unknown" : "stale" },
  ]);
  const node = makeElement("section", { className: "detail-content" }, [
    makeElement("span", { className: "eyebrow", textContent: "Вибране завдання" }),
    makeElement("h2", { textContent: safeValue(task.title, "Без назви") }),
    makeElement("details", { className: "task-brief" }, [
      makeElement("summary", { textContent: "Повний бриф завдання" }),
      makeElement("p", { className: "detail-description", textContent: safeValue(task.task, "Опис відсутній") }),
    ]),
    stateBadge(task.state),
    makeElement("div", { className: "detail-group" }, [makeElement("h3", { textContent: "Критерії" }), listItems(task.criteria, "Критерії ще не додані.")]),
    makeElement("div", { className: "detail-group" }, [makeElement("h3", { textContent: "Шляхи" }), listItems(task.paths, "Шляхи не вказані.")]),
    available.length ? makeElement("div", { className: "detail-actions" }, available) : null,
    unavailable.length ? makeElement("details", { className: "unavailable-actions" }, [
      makeElement("summary", { textContent: `Недоступні дії (${unavailable.length})` }),
      makeElement("div", { className: "detail-actions" }, unavailable),
    ]) : null,
    ...attempts.map((attempt, index) => makeElement("div", { className: "attempt-action-group" }, [
        makeElement("div", { className: "attempt-heading" }, [
          makeElement("strong", { textContent: `Спроба ${index + 1}` }),
          stateBadge(attempt.state),
        ]),
        makeElement("div", { className: "inline-actions" }, [callbacks.observeAttempt(attempt), callbacks.cancelAttempt(attempt)]),
        makeElement("details", { className: "attempt-technical" }, [makeElement("summary", { textContent: "Технічний ID" }), makeElement("code", { textContent: attempt.id })]),
      ])),
    callbacks.deliveryReceipt,
    callbacks.persistedReceipt,
    makeElement("div", { className: "detail-group" }, [makeElement("h3", { textContent: "Ланцюжок доказів" }), railHost]),
  ]);
  return node;
}

function deliveryReceipt(operation, announce) {
  if (!operation || !(String(operation.actionId || operation.action || "").startsWith("review.") || String(operation.actionId || operation.action || "").startsWith("github."))) return null;
  const result = operation.result && typeof operation.result === "object" ? operation.result : {};
  const receipt = result.receipt && typeof result.receipt === "object" ? result.receipt : result;
  const operationStatus = receipt.status || operation.status || operation.state || "pending";
  const fingerprint = receipt.fingerprint || receipt.review_fingerprint || receipt.review?.fingerprint || null;
  const checks = receipt.checks || receipt.check_runs || receipt.review?.checks || receipt.github?.checks || null;
  const output = receipt.output ?? receipt.final_result ?? receipt.observation;
  const checkText = Array.isArray(checks) ? checks.map((check) => typeof check === "string" ? check : `${safeValue(check.name, "check")}: ${safeValue(check.conclusion || check.status, "unknown")}`).join(" · ") : safeValue(checks, "Unknown");
  return card([
    makeElement("div", { className: "receipt-heading" }, [makeElement("span", { className: "eyebrow", textContent: "Підтвердження доставки" }), statusBadge(operationStatus === "unknown" ? "unknown" : operationStatus === "rejected" ? "error" : "current", safeValue(operationStatus, "pending"))]),
    makeElement("p", { textContent: safeValue(receipt.summary || receipt.message, "Результат операції отримано з backend snapshot.") }),
    output !== undefined && output !== null ? makeElement("pre", { className: "receipt-output", textContent: typeof output === "string" ? output.slice(0, 4000) : evidenceValue(output).slice(0, 4000) }) : null,
    makeElement("dl", { className: "receipt-fields" }, [
      makeElement("dt", { textContent: "Fingerprint" }), makeElement("dd", {}, [makeElement("code", { textContent: safeValue(fingerprint, "Unknown") }), fingerprint ? copyButton(fingerprint, announce) : null]),
      makeElement("dt", { textContent: "Checks" }), makeElement("dd", { textContent: checkText }),
      makeElement("dt", { textContent: "Операція" }), makeElement("dd", { textContent: safeValue(operation.operation_id || operation.request_id, "Unknown") }),
    ]),
  ], "delivery-receipt");
}

function taskResultRecord(task, data) {
  if (!task) return null;
  const candidates = [task.result, task.latest_result, task.latest_review, task.final_result, task.review];
  const arrays = [data.task_results, data.results, data.reviews];
  arrays.forEach((items) => list(items).filter((item) => item && (item.task_id === task.id || item.job_id === task.id)).forEach((item) => candidates.push(item)));
  list(data.attempts).filter((attempt) => attempt.job_id === task.id || attempt.task_id === task.id).forEach((attempt) => candidates.push(attempt.result, attempt.review));
  list(data.events).filter((event) => event.object_id === task.id || event.task_id === task.id).forEach((event) => candidates.push(event.payload?.result, event.payload?.review, event.result, event.review));
  const records = candidates.filter((item) => item && typeof item === "object" && (item.fingerprint || item.review?.fingerprint || item.checks || item.review?.checks || item.final_state || item.status));
  if (!records.length) return null;
  return records.reduce((merged, item) => ({ ...merged, ...item, review: item.review ? { ...(merged.review || {}), ...item.review } : merged.review }), {});
}

function timelineCursor(message) {
  const cursor = Number(message?.cursor);
  return Number.isSafeInteger(cursor) && cursor >= 0 ? cursor : -1;
}

function timelineKindLabel(message) {
  const kind = String(message?.kind || message?.author_kind || "system").toLowerCase();
  const author = String(message?.author_kind || "").toLowerCase();
  if (author === "worker" || kind === "subagent") return "Підлеглий агент";
  if (author === "owner" || kind === "agent") return "Керівник";
  return ({ user: "Ви", assistant: "Асистент", tool: "Хід роботи", tool_activity: "Хід роботи",
    approval: "Потрібне підтвердження", status: "Стан проєкту", system: "Prism" })[kind] || "Повідомлення";
}

function timelineState(message) {
  const state = String(message?.observed_state || message?.state || "").toLowerCase();
  if (!state) return null;
  const label = ({ accepted: "Прийнято до передачі", submitted: "Передано нативному сеансу",
    completed: "Підтверджено", observed: "Спостережено", unknown: "Потрібна звірка",
    needs_reconcile: "Потрібна звірка", waiting_on_approval: "Очікує підтвердження",
    stale: "Джерело застаріло", blocked: "Заблоковано", rejected: "Відхилено",
    running: "У роботі", active: "У роботі", queued: "У черзі" })[state] || stateLabel(state);
  return statusBadge(stateKind(state), label);
}

function timelineMessage(message, messagesById) {
  const kind = String(message?.kind || "system").toLowerCase();
  const worker = String(message?.author_kind || "").toLowerCase() === "worker" || kind === "subagent";
  const parent = message?.parent_message_id ? messagesById.get(String(message.parent_message_id)) : null;
  const reply = parent || worker;
  const technical = [
    ["Курсор", timelineCursor(message) >= 0 ? String(timelineCursor(message)) : null],
    ["Джерело", message?.native_source_id], ["Нативний елемент", message?.native_item_id],
    ["Нативний сеанс", message?.native_session_id], ["Нативний хід", message?.native_turn_id],
    ["Дочірній агент", message?.native_child_id], ["Батьківський елемент", message?.parent_native_item_id],
  ].filter(([, value]) => typeof value === "string" || typeof value === "number");
  const article = makeElement("article", {
    className: `conversation-message message-${kind}${reply ? " conversation-reply" : ""}`,
    dataset: { messageId: message?.id || "", cursor: timelineCursor(message) },
  }, [
    reply ? makeElement("span", { className: "conversation-reply-to", textContent: parent
      ? `Відповідь на: ${safeValue(parent.author_display, timelineKindLabel(parent))}` : "Відповідь підлеглого агента" }) : null,
    makeElement("header", { className: "conversation-message-header" }, [
      makeElement("strong", { textContent: safeValue(message?.author_display, timelineKindLabel(message)) }),
      timelineState(message),
      message?.created_at ? makeElement("time", { dateTime: String(message.created_at), textContent: observedTime(message.created_at) }) : null,
    ]),
    makeElement("p", { className: "conversation-message-text", dir: "auto", textContent: safeValue(message?.text, "Текст недоступний") }),
    technical.length ? makeElement("details", { className: "conversation-message-technical" }, [
      makeElement("summary", { textContent: "Джерело й технічні дані" }),
      makeElement("dl", {}, technical.flatMap(([label, value]) => [
        makeElement("dt", { textContent: label }), makeElement("dd", { textContent: String(value) }),
      ])),
    ]) : null,
  ]);
  return makeElement("li", { className: "conversation-message-row" }, [article]);
}

function conversationMessages(messages) {
  const visible = list(messages).filter((message) => {
    const visibility = String(message?.visibility || "public").toLowerCase();
    return !["private", "internal", "hidden", "secret"].includes(visibility) &&
      !["tool", "tool_activity"].includes(String(message?.kind || "").toLowerCase());
  }).sort((left, right) => timelineCursor(left) - timelineCursor(right));
  const rows = makeElement("ol", { className: "conversation-messages", "aria-label": "Повідомлення проєкту" });
  const messagesById = new Map(visible.filter((message) => message?.id).map((message) => [String(message.id), message]));
  visible.forEach((message) => rows.append(timelineMessage(message, messagesById)));
  return { rows, messages: visible };
}

function childStatusChips(messages) {
  const latest = new Map();
  list(messages).filter((message) => String(message?.author_kind || "").toLowerCase() === "worker" ||
    String(message?.kind || "").toLowerCase() === "subagent").forEach((message) => {
    const key = String(message.stream_id || message.native_child_id || message.author_display || message.native_session_id || message.id || "subagent");
    if (!latest.has(key) || timelineCursor(latest.get(key)) <= timelineCursor(message)) latest.set(key, message);
  });
  if (!latest.size) return makeElement("span", { className: "conversation-child-empty", textContent: "Підлеглі агенти поки не спостерігалися" });
  return makeElement("div", { className: "conversation-child-chips", "aria-label": "Стан підлеглих агентів" }, [...latest.values()].map((message) => {
    const state = String(message.observed_state || message.state || "unknown").toLowerCase();
    const active = ["running", "active", "dispatching", "working"].includes(state);
    return statusBadge(active ? "updating" : stateKind(state), `${safeValue(message.author_display, "Підлеглий агент")} · ${active ? "У роботі" : state === "unknown" ? "Стан невідомий" : stateLabel(state)}`);
  }));
}

function conversationRouteLabel(route) {
  const provider = String(route?.provider || "Агент");
  const name = ({ codex: "Codex", claude: "Claude", antigravity: "Antigravity" })[provider.toLowerCase()] || provider;
  const model = route?.model ? ` · ${route.model}` : "";
  const availability = String(route?.availability || "").toLowerCase();
  const state = String(route?.state || "").toLowerCase();
  const healthy = ["available", "ready", "healthy", "current"];
  const observed = availability && !healthy.includes(availability) ? availability
    : state && !healthy.includes(state) ? state : availability || state || "unknown";
  const label = ["model_not_in_account_catalog", "model_catalog_unavailable"].includes(route?.reason)
    ? routeReasonText(route.reason) : stateLabel(observed);
  return `${name}${model} · ${label}`;
}

function conversationActivity(timeline) {
  const publicRecord = (message) => !["private", "internal", "hidden", "secret"].includes(
    String(message?.visibility || "public").toLowerCase());
  const tools = list(timeline?.activities).filter((message) =>
    ["tool", "tool_activity"].includes(String(message?.kind || "").toLowerCase()) && publicRecord(message));
  const statuses = list(timeline?.messages).filter((message) =>
    String(message?.kind || "").toLowerCase() === "status" &&
    ["owner", "worker"].includes(String(message?.author_kind || "").toLowerCase()) && publicRecord(message));
  const activities = [...tools, ...statuses].sort((left, right) => timelineCursor(left) - timelineCursor(right));
  const latestTool = [...tools].sort((left, right) => timelineCursor(right) - timelineCursor(left))[0];
  const explanation = latestTool?.native_session_id && latestTool?.native_turn_id
    ? list(timeline?.messages).filter((message) => publicRecord(message) &&
      ["assistant", "status"].includes(String(message?.kind || "").toLowerCase()) &&
      ["owner", "worker"].includes(String(message?.author_kind || "").toLowerCase()) &&
      message.native_session_id === latestTool.native_session_id &&
      message.native_turn_id === latestTool.native_turn_id &&
      !/^Turn: (started|completed)$/.test(String(message.text || "")))
      .sort((left, right) => timelineCursor(right) - timelineCursor(left))[0] : null;
  const row = (message) => makeElement("li", { className: "conversation-activity-row" }, [
    makeElement("span", { className: "conversation-activity-meta", textContent:
      `${safeValue(message.author_display, "Агент")} · ${message.created_at ? observedTime(message.created_at) : "Час невідомий"}` }),
    makeElement("span", { className: String(message.kind).toLowerCase() === "status" ? "conversation-activity-text" : "conversation-activity-tool",
      dir: "auto", textContent: safeValue(message.text, "Деталі недоступні") }),
    timelineState(message),
  ]);
  const section = makeElement("section", { className: "conversation-activity", "aria-label": "Хід роботи" }, [
    makeElement("div", { className: "conversation-activity-head" }, [
      makeElement("strong", { textContent: `Хід роботи · ${activities.length}` }),
      makeElement("span", { className: "muted", textContent: timeline?.connection_state === "current" ? "Спостережені дії" : "Останні відомі дії" }),
    ]),
    makeElement("p", { className: "conversation-activity-explanation", dir: "auto", textContent: explanation
      ? `Останнє публічне пояснення · ${safeValue(explanation.text)}`
      : "Пояснення поточного кроку не зафіксовано." }),
  ]);
  if (!activities.length) section.append(makeElement("p", { className: "muted", textContent: "Записів про інструменти й дії ще немає." }));
  else {
    section.append(makeElement("ol", { className: "conversation-activity-list" }, activities.slice(-8).map(row)));
    if (activities.length > 8) section.append(makeElement("details", { className: "conversation-activity-older" }, [
      makeElement("summary", { textContent: `Раніші дії · ${activities.length - 8}` }),
      makeElement("ol", { className: "conversation-activity-older-list" }, activities.slice(0, -8).map(row)),
    ]));
  }
  return section;
}

function conversationComposer(conversation, callbacks) {
  const action = callbacks.conversationAction;
  const status = callbacks.conversationStatus?.state || "route_required";
  const routeRequired = status === "route_required";
  const routes = list(callbacks.conversationRoutes);
  const send = conversation?.send || null;
  const uncertain = send?.status === "unknown";
  const sending = ["pending", "accepted", "submitted", "observed"].includes(send?.status);
  const selectedRoute = routes.find((route) => (route.id || route.route_id) === conversation?.routeId) || null;
  const sendAllowed = callbacks.canSendRoute(conversation?.routeId);
  const disabledReason = !action ? "Надсилання з Prism недоступне." : action.available !== true
    ? safeValue(action.unavailable_reason, "Надсилання недоступне для цього проєкту.")
    : status === "busy" ? "Нативний власник зайнятий; поточні виконавці продовжують роботу."
    : status === "unknown" ? "Попереднє надсилання потребує звірки; його не буде надіслано вдруге автоматично."
    : status === "unavailable" ? "Нативне надсилання для цього проєкту недоступне."
    : status === "selection_required" ? "Кілька нативних сеансів: передайте керування перевіреному власнику в деталях проєкту."
    : status === "route_required" && !routes.length ? "Маршрут не обрано явно; Prism перевірить актуальні доступні маршрути перед передачею."
    : uncertain ? "Попереднє надсилання потребує звірки; його не буде надіслано вдруге автоматично."
    : sending ? "Очікуємо підтвердження приймання повідомлення."
    : "";
  const targetLabel = routeRequired ? (selectedRoute ? conversationRouteLabel(selectedRoute) : status === "route_required" ? "Автоматично · Prism обере доступний маршрут" : "Виберіть маршрут") : callbacks.conversationTarget;
  const form = makeElement("form", { className: "conversation-composer", "aria-label": "Нове повідомлення проєкту" });
  const label = makeElement("label", { className: "conversation-composer-field" }, [
    makeElement("span", { textContent: "Ваше повідомлення" }),
    makeElement("textarea", { name: "text", rows: "3", placeholder: "Продовжіть роботу в цьому проєкті…", "aria-label": "Ваше повідомлення", disabled: sending || uncertain, value: conversation?.draft || "" }),
  ]);
  const textarea = label.querySelector("textarea");
  textarea.value = conversation?.draft || "";
  const submit = button(sending ? "Очікуємо…" : uncertain ? "Потрібна звірка" : "Надіслати", { variant: "primary", icon: "arrow", disabled: !sendAllowed || sending || uncertain || !String(conversation?.draft || "").trim(), title: disabledReason || undefined });
  submit.type = "submit";
  textarea.addEventListener("input", () => {
    if (conversation) conversation.draft = textarea.value;
    submit.disabled = !callbacks.canSendRoute(conversation?.routeId) || sending || uncertain || !textarea.value.trim();
  });
  textarea.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (String(textarea.value).trim() && callbacks.canSendRoute(conversation?.routeId) &&
        !sending && !uncertain) callbacks.sendMessage(textarea.value);
  });
  const sendStatus = send ? makeElement("div", {
    className: `conversation-send-status send-${send.status}`,
    role: send.status === "unknown" || send.status === "rejected" ? "alert" : "status",
    "aria-live": "polite",
  }, [
    makeElement("p", { textContent: send.status === "pending" ? "Надсилаємо повідомлення. Результат ще не підтверджений." :
      send.status === "accepted" ? "Повідомлення прийняте Prism; нативний хід очікує підтвердження." :
      send.status === "submitted" ? "Повідомлення передане нативному сеансу; результат ще не підтверджений." :
      send.status === "observed" ? "Нативний хід спостережено; очікуємо завершення." :
      send.status === "completed" ? "Нативний хід підтверджений." :
      send.status === "rejected" ? safeValue(send.reason, "Повідомлення відхилено.") :
      "Підтвердження не отримано. Надсилання могло відбутися; не повторюйте його, доки стан не звірено." }),
    ["unknown", "accepted", "submitted", "observed"].includes(send.status) ? button("Звірити стан", { variant: "secondary", icon: "activity", onClick: () => callbacks.reconcileSend() }) : null,
  ]) : null;
  const targetCopy = makeElement("span", { className: "eyebrow", textContent: `Надіслати: ${targetLabel}` });
  const routePicker = routeRequired ? makeElement("label", { className: "conversation-route-field" }, [
    makeElement("span", { textContent: "Маршрут власника" }),
    makeElement("select", { name: "route_id", "aria-label": "Виберіть маршрут власника" }, [
      makeElement("option", { value: "", textContent: status === "route_required" ? "Автоматично — обрати доступний маршрут" : "Виберіть маршрут…" }),
      ...routes.map((route) => makeElement("option", { value: route.id || route.route_id, textContent: conversationRouteLabel(route) })),
    ]),
  ]) : null;
  const disabledCopy = disabledReason && !sending && !uncertain
    ? makeElement("span", { className: "conversation-disabled-reason", textContent: disabledReason }) : null;
  const targetRow = makeElement("div", { className: "conversation-composer-meta" }, [
    targetCopy,
    disabledCopy,
  ]);
  if (routePicker) {
    const select = routePicker.querySelector("select");
    select.value = conversation?.routeId || "";
    select.addEventListener("change", () => {
      if (conversation) conversation.routeId = select.value;
      const route = routes.find((item) => (item.id || item.route_id) === select.value);
      targetCopy.textContent = `Надіслати: ${route ? conversationRouteLabel(route) : status === "route_required" ? "Автоматично · Prism обере доступний маршрут" : "Виберіть маршрут"}`;
      if (disabledCopy) disabledCopy.textContent = route || status === "route_required" ? "" : "Виберіть маршрут або підключіть поточний native-сеанс.";
      submit.disabled = !callbacks.canSendRoute(select.value) || sending || uncertain || !textarea.value.trim();
    });
  }
  form.append(...[
    targetRow,
    routePicker,
    routeRequired ? makeElement("p", { className: "conversation-route-note",
      textContent: "Поточний native-власник не підтверджений. Prism обере доступний маршрут автоматично, якщо ви не вкажете його тут; історичний чат не відновлюється автоматично." }) : null,
    label,
    makeElement("div", { className: "conversation-composer-actions" }, [makeElement("span", { className: "conversation-composer-hint", textContent: "Enter надсилає · Shift+Enter додає рядок" }), submit]),
    sendStatus,
  ].filter(Boolean));
  return form;
}

function projectDashboardView(snapshot, state, callbacks) {
  const data = dataOf(snapshot);
  const project = data.project || {};
  const tasks = list(data.tasks);
  const selected = tasks.find((task) => task.id === state.selectedTaskId) || null;
  const working = tasks.filter((task) => ["running", "dispatching"].includes(task.state)).length;
  const attention = tasks.filter((task) => ["awaiting_review", "review", "needs_reconcile", "blocked", "failed"].includes(task.state));
  const next = attention[0] || tasks.find((task) => ["running", "dispatching"].includes(task.state)) || tasks.find((task) => ["queued", "planned"].includes(task.state));
  const nextTitle = attention.length ? `Потрібне рішення: ${next.title}` : next ?
    ["running", "dispatching"].includes(next.state) ? `У роботі: ${next.title}` : `Наступне завдання: ${next.title}` :
    "Роботу ще не заплановано";
  const content = makeElement("div", { className: "project-view" });
  content.append(projectHeader(project, data, callbacks));
  content.append(makeElement("section", { className: "next-step", "aria-label": "Поточний стан проєкту" }, [
    makeElement("div", {}, [makeElement("span", { className: "eyebrow", textContent: "Поточний стан" }),
      makeElement("strong", { textContent: nextTitle }),
      makeElement("p", { textContent: `Активні: ${working} · Увага: ${attention.length} · Усього: ${tasks.length}` })]),
    next ? button("Переглянути", { variant: "secondary", onClick: () => callbacks.selectTask(next.id) }) : callbacks.newTask,
  ]), modeTabs(state.projectMode, callbacks.setProjectMode, { board: "Дошка", list: "Список", context: "Контекст" }));
  if (state.projectMode === "context") content.append(section("Контекст проєкту", "Джерела, рішення і план знімка", [contextView(data, callbacks)]));
  else if (!tasks.length) content.append(renderEmptyState(makeElement("div"), "Завдань ще немає", "Створіть перше завдання, щоб зафіксувати роботу в проєкті.", callbacks.newTask));
  else content.append(section("Завдання", `${tasks.length} у поточному знімку`, [state.projectMode === "list" ? tasksList(tasks, data, state.selectedTaskId, callbacks) : tasksBoard(tasks, data, state.selectedTaskId, callbacks)]));
  const detail = taskDetail(selected, data, callbacks);
  return { content, detail };
}

function commandCenterView(data, callbacks) {
  const round = list(data.peer_rounds)[0] || null;
  const wave = list(data.waves)[0] || null;
  const project = data.project || {};
  const autonomy = project.autonomy || {};
  const ownerReady = data.conversation?.state === "ready" &&
    data.conversation?.owner_binding?.native_session_id === project.owner_session_id;
  const createdWave = list(data.waves).find((item) => item.action === "wave.next" &&
    ["observed", "reconciled"].includes(item.state));
  const wrap = makeElement("section", { className: "project-command-center", "aria-label": "Командний центр Prism" });
  const head = makeElement("div", { className: "command-center-head" }, [
    makeElement("div", {}, [makeElement("span", { className: "eyebrow", textContent: "Командний центр" }),
      makeElement("h2", { textContent: round?.question || "Визнач наступне рішення проєкту" }),
      makeElement("p", { textContent: round ? `${round.state === "collecting" ? "Збираємо незалежні пропозиції" : round.state === "revealed" ? "Порівнюємо пропозиції" : "Рішення зафіксовано"} · перевірених результатів: ${list(round.reviewed_tasks).length}` : "Почни з цілі проєкту або опиши нову роботу." })]),
    makeElement("div", { className: "command-center-actions" }, [callbacks.focusComposer,
      callbacks.openPeer, round ? callbacks.askPeer(round) : null,
      round?.state === "collecting" && round.entry_count >= 2 ? callbacks.revealPeer(round) : null,
      round && ["revealed", "decided"].includes(round.state) ? callbacks.continueGoal(round, ownerReady) : null].filter(Boolean)),
  ]);
  wrap.append(head);
  const manager = data.goal_manager || {};
  const managerCopy = {
    disabled: "Автономія вимкнена", waiting_review: "Чекаємо незалежно прийнятого результату",
    owner_changed: "Потрібен новий раунд після зміни власника", needs_reconcile: "Потрібна звірка native-операції",
    needs_peer_routes: "Оберіть два сильні маршрути в межах автономії", needs_peer_route: "Обраний маршрут недоступний або застарів",
    collecting: "Агенти готують незалежні позиції", discussing: "Агенти порівнюють позиції",
    needs_owner_binding: "Потрібен точний native-сеанс обраного власника", owner_running: "Власник порівнює результати",
    owner_pending: "Власник має зафіксувати рішення", needs_next_wave: "Власник має створити наступну хвилю",
    wave_ready: "Хвиля готова до запуску", workers_blocked: "Частина задач чекає доступного маршруту",
    executing: "Воркери виконують хвилю",
  };
  wrap.append(makeElement("p", { className: "command-center-status", textContent:
    `${managerCopy[manager.state] || "Стан менеджера ще не підтверджений"}` +
    (manager.operation_id ? ` · операція ${manager.operation_id}` : "") }));
  if (round) {
    const positions = makeElement("div", { className: "command-center-positions" });
    list(round.entries).slice(0, 6).forEach((entry) => positions.append(card([
      makeElement("strong", { textContent: `${safeValue(entry.route_receipt?.observed_model || entry.actor, "Агент")} · ${entry.kind === "proposal" ? "пропозиція" : entry.kind === "challenge" ? "заперечення" : "оновлена думка"}` }),
      makeElement("p", { textContent: safeValue(entry.text, "Текст недоступний") }),
      makeElement("details", {}, [makeElement("summary", { textContent: "Джерела" }),
        listItems(entry.source_refs, "Джерел не підтверджено.")]),
    ], "command-center-position")));
    if (positions.children.length) wrap.append(positions);
    if (round.choice) wrap.append(makeElement("p", { className: "command-center-choice",
      textContent: `Власник обрав: ${round.choice}${round.rationale ? " · " + round.rationale : ""}` }));
  }
  wrap.append(makeElement("div", { className: "command-center-foot" }, [
    makeElement("span", { textContent: autonomy.enabled === true
      ? `Автономія: до ${safeValue(autonomy.max_tasks_per_wave)} задач/хвилю · межі: ${list(autonomy.allowed_paths).join(", ") || "лише читання"}`
      : "Автономія вимкнена або не налаштована" }),
    makeElement("span", { textContent: wave ? `Остання хвиля: ${wave.action === "wave.dispatch" ? "маршрутизація" : "задачі створено"} · ${safeValue(wave.state)}` : "Наступну хвилю ще не створено" }),
    createdWave ? callbacks.dispatchWave(createdWave) : null,
    !ownerReady && round ? makeElement("span", { textContent: "Для рішення потрібен точний native-сеанс обраного власника." }) : null,
    callbacks.configureAutonomy,
  ].filter(Boolean)));
  return wrap;
}

function projectView(snapshot, state, callbacks) {
  const data = dataOf(snapshot);
  const project = data.project || {};
  const conversation = callbacks.conversationState;
  const timeline = conversation?.timeline || {};
  const connection = String(timeline.connection_state || "unknown");
  const connectionKind = connection === "current" ? "current" : ["loading", "updating", "syncing"].includes(connection) ? "updating" : connection === "offline" ? "offline" : connection === "stale" ? "stale" : "unknown";
  const connectionLabel = ({ current: "Синхронізовано", syncing: "Синхронізуємо розмови", loading: "Оновлюємо стрічку",
    updating: "Оновлюємо стрічку", offline: "Поза мережею", stale: "Стрічка застаріла" })[connection] || "Стан стрічки невідомий";
  const { rows, messages } = conversationMessages(timeline.messages);
  const handoff = selectedHandoff(data);
  const pendingHandoff = handoff && ["prepared", "ready"].includes(handoff.state) ? handoff : null;
  const nextRoute = handoffRoute(pendingHandoff, data.routes);
  const content = makeElement("div", { className: "conversation-view" });
  const header = makeElement("header", { className: "conversation-header" }, [
    makeElement("div", {}, [
      makeElement("span", { className: "eyebrow", textContent: "Розмова проєкту" }),
      makeElement("h1", { textContent: safeValue(project.name, "Без назви") }),
      project.goal ? makeElement("p", { textContent: project.goal }) : null,
    ]),
    makeElement("div", { className: "conversation-header-state" }, [
      statusBadge(callbacks.conversationStatus?.state === "ready" ? "current" : callbacks.conversationStatus?.state === "busy" ? "updating" : callbacks.conversationStatus?.state === "unavailable" ? "offline" : "unknown", callbacks.conversationTarget),
      callbacks.conversationStatus?.owner_binding ? callbacks.prepareHandoff : null,
      pendingHandoff ? statusBadge(pendingHandoff.state === "ready" ? "current" : "updating",
        `Наступник: ${conversationRouteLabel(nextRoute)} · ${stateLabel(pendingHandoff.state)}`) : null,
      pendingHandoff?.state === "ready" ? callbacks.activateHandoff : null,
      statusBadge(connectionKind, connectionLabel),
    ].filter(Boolean)),
  ]);
  content.append(header, commandCenterView(data, callbacks), makeElement("section", { className: "conversation-team", "aria-label": "Власник і підлеглі агенти" }, [
    makeElement("strong", { textContent: "Хто працює" }),
    childStatusChips(messages),
  ]));
  const approvals = messages.filter((message) => {
    const state = String(message.observed_state || message.state || "").toLowerCase();
    return (String(message.kind || "").toLowerCase() === "approval" || state === "waiting_on_approval") &&
      !["completed", "resolved", "accepted", "approved", "cancelled"].includes(state);
  });
  if (approvals.length) content.append(makeElement("section", { className: "conversation-approvals", role: "alert", "aria-label": "Потрібне підтвердження" }, [
    makeElement("strong", { textContent: "Потрібне підтвердження" }),
    ...approvals.map((message) => makeElement("p", { dir: "auto", textContent: safeValue(message.text, "Провайдер очікує дозволу.") })),
  ]));
  const feed = makeElement("section", { className: "conversation-feed", "aria-label": "Історія повідомлень" });
  feed.dataset.conversationProjectId = project.id || "";
  if (conversation?.timelineLoading && !messages.length) feed.append(makeElement("p", { className: "conversation-empty", role: "status", textContent: "Завантажуємо повідомлення проєкту…" }));
  else if (conversation?.timelineError && !messages.length) feed.append(makeElement("div", { className: "conversation-empty conversation-error", role: "alert" }, [
    makeElement("p", { textContent: "Не вдалося отримати історію розмови. Повідомлення не вигадуються." }),
    button("Повторити", { variant: "secondary", icon: "activity", onClick: () => callbacks.refreshTimeline() }),
  ]));
  else if (!messages.length) feed.append(makeElement("p", { className: "conversation-empty", role: "status", textContent: "Повідомлень ще немає. Почніть розмову одним повідомленням." }));
  else feed.append(rows);
  if (conversation?.timelineError && messages.length) feed.append(makeElement("p", { className: "conversation-stale-note", role: "status", textContent: "Показано останню отриману історію; оновлення зараз недоступне." }));
  if (conversation?.timeline?.has_older) feed.prepend(button("Завантажити старіші повідомлення", { variant: "quiet", icon: "layers", onClick: () => callbacks.loadMoreTimeline() }));
  content.append(feed, conversationActivity(timeline), conversationComposer(conversation, callbacks));
  const dashboard = projectDashboardView(snapshot, state, callbacks);
  const secondary = makeElement("details", { className: "conversation-secondary", open: state.projectDetailsOpen }, [
    makeElement("summary", { textContent: "Деталі й керування проєктом" }),
    dashboard.content,
  ]);
  secondary.addEventListener("toggle", () => { state.projectDetailsOpen = secondary.open; });
  content.append(secondary);
  return { content, detail: dashboard.detail };
}

function attemptStatus(attempt) {
  return stateLabel(attempt?.state);
}

function executionQueue(data, state, callbacks) {
  const tasks = list(data.tasks);
  const attempts = list(data.attempts);
  const table = makeElement("div", { className: "table-wrap" });
  const rows = makeElement("table", { className: "orchid-table queue-table", "aria-label": "Черга виконання" });
  rows.append(makeElement("thead", {}, [makeElement("tr", {}, ["Завдання", "Виконавець", "Стан", "Спроба", "Дія"].map((label) => makeElement("th", { scope: "col", textContent: label })))]));
  const body = makeElement("tbody");
  if (!tasks.length) body.append(makeElement("tr", {}, [makeElement("td", { colSpan: "5", className: "table-empty", textContent: "Черга порожня." })]));
  tasks.forEach((task) => {
    const related = taskAttempts(task, attempts);
    const attempt = related[0];
    const row = makeElement("tr", { className: state.selectedTaskId === task.id ? "is-selected" : "" });
    row.append(makeElement("td", { "data-label": "Завдання" }, [button(safeValue(task.title, "Без назви"), { variant: "table-link", onClick: () => callbacks.selectTask(task.id) })]), makeElement("td", { "data-label": "Виконавець", textContent: taskOwner(task, attempts, data.routes) }), makeElement("td", { "data-label": "Стан" }, [stateBadge(task.state)]), makeElement("td", { "data-label": "Спроба", textContent: attempt ? `Спроба ${related.length} · ${attemptStatus(attempt)}` : "Немає" }), makeElement("td", { "data-label": "Дія" }, [attempt ? callbacks.observeAttempt(attempt) : callbacks.startTaskFor(task)]));
    body.append(row);
  });
  rows.append(body);
  table.append(rows);
  return table;
}

function executionView(snapshot, state, callbacks) {
  const data = dataOf(snapshot);
  const project = data.project || {};
  const tasks = list(data.tasks);
  const attempts = list(data.attempts);
  const content = makeElement("div", { className: "execution-view" });
  const header = makeElement("div", { className: "view-toolbar" }, [heading("Пульт керування", "Виконання", "Черга, спостереження і рішення для цього проєкту."), makeElement("div", { className: "toolbar-actions" }, [callbacks.pauseQueue, callbacks.refresh])]);
  content.append(header, makeElement("div", { className: "metrics-grid metrics-compact" }, [metric("У роботі", tasks.filter((task) => ["running", "dispatching"].includes(task.state)).length), metric("На перевірці", tasks.filter((task) => ["awaiting_review", "review", "needs_reconcile"].includes(task.state)).length), metric("Спроби", attempts.length), metric("Черга", project.queue_paused ? "Пауза" : "Активна")]), modeTabs(state.executionMode, callbacks.setExecutionMode, { queue: "Виконання", tree: "Агенти", events: "Події", decisions: "Рішення" }));
  if (state.executionMode === "queue") content.append(section("Черга завдань", project.queue_paused ? "Черга призупинена; активні спроби показані окремо." : "Стани збережені в авторитетному журналі.", [executionQueue(data, state, callbacks)]));
  else if (state.executionMode === "tree") content.append(section("Карта виконавців", "Поточні потоки і native evidence.", [agentTree(data)]));
  else if (state.executionMode === "events") content.append(section("Події проєкту", "Останні підтверджені зміни.", [eventList(data.events, data.tasks)]));
  else content.append(section("Рішення", "Блокери, рев’ю і передача керування.", [decisionPanel(data, callbacks)]));
  const selected = tasks.find((task) => task.id === state.selectedTaskId) || null;
  return { content, detail: taskDetail(selected, data, callbacks) };
}

function agentTree(data) {
  const streams = list(data.streams);
  const attempts = list(data.attempts);
  const routes = list(data.routes);
  const tasks = list(data.tasks);
  const wrap = makeElement("div", { className: "agent-tree" });
  if (!streams.length && !attempts.length) return renderEmptyState(wrap, "Виконань ще немає", "Створіть завдання і запустіть перевірений маршрут, щоб бачити фактичну роботу.");
  streams.forEach((stream) => {
    const row = makeElement("div", { className: "agent-row" }, [
      makeElement("span", { className: "agent-avatar", textContent: "S" }),
      makeElement("div", {}, [
        makeElement("strong", { textContent: safeValue(stream.name, stream.id) }),
        makeElement("span", { className: "muted", textContent: `Потік · ${safeValue(stream.role, "роль невідома")}` }),
      ]),
    ]);
    wrap.append(card([row]));
  });
  const active = new Set(["queued", "dispatching", "running", "awaiting_review", "needs_reconcile"]);
  attempts.slice().sort((left, right) => Number(active.has(right.state)) - Number(active.has(left.state)) ||
    Number(right.updated_at || 0) - Number(left.updated_at || 0)).forEach((attempt, index) => {
    const native = attempt.native_handle || {};
    const route = routes.find((item) => item.id === attempt.route_id);
    const task = tasks.find((item) => item.id === attempt.job_id || item.id === attempt.task_id);
    const technical = makeElement("details", { className: "attempt-technical" }, [
      makeElement("summary", { textContent: "Native ID та джерело" }),
      makeElement("code", { textContent: safeValue(attempt.native_id || native.run_id || native.native_session_id, "Native ID невідомий") }),
      native.evidence_ref ? makeElement("code", { textContent: native.evidence_ref }) : null,
    ]);
    wrap.append(card([
      makeElement("div", { className: "agent-row" }, [
        makeElement("span", { className: "agent-avatar", textContent: safeValue(route?.provider || attempt.runtime, "?").slice(0, 2).toUpperCase() }),
        makeElement("div", {}, [
          makeElement("strong", { textContent: safeValue(task?.title, `Виконання ${index + 1}`) }),
          makeElement("span", { className: "muted", textContent: `${safeValue(route?.provider || attempt.runtime, "Провайдер невідомий")} · ${safeValue(route?.model, "модель невідома")}` }),
        ]),
        stateBadge(native.observed_state || attempt.state),
      ]),
      makeElement("p", { className: "small-note", textContent: native.observed_at || attempt.updated_at
        ? `Останнє спостереження: ${observedTime(native.observed_at || attempt.updated_at)}`
        : attempt.created_at ? `Створено ${observedTime(attempt.created_at)} · native-спостереження ще немає` : "Native-спостереження ще немає" }),
      technical,
    ]));
  });
  return wrap;
}

function eventList(events, tasks = []) {
  const listNode = makeElement("ol", { className: "event-list" });
  if (!list(events).length) return renderEmptyState(listNode, "Подій ще немає", "Нові підтверджені зміни з’являться тут.");
  list(events).slice().reverse().forEach((event) => {
    const objectId = event.object_id || event.task_id || event.attempt_id || event.id;
    const task = list(tasks).find((item) => item.id === objectId);
    listNode.append(makeElement("li", {}, [
      makeElement("span", { className: "event-time", textContent: observedTime(event.at || event.created_at) }),
      makeElement("strong", { textContent: safeValue(event.event_type || event.type || event.state, "Подія") }),
      makeElement("span", { className: "muted", textContent: safeValue(task?.title, "Подія проєкту") }),
      objectId ? makeElement("details", { className: "event-technical" }, [makeElement("summary", { textContent: "Технічний ID" }), makeElement("code", { textContent: objectId })]) : null,
    ]));
  });
  return listNode;
}

function decisionPanel(data, callbacks) {
  const context = data.context || {};
  const blockers = list(context.blockers);
  const handoffs = list(data.handoffs).slice().sort((a, b) => Number(b.observed_at || 0) - Number(a.observed_at || 0));
  const selected = selectedHandoff(data);
  const handoffList = makeElement("div", { className: "handoff-list" });
  if (!handoffs.length) {
    renderEmptyState(handoffList, "Передач ще немає", "Підготуйте нового агента, щоб передати йому контекст проєкту.");
  } else handoffs.forEach((handoff) => {
    const route = handoffRoute(handoff, data.routes);
    handoffList.append(card([
      makeElement("div", { className: "handoff-heading" }, [
        makeElement("strong", { textContent: `Передача ${safeValue(handoff.id, "Без ID").slice(0, 12)}` }),
        stateBadge(handoff.state),
      ]),
      makeElement("p", { className: "small-note", textContent: `${safeValue(route?.provider, "Unknown")} · ${safeValue(route?.model, "Unknown")} · route ${safeValue(handoff.target_route_id, "Unknown")}` }),
      makeElement("p", { className: "small-note", textContent: `Новий агент ${safeValue(handoff.candidate_native_id, "Невідомий")} · ${observedTime(handoff.observed_at)}` }),
      selected?.id === handoff.id ? makeElement("span", { className: "handoff-selected", textContent: "Обрано для дії" }) : null,
      selected?.id === handoff.id ? makeElement("div", { className: "inline-actions" }, [callbacks.ownerContinue, callbacks.activateHandoff, callbacks.failHandoff]) : null,
    ], selected?.id === handoff.id ? "handoff-card handoff-selected-card" : "handoff-card"));
  });
  const panel = makeElement("div", { className: "decision-grid" });
  panel.append(card([makeElement("span", { className: "eyebrow", textContent: "Блокери" }), listItems(blockers, "Блокерів немає.")]), card([makeElement("span", { className: "eyebrow", textContent: "Передача" }), makeElement("p", { textContent: "Перед передачею новий агент має прочитати контекст і підтвердити готовність." }), handoffList, callbacks.prepareHandoff]));
  return panel;
}

function providerView(snapshot) {
  const data = dataOf(snapshot);
  const providers = list(data.providers);
  const routes = list(data.routes);
  const enabled = routes.filter((route) => route.enabled === true && typeof route.provider === "string" && route.provider !== "unknown");
  const disabled = routes.filter((route) => !enabled.includes(route));
  const groups = new Map();
  for (const route of enabled) {
    const health = providers.find((item) => item.route_id === route.id) || {};
    const pool = health.identity_verified === true ? health.account_pool_id : null;
    const profile = health.profile_id || route.profile_id;
    const kind = pool ? "account" : profile ? "profile" : "route";
    const key = `${route.provider}:${kind}:${pool || profile || route.id}`;
    if (!groups.has(key)) groups.set(key, { provider: route.provider, kind, routes: [], health: [] });
    groups.get(key).routes.push(route);
    groups.get(key).health.push(health);
  }
  const names = { codex: "Codex", claude: "Claude", antigravity: "Antigravity" };
  const counts = {};
  for (const group of groups.values()) counts[group.provider] = (counts[group.provider] || 0) + 1;
  const numbered = {};
  const cards = makeElement("div", { className: "provider-grid" });
  for (const group of groups.values()) {
    const health = group.health.slice().sort((left, right) =>
      Number(Boolean(right.quota)) - Number(Boolean(left.quota)) ||
      Number(right.checked_at || 0) - Number(left.checked_at || 0))[0] || {};
    const quota = health.quota;
    const hasQuota = typeof quota?.remaining_percent === "number" && Number.isFinite(quota.remaining_percent) && quota.remaining_percent >= 0 && quota.remaining_percent <= 100;
    const resetAt = quota?.resets_at ?? quota?.reset_at;
    const hasReset = hasQuota && typeof resetAt === "number" && Number.isFinite(resetAt) && resetAt > 0;
    const quotaName = quota?.window_minutes === 300 ? "5-годинний ліміт" :
      quota?.window_minutes === 10080 ? "Тижневий ліміт" : "Ліміт акаунта";
    const windows = list(health.windows).filter((item) => item && typeof item === "object");
    const windowList = makeElement("ul", { className: "provider-windows", "aria-label": "Вікна лімітів" },
      windows.map((item) => {
        const kind = String(item.kind || "").toLowerCase();
        const label = ({ five_hour: "5 год", weekly: "Тиждень", primary: "Основне",
          model: "Модельний ліміт", credits: "Кредити" })[kind] || safeValue(item.window_id, "Вікно");
        const hasRemaining = typeof item.remaining === "number" && Number.isFinite(item.remaining) && item.remaining >= 0;
        const remaining = !hasRemaining ? "Залишок невідомий" : kind === "credits"
          ? `${item.remaining}${Number.isFinite(item.limit) ? " із " + item.limit : ""} кредитів`
          : item.limit === 100 || (["weekly", "five_hour", "primary"].includes(kind) && item.limit == null)
            ? `${item.remaining}% залишилось`
            : `${item.remaining}${Number.isFinite(item.limit) ? " із " + item.limit : ""} залишилось`;
        const reset = typeof item.reset_at === "number" && Number.isFinite(item.reset_at) && item.reset_at > 0
          ? `скидання ${observedTime(item.reset_at)}` : "скидання невідоме";
        return makeElement("li", {}, [
          makeElement("strong", { textContent: label }),
          makeElement("span", { textContent: `${remaining} · ${reset}` }),
          makeElement("small", { textContent: `${safeValue(item.source, "Джерело невідоме")} · ${item.checked_at ? observedTime(item.checked_at) : "час невідомий"}` }),
        ]);
      }));
    const stale = health.state !== "ready";
    const readyRoutes = group.routes.filter((route) => route.state === "ready" && route.availability === "available").length;
    const blockedRoutes = group.routes.filter((route) => ["auth_required", "unavailable", "incompatible"].includes(route.availability) || route.state === "quota_exhausted").length;
    const groupStatus = readyRoutes === group.routes.length ? statusBadge("current", "Готово") : readyRoutes
      ? statusBadge("unknown", `${readyRoutes}/${group.routes.length} готові`) : blockedRoutes === group.routes.length
        ? statusBadge("error", "Недоступно") : statusBadge("unknown", "Не перевірено");
    numbered[group.provider] = (numbered[group.provider] || 0) + 1;
    const groupLabel = group.kind === "account" ? "акаунт" : group.kind === "profile" ? "профіль" : "маршрут";
    const title = `${names[group.provider] || group.provider}${counts[group.provider] > 1 ? ` · ${groupLabel} ${numbered[group.provider]}` : ""}`;
    const routeList = makeElement("ul", { className: "provider-route-list" }, group.routes.map((route) =>
      makeElement("li", { className: "provider-route-row" }, [
        makeElement("span", { textContent: safeValue(route.model, "Модель не встановлена") }),
        routeBadge(route),
      ])));
    const technical = makeElement("details", { className: "provider-technical" }, [
      makeElement("summary", { textContent: "Джерело та профіль" }),
      makeElement("p", { textContent: `Джерело: ${safeValue(health.source, "не встановлено")}` }),
      makeElement("p", { textContent: `Профіль: ${health.profile_id ? String(health.profile_id).split("/").filter(Boolean).at(-1) : "невідомий"}` }),
      health.account_pool_id ? makeElement("p", { textContent: "Пул підписки підтверджено" }) : null,
    ]);
    cards.append(card([
      makeElement("div", { className: "provider-title" }, [
        makeElement("span", { className: "provider-avatar", textContent: title.slice(0, 2) }),
        makeElement("div", {}, [makeElement("h3", { textContent: title }),
          makeElement("span", { className: "muted", textContent: health.identity_verified === true ? (group.kind === "account" ? "Акаунт підтверджено" : "Профіль підтверджено") : "Ідентичність не підтверджено" })]),
        groupStatus,
      ]),
      makeElement("div", { className: "provider-quota" }, [
        makeElement("strong", { textContent: hasQuota ? `${quota.remaining_percent}%` : "Невідомо" }),
        makeElement("span", { textContent: hasQuota ? `${quotaName}${stale ? " · попередній знімок" : ""}` : "Ліміт не підтверджено" }),
      ]),
      makeElement("p", { className: "provider-observed", textContent: health.checked_at ? `Перевірено ${observedTime(health.checked_at)}` : "Джерело ще не перевірено" }),
      hasReset ? makeElement("p", { className: "provider-observed", textContent: `${quotaName} оновиться ${observedTime(resetAt)}` }) : null,
      windowList,
      routeList,
      technical,
    ]));
  }
  for (const [provider, wanted] of Object.entries({ codex: 2, claude: 2, antigravity: 1 })) {
    for (let index = (counts[provider] || 0) + 1; index <= wanted; index++) {
      cards.append(card([
        makeElement("h3", { textContent: `${names[provider]} · цільовий слот ${index}` }),
        makeElement("p", { className: "muted", textContent: "Акаунт або CLI ще не підтверджено. Ліміт невідомий; слот не додається до доступної ємності." }),
      ], "provider-target-card"));
    }
  }
  if (!groups.size) cards.append(renderEmptyState(makeElement("div"), "Маршрутів ще немає", "Налаштуйте перевірений профіль, щоб Prism міг запропонувати виконавця."));
  const hidden = makeElement("details", { className: "discovered-routes" }, [
    makeElement("summary", { textContent: `Виявлені, але неактивні маршрути (${disabled.length})` }),
    makeElement("ul", { className: "plain-list" }, disabled.map((route) => makeElement("li", {}, [
      makeElement("strong", { textContent: safeValue(route.id, "Без назви") }),
      makeElement("span", { className: "muted", textContent: ` · ${routeReasonText(route.reason)}` }),
    ]))),
  ]);
  const content = makeElement("div", { className: "providers-view" }, [
    heading("Ресурси проєкту", "Провайдери", "Профілі, підтверджена ідентичність, тижневі ліміти й маршрути для цього проєкту."),
    section("Профілі та акаунти", `Групи: ${groups.size} · Маршрути: ${enabled.length}`, [cards]),
    disabled.length ? hidden : null,
  ]);
  return { content, detail: null };
}

function webLaneMonitor(runtime, state, callbacks) {
  const wrap = makeElement("div", { className: "web-lane-monitor" });
  if (!runtime || runtime.project_id !== state.selectedProjectId) {
    wrap.append(makeElement("p", { className: "muted", textContent: state.runtimeError
      ? "Нативний монітор недоступний; показано лише збережені результати нижче."
      : "Читаємо нативні лейни цього проєкту…" }));
    return wrap;
  }
  const lanes = list(runtime.lane_overview).slice(0, 200);
  const label = (value) => ({ running: "Працює", native_done_awaiting_review: "Очікує рев’ю",
    waiting_on_approval: "Потрібен дозвіл", stale: "Немає нової активності",
    accepted: "Прийнято", integrated: "Інтегровано" })[value] || stateLabel(value);
  const counts = runtime.lane_counts || {};
  wrap.append(makeElement("div", { className: "web-lane-summary" }, [
    makeElement("strong", { id: "web-lane-count", textContent: lanes.length + (runtime.hidden_lane_count ? "+" : "") }),
    makeElement("span", { textContent: "лейнів під наглядом" }),
    makeElement("span", { textContent: `${counts.running || 0} працюють · ${(counts.stale || 0) + (counts.blocked || 0) + (counts.waiting_on_approval || 0) + (counts.native_done_awaiting_review || 0)} потребують уваги · ${(counts.accepted || 0) + (counts.integrated || 0)} прийнято` }),
    button("Оновити", { variant: "secondary", onClick: callbacks.refreshRuntime }),
  ]));
  wrap.append(makeElement("p", { className: "small-note", textContent: state.runtimeError
    ? `Оновлення недоступне · останнє підтверджене спостереження ${observedTime(runtime.observed_at)}`
    : `Стан джерела: ${safeValue(runtime.connection_state, "невідомий")} · спостережено ${observedTime(runtime.observed_at)}` }));
  const map = makeElement("div", { className: "web-lane-map", role: "group", "aria-label": "Точні лейни агентів" });
  for (const lane of lanes) {
    const cell = makeElement("button", { type: "button", "data-state": lane.state || "unknown",
      "data-lane-id": lane.id, "aria-label": `${safeValue(lane.task_title || lane.label, "Агент")} · ${label(lane.state)}`,
      title: `${safeValue(lane.task_title || lane.label, "Агент")} · ${label(lane.state)}` });
    if (lane.id === state.selectedLaneId) cell.classList.add("is-selected");
    cell.addEventListener("click", () => callbacks.selectLane(lane.id));
    map.append(cell);
  }
  wrap.append(map, makeElement("p", { className: "small-note", textContent:
    "Синій — працює · фіолетовий — очікує рев’ю · зелений — прийнято · сірий — черга або невідомо. Одна клітинка — один лейн, не окремий процес." +
    (runtime.hidden_lane_count ? ` Ще ${runtime.hidden_lane_count} лейнів поза першою сторінкою.` : "") }));
  const groups = list(runtime.group_activity).slice(0, 5);
  if (groups.length) {
    const chart = makeElement("div", { className: "web-lane-chart" }, [makeElement("strong", { textContent: "Події за останню годину" })]);
    for (const group of groups) chart.append(makeElement("div", { className: "web-lane-chart-row" }, [
      makeElement("span", { textContent: safeValue(group.label, "Потік") }),
      makeElement("div", { className: "web-lane-chart-buckets" }, list(group.buckets).map((bucket) =>
        makeElement("span", { "data-level": Math.min(3, Number(bucket.events || 0)),
          title: `${bucket.events || 0} подій · ${bucket.accepted || 0} прийнято` }))),
    ]));
    wrap.append(chart);
  }
  const search = makeElement("input", { id: "web-lane-search", type: "search",
    placeholder: "Знайти агента, задачу або маршрут", value: state.laneSearch,
    "aria-label": "Знайти лейн" });
  const packages = new Map();
  for (const lane of lanes) {
    const key = lane.group_id || "main";
    const group = packages.get(key) || { label: lane.group_label || "Основний потік", count: 0 };
    group.count++; packages.set(key, group);
  }
  const groupButtons = makeElement("div", { className: "web-lane-groups", "aria-label": "Пакети робіт" });
  for (const [id, group] of [...packages].slice(0, 5)) {
    const choice = makeElement("button", { type: "button", textContent: `${group.label} · ${group.count}`,
      "aria-pressed": String(state.laneGroup === id) });
    choice.addEventListener("click", () => {
      state.laneGroup = state.laneGroup === id ? "" : id;
      for (const button of groupButtons.children) button.setAttribute("aria-pressed", String(button === choice && Boolean(state.laneGroup)));
      showMatches();
    });
    groupButtons.append(choice);
  }
  const matches = makeElement("div", { className: "web-lane-matches" });
  const showMatches = () => {
    matches.replaceChildren();
    const needle = state.laneSearch.trim().toLocaleLowerCase("uk");
    const filtered = lanes.filter((lane) => (!state.laneGroup || (lane.group_id || "main") === state.laneGroup) &&
      (!needle || `${lane.label || ""} ${lane.task_title || ""} ${lane.route_id || ""}`.toLocaleLowerCase("uk").includes(needle)));
    for (const lane of filtered.slice(0, 12)) {
      const row = makeElement("button", { type: "button", className: "web-lane-match",
        textContent: `${safeValue(lane.task_title || lane.label, "Агент")} · ${label(lane.state)}` });
      row.addEventListener("click", () => callbacks.selectLane(lane.id));
      matches.append(row);
    }
    if (filtered.length > 12) matches.append(makeElement("small", { className: "muted",
      textContent: `${filtered.length} збігів · уточни пошук, щоб відкрити потрібний лейн` }));
    if (!filtered.length) matches.append(makeElement("small", { className: "muted", textContent: "Збігів немає" }));
  };
  search.addEventListener("input", () => { state.laneSearch = search.value; showMatches(); });
  showMatches();
  const brief = lanes.find((lane) => lane.id === state.selectedLaneId);
  const selected = runtime.selected_lane?.id === state.selectedLaneId ? runtime.selected_lane : brief;
  const detail = makeElement("article", { className: "web-lane-detail" });
  if (!selected) detail.append(makeElement("p", { className: "muted", textContent: "Обери точний лейн на карті або знайди його за задачею." }));
  else {
    detail.append(makeElement("h3", { textContent: safeValue(selected.task_title || selected.label, "Задача невідома") }),
      makeElement("p", { className: "muted", textContent: `${safeValue(selected.runtime, "Агент")} · ${label(selected.state)} · ${safeValue(selected.route_id, "маршрут невідомий")}` }),
      makeElement("p", { className: "small-note", textContent: `Остання дія: ${observedTime(selected.last_observed_at)}` }));
    if (selected.state_reason) detail.append(makeElement("p", { className: "small-note", textContent: selected.state_reason }));
    const usage = selected.usage;
    const process = selected.resources;
    detail.append(makeElement("div", { className: "web-lane-meters" }, [
      makeElement("span", { textContent: `Вхідні токени: ${usage?.input_tokens ?? "невідомо"}` }),
      makeElement("span", { textContent: `Вихідні токени: ${usage?.output_tokens ?? "невідомо"}` }),
      makeElement("span", { textContent: `CPU: ${process?.scope === "exact_process" ? `${process.cpu_percent}%` : process?.scope === "shared_process" ? "спільний процес" : "невідомо"}` }),
      makeElement("span", { textContent: `RAM: ${process?.scope === "exact_process" ? `${Math.round(process.rss_bytes / 1048576)} МБ` : process?.scope === "shared_process" ? "спільний процес" : "невідомо"}` }),
    ]));
    const events = makeElement("ol", { className: "web-lane-events" });
    for (const event of list(selected.events).slice(-12)) events.append(makeElement("li", {}, [
      makeElement("time", { textContent: observedTime(event.at) }),
      makeElement("span", { textContent: String(event.text || event.kind || "Подія").replace(
        /^Message Type:\s*(?:MESSAGE|FINAL_ANSWER)\s+Task name:\s+\S+\s+Sender:\s+\S+\s+Payload:\s*/, "") +
        ` · ${stateLabel(event.state)}` }),
    ]));
    detail.append(events);
    if (list(selected.events).length && !list(selected.events).some((event) => event.kind === "tool"))
      detail.append(makeElement("p", { className: "muted", textContent: "Окремі виклики інструментів цього лейна не доступні в нативному джерелі." }));
    if (!list(selected.events).length) detail.append(makeElement("p", { className: "muted", textContent:
      state.runtimeLoading ? "Завантажуємо точні події…" : "Окремі події цього лейна не зафіксовані." }));
  }
  wrap.append(makeElement("div", { className: "web-lane-inspect" }, [
    makeElement("div", { className: "web-lane-search" }, [groupButtons, search, matches]), detail,
  ]));
  return wrap;
}

function workerView(snapshot, state, callbacks) {
  const data = dataOf(snapshot);
  const evidence = list(data.worker_evidence);
  const local = evidence.filter((row) => {
    const item = row.evidence && typeof row.evidence === "object" ? row.evidence : row;
    if (["external_benchmark", "published"].includes(item.evidence_layer)) return false;
    return ["local", "local_accepted", "native_review"].includes(item.evidence_layer) || item.local === true;
  });
  const external = evidence.filter((row) => {
    const item = row.evidence && typeof row.evidence === "object" ? row.evidence : row;
    return ["external_benchmark", "published"].includes(item.evidence_layer);
  });
  const unclassified = evidence.filter((row) => !local.includes(row) && !external.includes(row));
  const localCards = makeElement("div", { className: "worker-grid" });
  if (!local.length) localCards.append(renderEmptyState(makeElement("div"), "Локальних перевірок ще немає", "Після незалежної перевірки тут з’являться фактичні результати ваших агентів."));
  local.forEach((row) => {
    const item = row.evidence && typeof row.evidence === "object" ? row.evidence : row;
    localCards.append(card([
      makeElement("h3", { textContent: safeValue(item.model || item.route_id, "Виконавець") }),
      makeElement("p", { textContent: `${evidenceValue(item.accepted_count, "Невідомо")} прийнято · ${evidenceValue(item.failed_count, "Невідомо")} невдало` }),
      makeElement("p", { className: "small-note", textContent: `Джерело: ${safeValue(row.source_url || item.source_url, "локальний журнал")} · ${observedTime(row.observed_at)}` }),
    ]));
  });
  const benchmarkRows = external.map((row) => {
    const item = row.evidence && typeof row.evidence === "object" ? row.evidence : row;
    const metrics = item.published_metrics || item.metrics || {};
    const score = metrics.display_accuracy ?? metrics.resolved ?? item.quality;
    return makeElement("tr", {}, [
      makeElement("td", { textContent: safeValue(item.model_published || item.model, "Модель невідома") }),
      makeElement("td", { textContent: safeValue(item.agent_published || item.harness || item.agent, "Харнес невідомий") }),
      makeElement("td", { textContent: safeValue(item.benchmark, "Тест невідомий") }),
      makeElement("td", { textContent: typeof score === "string" || typeof score === "number" ? String(score).slice(0, 80) : "Умови треба звірити" }),
      makeElement("td", { textContent: safeValue(row.source_url || item.source_url, "Джерело невідоме") }),
    ]);
  });
  const table = makeElement("table", { className: "orchid-table evidence-table", "aria-label": "Зовнішні бенчмарки" }, [
    makeElement("thead", {}, [makeElement("tr", {}, ["Модель", "Харнес", "Тест", "Показник", "Джерело"].map((label) => makeElement("th", { scope: "col", textContent: label })))]),
    makeElement("tbody", {}, benchmarkRows),
  ]);
  const comparisons = makeElement("details", { className: "discovered-routes benchmark-disclosure" }, [
    makeElement("summary", { textContent: `Зовнішні бенчмарки (${external.length})` }),
    makeElement("p", { textContent: "Це опубліковані вимірювання за різних умов. Вони не доводять результат саме вашого акаунта або агента." }),
    makeElement("div", { className: "table-wrap" }, [table]),
  ]);
  const uncertain = makeElement("details", { className: "discovered-routes" }, [
    makeElement("summary", { textContent: `Записи без підтвердженого типу (${unclassified.length})` }),
    makeElement("p", { textContent: "Тип цих доказів не встановлено; Prism не зараховує їх до локально прийнятих результатів." }),
  ]);
  const attempts = list(data.attempts);
  const active = attempts.filter((attempt) => ["queued", "dispatching", "running"].includes(attempt.state));
  const waiting = attempts.filter((attempt) => ["awaiting_review", "needs_reconcile"].includes(attempt.state));
  const content = makeElement("div", { className: "workers-view" }, [
    heading("Реальна робота", "Монітор", "Точні нативні лейни, події та ресурси цього проєкту."),
    section("Живі лейни", "До 200 під наглядом; запуск обмежується ресурсами й політикою.",
      [webLaneMonitor(state.runtime, state, callbacks)]),
    section("Завдання Prism", `У роботі: ${active.length} · Чекають рішення: ${waiting.length} · Спроби: ${attempts.length}`, [agentTree(data)]),
    section("Локальні результати й перевірки", `${local.length} записів`, [localCards]),
    external.length ? comparisons : null,
    unclassified.length ? uncertain : null,
  ]);
  return { content, detail: null };
}

function githubView(snapshot, callbacks, selectedTaskId) {
  const data = dataOf(snapshot);
  const repositories = list(data.repositories);
  const github = list(data.github);
  const taskLinks = github.filter((entry) => entry.job_id || entry.task_id);
  const tasks = list(data.tasks);
  const selectedTask = tasks.find((task) => task.id === selectedTaskId);
  const repoCards = makeElement("div", { className: "repository-grid" });
  if (!repositories.length) repoCards.append(renderEmptyState(makeElement("div"), "Репозиторій не підключено", "Підключіть наявну теку або створіть Git-репозиторій для цього проєкту.", makeElement("div", { className: "inline-actions" }, [callbacks.bindRepository, callbacks.initializeRepository?.()])));
  repositories.forEach((repo) => {
    const title = makeElement("div", { className: "repository-title" }, [
      makeElement("span", { className: "provider-avatar", textContent: "GH" }),
      makeElement("div", {}, [
        makeElement("h3", { textContent: safeValue(repo.name || repo.full_name || repo.remote_identity, "Репозиторій") }),
        makeElement("span", { className: "muted", textContent: repo.remote_identity ? "GitHub remote вказано" : "Лише локальний репозиторій" }),
      ]),
    ]);
    const commit = repo.commit || repo.commit_id;
    const controls = selectedTask ? [callbacks.prepareWorktree(repo), callbacks.createDraft(repo),
      callbacks.commitRepository(repo), callbacks.mergeRepository(repo), callbacks.releaseRepository(repo)].filter(Boolean) : [];
    repoCards.append(card([
      title,
      makeElement("p", { className: "small-note", textContent: selectedTask ? `Для завдання: ${selectedTask.title}` : "Виберіть завдання в розділі «Проєкт», щоб керувати його гілкою та PR." }),
      makeElement("div", { className: "inline-actions" }, [callbacks.syncRepository(repo), ...controls.filter((control) => !control.disabled)]),
      controls.some((control) => control.disabled) ? makeElement("details", { className: "unavailable-actions" }, [
        makeElement("summary", { textContent: "Недоступні дії" }),
        makeElement("div", { className: "detail-actions" }, controls.filter((control) => control.disabled)),
      ]) : null,
      makeElement("details", { className: "provider-technical" }, [
        makeElement("summary", { textContent: "Технічні дані репозиторію" }),
        makeElement("p", { textContent: `Тека: ${safeValue(repo.workspace, "невідома")}` }),
        makeElement("p", { textContent: `Гілка: ${safeValue(repo.branch, "невідома")}` }),
        makeElement("p", { textContent: `Коміт: ${safeValue(commit, "невідомий")}` }),
      ]),
    ]));
  });
  const relationCards = makeElement("div", { className: "repository-grid" });
  taskLinks.forEach((entry) => {
    const binding = entry.binding && typeof entry.binding === "object" ? entry.binding : {};
    const local = binding.local || binding.local_binding || {};
    const remote = binding.github || binding.remote || binding.pull_request || {};
    const pr = remote.pull_request || remote;
    const checks = list(remote.checks || binding.checks);
    const task = tasks.find((item) => item.id === entry.job_id || item.id === entry.task_id);
    relationCards.append(card([
      makeElement("div", { className: "repository-title" }, [
        makeElement("div", {}, [makeElement("h3", { textContent: safeValue(task?.title, "Завдання не прив'язане") }),
          makeElement("span", { className: "muted", textContent: local.worktree || local.path ? "Worktree підготовлено" : "Worktree не підтверджено" })]),
        routeBadge({ state: binding.state || remote.state || entry.state, availability: binding.availability || remote.availability }),
      ]),
      makeElement("p", { textContent: pr.number ? `PR #${pr.number}` : pr.url || pr.html_url ? "PR створено" : "PR ще не створено" }),
      makeElement("p", { className: "small-note", textContent: checks.length ? checks.map((check) => typeof check === "string" ? check : `${safeValue(check.name, "Перевірка")}: ${safeValue(check.conclusion || check.status, "невідомо")}`).join(" · ") : "Перевірок GitHub ще немає" }),
      makeElement("details", { className: "provider-technical" }, [
        makeElement("summary", { textContent: "Технічні зв'язки" }),
        makeElement("p", { textContent: `Worktree: ${safeValue(local.worktree || local.path, "невідомий")}` }),
        makeElement("p", { textContent: `Гілка: ${safeValue(local.branch, "невідома")}` }),
        pr.url || pr.html_url ? makeElement("p", { textContent: `PR: ${safeValue(pr.url || pr.html_url)}` }) : null,
        makeElement("code", { textContent: safeValue(entry.repository_id, "ID репозиторію невідомий") }),
      ]),
    ]));
  });
  if (!taskLinks.length) relationCards.append(renderEmptyState(makeElement("div"), "Зв'язків із завданнями ще немає", "Підготуйте worktree для вибраного завдання, щоб побачити його гілку, PR і перевірки."));
  const content = makeElement("div", { className: "github-view" }, [
    heading("Доставка проєкту", "GitHub", "Репозиторій, робочі гілки, PR і перевірки мають окремі підтверджені стани."),
    section("Репозиторій", `${repositories.length} підключено`, [repoCards]),
    section("Завдання та PR", `${taskLinks.length} зв'язків`, [relationCards]),
  ]);
  return { content, detail: null };
}

function loadingView() {
  return makeElement("div", { className: "loading-view" }, [heading("Orchid", "Отримуємо робочий простір", "Підключаємося до локального шлюзу."), makeElement("div", { className: "loading-skeleton" }, [makeElement("span", {}), makeElement("span", {}), makeElement("span", {})])]);
}

function unavailableView(error, callbacks) {
  const box = makeElement("div", { className: "unavailable-view" });
  box.append(heading("Сеанс", "Дані недоступні", "Потрібен дійсний локальний сеанс Orchid. Вигадані дані не показуються."));
  box.append(card([statusBadge("offline", "Сеанс не підключено"), makeElement("p", { textContent: error ? "Не вдалося відкрити сеанс шлюзу." : "Панель очікує автентифікований шлюз." }), callbacks.refresh]));
  return box;
}

function fieldLabel(schema, name) {
  if (name === "path") return "Файл або native URI";
  if (name === "route_id") return "Агент / маршрут";
  return schema?.title || name.replaceAll("_", " ");
}

function createField(name, schema, value, required = false, routes = []) {
  const wrap = makeElement("label", { className: "form-field" }, [makeElement("span", { textContent: fieldLabel(schema, name) })]);
  let input;
  if (schema?.enum) {
    input = makeElement("select", { name });
    if (required && !schema.enum.includes(value)) input.append(makeElement("option", { value: "", textContent: "Оберіть агента або маршрут", disabled: true, selected: true }));
    schema.enum.forEach((option) => {
      const route = name === "route_id" ? list(routes).find((item) => (item.id || item.route_id) === option) : null;
      input.append(makeElement("option", { value: option, textContent: option === "auto" ? "Автоматично" : route ? `${conversationRouteLabel(route)} · ${option}` : option, selected: value === option }));
    });
    input.required = required;
  } else if (schema?.type === "boolean") input = makeElement("input", { name, type: "checkbox", checked: Boolean(value) });
  else if (schema?.type === "array") input = makeElement("textarea", { name, rows: "3", placeholder: "Один запис на рядок" }, value ? list(value).join("\n") : "");
  else input = makeElement("input", { name, type: schema?.type === "number" || schema?.type === "integer" ? "number" : "text", value: value === undefined ? "" : value, required });
  if (name === "handoff_id" && value) {
    input.readOnly = true;
    input.setAttribute("aria-label", "Обраний handoff ID");
  }
  if (schema?.maxLength) input.maxLength = schema.maxLength;
  wrap.append(input);
  return wrap;
}

function parseForm(form, schema) {
  const params = {};
  for (const [name, rule] of Object.entries(schema?.properties || {})) {
    const input = form.elements.namedItem(name);
    if (!input) continue;
    if (rule.type === "boolean") params[name] = Boolean(input.checked);
    else if (rule.type === "array") params[name] = String(input.value).split("\n").map((item) => item.trim()).filter(Boolean);
    else if (rule.type === "integer") params[name] = Number.parseInt(input.value, 10);
    else if (rule.type === "number") params[name] = Number(input.value);
    else params[name] = String(input.value).trim();
  }
  const missing = list(schema?.required).filter((name) => params[name] === "" || params[name] === undefined || (Array.isArray(params[name]) && !params[name].length));
  if (missing.length) throw new Error(`Заповніть: ${missing.join(", ")}`);
  return params;
}

function openDialog(root, action, seed, onSubmit, onClose, targetLabel = "", routes = []) {
  const previous = document.activeElement;
  const dialog = makeElement("dialog", { className: "orchid-dialog", "aria-labelledby": "orchid-dialog-title" });
  const form = makeElement("form", { className: "dialog-card" });
  form.append(makeElement("div", { className: "dialog-heading" }, [makeElement("span", { className: "eyebrow", textContent: "Підтверджена дія" }), makeElement("h2", { id: "orchid-dialog-title", textContent: ACTION_TITLES[action.action_id] || action.label })]));
  if (targetLabel) form.append(makeElement("p", { className: "dialog-target", textContent: `Об'єкт: ${targetLabel}` }));
  if (ACTION_CONSEQUENCES[action.action_id]) form.append(makeElement("p", { className: "dialog-consequence", textContent: ACTION_CONSEQUENCES[action.action_id] }));
  if (action.action_id === "handoff.prepare") form.append(makeElement("p", { className: "dialog-consequence", textContent:
    "Підготовка запускає один хід обраного агента лише для читання й витрачає його ліміт. Поточний власник зберігає керування до окремого підтвердження передачі." }));
  const fields = makeElement("div", { className: "dialog-fields" });
  const required = new Set(action.parameter_schema?.required || []);
  Object.entries(action.parameter_schema?.properties || {}).forEach(([name, schema]) => {
    const choice = action.action_id === "handoff.prepare" && name === "route_id" && !Array.isArray(schema.enum)
      ? { ...schema, enum: list(routes).filter((route) => route.enabled === true && route.trusted === true).map((route) => route.id || route.route_id) }
      : schema;
    fields.append(createField(name, choice, seed?.[name], required.has(name), routes));
  });
  const error = makeElement("p", { className: "form-error", role: "alert", hidden: true });
  const actions = makeElement("div", { className: "dialog-actions" }, [button("Назад", { variant: "quiet" }), button(ACTION_COPY[action.action_id] || action.label, { variant: ACTION_CONSEQUENCES[action.action_id] ? "danger" : "primary" })]);
  const cancel = actions.firstElementChild;
  const submit = actions.lastElementChild;
  submit.type = "submit";
  cancel.addEventListener("click", () => dialog.close("cancel"));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    try {
      error.hidden = true;
      submit.disabled = true;
      onSubmit(parseForm(form, action.parameter_schema));
      dialog.close("submit");
    } catch (reason) {
      error.textContent = safeValue(reason?.message, "Перевірте поля");
      error.hidden = false;
      submit.disabled = false;
    }
  });
  dialog.addEventListener("close", () => {
    dialog.remove();
    previous?.focus?.();
    onClose?.();
  }, { once: true });
  form.append(fields, error, actions);
  dialog.append(form);
  root.append(dialog);
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
  form.querySelector("input,select,textarea,button")?.focus();
  return dialog;
}

function normalizeError(error) {
  const status = Number(error?.status);
  if (status === 401 || status === 403) return "denied";
  if (!status || status >= 500) return "offline";
  return "error";
}

export function mountPrismApp(root, adapter, options = {}) {
  const state = {
    adapter,
    descriptor: null,
    catalog: null,
    snapshot: null,
    lastSnapshot: null,
    selectedProjectId: projectFromLocation(),
    selectedTaskId: null,
    detailClosed: false,
    activeScreen: typeof window !== "undefined" && new URLSearchParams(window.location.search).get("screen") === "workers" ? "workers" : "project",
    projectMode: "board",
    projectDetailsOpen: false,
    executionMode: "queue",
    connectionState: adapter ? "loading" : "offline",
    observedAt: null,
    theme: options.theme || readTheme(),
    search: "",
    error: options.initialError || null,
    eventCursor: 0,
    pending: new Set(),
    pendingRequests: new Map(),
    conversations: new Map(),
    runtime: null,
    runtimeError: null,
    runtimeLoading: false,
    runtimeRequest: 0,
    selectedLaneId: null,
    laneSearch: "",
    laneGroup: "",
    operation: null,
    autoSelectFirst: options.autoSelectFirst === true,
    polling: null,
  };
  let shell;
  let destroyed = false;

  function projectFromLocation() {
    if (typeof window === "undefined") return null;
    const id = new URLSearchParams(window.location.search).get("project_id");
    return id && UUID.test(id) ? id.toLowerCase() : null;
  }

  function readTheme() {
    try { return localStorage.getItem("orchid-theme") === "dark" ? "dark" : "light"; } catch { return "light"; }
  }

  function projectList() {
    return list(dataOf(state.catalog).projects);
  }

  function conversationFor(projectId) {
    if (!projectId) return null;
    if (!state.conversations.has(projectId)) state.conversations.set(projectId, {
      timeline: { messages: [], activities: [], next_cursor: 0, previous_cursor: null, has_older: false, connection_state: "loading" },
      timelineLoading: false,
      timelineError: null,
      timelineRequest: 0,
      draft: "",
      send: null,
    });
    return state.conversations.get(projectId);
  }

  function selectedProject() {
    return projectList().find((project) => project.id === state.selectedProjectId) || dataOf(state.snapshot).project || null;
  }

  function announce(message) {
    if (shell?.live) shell.live.textContent = message;
  }

  function actionFor(actionId, scope = state.snapshot) {
    return actionFrom(scope, actionId);
  }

  function actionControl(actionId, label, seed, options = {}, scope = state.snapshot, target = null) {
    const action = actionFor(actionId, scope);
    if (!action) return null;
    const gate = actionTargetGate(actionId, target);
    return createActionButton(action, label || ACTION_COPY[actionId], () => openAction(actionId, seed), {
      ...options,
      disabled: options.disabled || !gate.allowed,
      disabledReason: options.disabledReason || gate.reason,
    });
  }

  function refreshUrl(projectId) {
    if (typeof window === "undefined" || !window.history?.replaceState) return;
    const params = new URLSearchParams(window.location.search);
    if (projectId) params.set("project_id", projectId); else params.delete("project_id");
    const query = params.toString();
    window.history.replaceState(null, "", `${window.location.pathname}${query ? `?${query}` : ""}`);
  }

  function setTheme() {
    state.theme = state.theme === "dark" ? "light" : "dark";
    try { localStorage.setItem("orchid-theme", state.theme); } catch { /* preference is optional */ }
    render();
  }

  function setActiveScreen(screen) {
    if (!state.descriptor?.screens?.some((item) => item.screen_id === screen)) return;
    state.activeScreen = screen;
    if (typeof window !== "undefined" && window.history?.replaceState) {
      const params = new URLSearchParams(window.location.search);
      if (screen === "workers") params.set("screen", "workers"); else params.delete("screen");
      window.history.replaceState(null, "", `${window.location.pathname}${params.size ? `?${params}` : ""}`);
    }
    render();
    if (typeof window !== "undefined") window.scrollTo(0, 0);
    if (screen === "workers" && state.selectedProjectId) loadRuntime(state.selectedProjectId);
  }

  function setProject(id) {
    if (!UUID.test(String(id))) return;
    id = String(id).toLowerCase();
    if (typeof conversationFor === "function") conversationFor(id);
    state.selectedProjectId = id;
    state.snapshot = null;
    state.lastSnapshot = null;
    state.error = null;
    state.observedAt = null;
    state.eventCursor = 0;
    state.connectionState = "loading";
    state.selectedTaskId = null;
    state.runtimeRequest++;
    state.runtime = null;
    state.runtimeError = null;
    state.runtimeLoading = false;
    state.selectedLaneId = null;
    state.laneSearch = "";
    state.laneGroup = "";
    state.detailClosed = false;
    state.projectDetailsOpen = false;
    refreshUrl(id);
    render();
    loadProject(id);
  }

  function setCatalogSearch(value) {
    state.search = String(value || "");
    renderCatalogSlot();
  }

  function filteredProjects() {
    const search = state.search.trim().toLowerCase();
    return projectList().filter((project) => !search || `${project.name || ""} ${project.workspace || ""} ${project.goal || ""}`.toLowerCase().includes(search));
  }

  function renderCatalogSlot() {
    if (!shell) return;
    renderCatalog(shell.catalogSlot, filteredProjects(), state.selectedProjectId, {
      title: "Проєкти",
      searchPlaceholder: "Знайти проєкт",
      searchValue: state.search,
      createLabel: "Новий",
      attachLabel: "Підключити існуючий",
      emptyLabel: state.catalog ? "Проєктів ще немає." : "Каталог завантажується…",
      onSearch: setCatalogSearch,
      onSelect: setProject,
      onCreate: () => openAction("project.create", {}),
      onAttach: () => openAction("project.attach", {}),
    });
  }

  function renderDetail(content) {
    renderDetailRail(shell.detail, content, {
      onClose: () => {
        const targetId = state.selectedTaskId;
        state.selectedTaskId = null;
        state.detailClosed = true;
        render();
        if (targetId) [...shell.content.querySelectorAll("[data-task-id]")].find((node) => node.dataset.taskId === targetId)?.focus();
      },
      closeLabel: "Закрити деталі",
    });
  }

  function domainCallbacks(data) {
    const tasks = list(data.tasks);
    const selectedTask = tasks.find((task) => task.id === state.selectedTaskId) || null;
    const selectedRepository = selectedTask ? taskRepository(selectedTask, data) : null;
    const selectedWorktreeReady = selectedTask ? taskWorktreeReady(selectedTask, data) : false;
    const handoff = selectedHandoff(data);
    const selectedResult = selectedTask ? taskResultRecord(selectedTask, data) : null;
    const selectedFingerprint = selectedResult?.fingerprint || selectedResult?.review?.fingerprint || null;
    const selectedReviewAccepted = selectedTask?.latest_review?.state === "accepted";
    const selectedAttempt = selectedTask ? taskAttempts(selectedTask, data.attempts)[0] : null;
    const terminalNative = ["awaiting_review", "accepted"].includes(selectedTask?.state) &&
      ["awaiting_review", "accepted"].includes(selectedAttempt?.state) &&
      Boolean(selectedAttempt?.native_id || selectedAttempt?.native_handle);
    const bindingFor = (repo) => list(data.github).find((entry) =>
      (entry.job_id === selectedTask?.id || entry.task_id === selectedTask?.id) && entry.repository_id === repo.id);
    const remoteFor = (repo) => {
      const binding = bindingFor(repo)?.binding || {};
      return binding.github || binding.remote || {};
    };
    const prFor = (repo) => remoteFor(repo).pull_request || remoteFor(repo);
    const worktreeFor = (repo) => {
      return hasWorktree(bindingFor(repo));
    };
    const taskAction = (task, actionId, label, seed = {}, options = {}) => {
      const repository = taskRepository(task, data);
      const hasNativeSession = taskAttempts(task, data.attempts).some((attempt) =>
        attempt.native_handle && ["awaiting_review", "accepted", "rejected", "failed", "cancelled"].includes(attempt.state));
      const target = { ...task, hasNativeSession, worktreeRequired: Boolean(list(task.paths).length),
        worktreeReady: taskWorktreeReady(task, data) };
      return actionControl(actionId, label, { ...seed, task_id: task.id }, options, state.snapshot, target);
    };
    const context = data.context || {};
    const conversation = conversationFor(data.project?.id || state.selectedProjectId);
    const conversationAction = actionFor("conversation.send", state.snapshot);
    const conversationStatus = data.conversation || { state: "route_required", owner_binding: null };
    const ownerBinding = conversationStatus.owner_binding;
    const routeEnum = conversationAction?.parameter_schema?.properties?.route_id?.enum;
    const ownerRoute = list(data.routes).find((route) => (route.id || route.route_id) === ownerBinding?.route_id);
    const conversationRoutes = list(data.routes).filter((route) => {
      const id = route.id || route.route_id;
      return typeof id === "string" && route.enabled === true && route.trusted === true &&
        (!Array.isArray(routeEnum) || routeEnum.includes(id));
    });
    const conversationTarget = conversationStatus.state === "ready" && ownerBinding
      ? `Надсилання → ${conversationRouteLabel(ownerRoute)}`
      : conversationStatus.state === "busy" ? "Нативний власник зайнятий"
      : conversationStatus.state === "unknown" ? "Попереднє надсилання потребує звірки"
      : conversationStatus.state === "unavailable" ? "Нативне надсилання недоступне"
      : conversationStatus.state === "route_required" ? "Автоматичний маршрут або явний вибір"
      : "Маршрут потрібно вибрати";
    const canSendRoute = (routeId) => {
      if (conversationAction?.available !== true || !state.snapshot?.ref || state.snapshot.ref.object_id !== state.selectedProjectId ||
          !Number.isSafeInteger(Number(state.snapshot.revision)) || Number(state.snapshot.revision) < 0) return false;
      if (conversationStatus.state === "ready") return Boolean(ownerBinding?.route_id && ownerBinding?.native_session_id);
      if (conversationStatus.state === "route_required") {
        return !routeId || conversationRoutes.some((route) => (route.id || route.route_id) === routeId);
      }
      return false;
    };
    return {
      announce,
      conversationState: conversation,
      conversationStatus,
      conversationRoutes,
      conversationAction,
      conversationTarget,
      canSendRoute,
      sendMessage,
      refreshTimeline: () => loadTimeline(state.selectedProjectId, conversation?.timeline?.next_cursor || 0),
      loadMoreTimeline: () => loadTimeline(state.selectedProjectId, 0, conversation?.timeline?.previous_cursor || timelineCursor(conversation?.timeline?.messages?.[0])),
      reconcileSend,
      focusComposer: button("Опиши роботу", { variant: "primary", icon: "plus", onClick: () => {
        const textarea = shell?.content?.querySelector(".conversation-composer textarea");
        textarea?.scrollIntoView({ block: "center", behavior: "smooth" }); textarea?.focus();
      } }),
      openPeer: actionControl("peer.open", "Нове питання", {}, { variant: "secondary" }),
      askPeer: (round) => actionControl("peer.ask", "Запитати агента", { round_id: round.id }, { variant: "secondary" }),
      revealPeer: (round) => actionControl("peer.reveal", "Показати позиції", { round_id: round.id }, { variant: "secondary" }),
      continueGoal: (round, ownerReady) => actionControl("goal.continue",
        round.state === "decided" ? "Попросити наступну хвилю" : "Передати власнику",
        { round_id: round.id }, { variant: "secondary", disabled: !ownerReady,
          disabledReason: "Точний native-сеанс обраного власника не готовий" }),
      dispatchWave: (wave) => actionControl("wave.dispatch", "Запустити хвилю",
        { wave_operation_id: wave.operation_id }, { variant: "secondary" }),
      configureAutonomy: actionControl("autonomy.configure", "Межі автономії", {
        enabled: Boolean(data.project?.autonomy?.enabled),
        max_tasks_per_wave: data.project?.autonomy?.max_tasks_per_wave || 3,
        max_waves: data.project?.autonomy?.max_waves || 10,
        allowed_paths: data.project?.autonomy?.allowed_paths || [],
        peer_route_ids: data.project?.autonomy?.peer_route_ids || [],
      }, { variant: "quiet" }),
      newTask: actionControl("task.create", "Нове завдання", {}, { variant: "primary", icon: "plus" }),
      rebindProject: actionControl("project.rebind", "Перепідключити теку", {}, { variant: "secondary" }),
      attachSource: actionControl("source.attach", "Додати джерело", {}, { variant: "link", icon: "plus" }),
      linkConversationSource: (source) => actionControl("conversation.attach", "Пов’язати нативний чат",
        { source_id: source.id, workspace: data.project?.workspace || "" }, { variant: "quiet", icon: "layers" }),
      editContext: actionControl("context.update", "Редагувати контекст", {
        goal: context.goal || "", plan: context.plan || [], decisions: context.decisions || [],
        code_refs: context.code_refs || [], blockers: context.blockers || [],
      }, { variant: "link" }),
      bindRepository: actionControl("repository.bind", "Підключити репозиторій", {}, { variant: "primary", icon: "plus" }),
      selectTask: (id) => { state.selectedTaskId = id; state.detailClosed = false; state.activeScreen = state.activeScreen || "project"; render(); },
      setProjectMode: (mode) => { state.projectMode = mode; render(); },
      setExecutionMode: (mode) => { state.executionMode = mode; render(); },
      refresh: button("Оновити", { variant: "quiet", icon: "activity", onClick: refresh }),
      pauseQueue: actionControl("queue.pause", data.project?.queue_paused ? "Відновити чергу" : "Поставити чергу на паузу", { paused: !Boolean(data.project?.queue_paused) }, { variant: data.project?.queue_paused ? "primary" : "secondary", icon: "activity" }),
      startTask: selectedTask ? taskAction(selectedTask, "task.start", "Запустити", {}, { variant: "primary", icon: "arrow" }) : null,
      startTaskFor: (task) => taskAction(task, "task.start", "Запустити", {}, { variant: "link", icon: "arrow" }),
      resumeTask: selectedTask ? taskAction(selectedTask, "task.resume", "Продовжити", {}, { variant: "primary", icon: "arrow" }) : null,
      retryTask: selectedTask ? taskAction(selectedTask, "task.retry", "Повторити", {}, { variant: "link", icon: "arrow" }) : null,
      reviewTask: selectedTask ? taskAction(selectedTask, "review.request", "Запросити перевірку", {}, { variant: "link", icon: "check" }) : null,
      decideReview: selectedTask && selectedFingerprint ? taskAction(selectedTask, "review.decide", "Зберегти рішення", { fingerprint: selectedFingerprint }, { variant: "link", icon: "check" }) : null,
      observeAttempt: (attempt) => actionControl("attempt.observe", "Оновити", { attempt_id: attempt.id }, { variant: "quiet", icon: "activity" }, state.snapshot, attempt),
      cancelAttempt: (attempt) => actionControl("attempt.cancel", "Скасувати", { attempt_id: attempt.id }, { variant: "danger", icon: "close" }, state.snapshot, attempt),
      prepareWorktreeForTask: selectedTask && selectedRepository ? actionControl("github.worktree", "Підготувати worktree", { task_id: selectedTask.id, repository_id: selectedRepository.id }, { variant: selectedWorktreeReady ? "quiet" : "secondary", icon: "folder" }, state.snapshot, selectedTask) : null,
      deliveryReceipt: selectedResult ? null : deliveryReceipt(state.operation, announce),
      persistedReceipt: selectedResult && (selectedResult.fingerprint || selectedResult.review?.fingerprint || selectedResult.checks || selectedResult.check_runs)
        ? deliveryReceipt({ actionId: "review.request", status: selectedResult.status || selectedResult.final_state || "completed", result: selectedResult }, announce) : null,
      prepareHandoff: actionControl("handoff.prepare", "Змінити агента", {}, { variant: "secondary" }),
      ownerContinue: handoff ? actionControl("owner.continue", "Продовжити як власник", { handoff_id: handoff.id, prompt: "" }, { variant: "primary" }, state.snapshot, handoff) : null,
      activateHandoff: handoff ? actionControl("handoff.activate", "Передати керування", { handoff_id: handoff.id }, { variant: "secondary" }, state.snapshot, handoff) : null,
      failHandoff: handoff ? actionControl("handoff.fail", "Відхилити кандидата", { handoff_id: handoff.id }, { variant: "danger" }, state.snapshot, handoff) : null,
      syncRepository: (repo) => actionControl("github.sync", "Синхронізувати", { repository_id: repo.id }, { variant: "quiet" }),
      prepareWorktree: (repo) => actionControl("github.worktree", "Підготувати worktree", { repository_id: repo.id, task_id: state.selectedTaskId || "" }, { variant: "secondary", disabled: !selectedTask || worktreeFor(repo), disabledReason: !selectedTask ? "Спочатку виберіть завдання" : "Worktree вже підготовлено" }, state.snapshot, selectedTask),
      createDraft: (repo) => actionControl("github.draft", "Створити draft PR", { repository_id: repo.id, task_id: state.selectedTaskId || "" }, { variant: "secondary", disabled: !selectedTask || !worktreeFor(repo) || Boolean(prFor(repo).url || prFor(repo).html_url || prFor(repo).number), disabledReason: "Потрібен готовий worktree без наявного PR" }),
      commitRepository: (repo) => actionControl("github.commit", "Створити коміт", { task_id: state.selectedTaskId || "", repository_id: repo.id, message: "" }, { variant: "secondary", disabled: !worktreeFor(repo) || !terminalNative, disabledReason: !worktreeFor(repo) ? "Для цього репозиторію потрібен готовий worktree" : "Потрібна завершена native-спроба з підтвердженим результатом" }),
      mergeRepository: (repo) => actionControl("github.merge", "Злити PR", { task_id: state.selectedTaskId || "", repository_id: repo.id, review_fingerprint: selectedFingerprint || "", merge_method: "squash" }, { variant: "danger", disabled: !selectedTask || !Boolean(prFor(repo).url || prFor(repo).html_url || prFor(repo).number) || remoteFor(repo).state === "merged" || !selectedFingerprint || !selectedReviewAccepted, disabledReason: "Потрібні незлитий PR та прийняте незалежне рев'ю" }),
      releaseRepository: (repo) => actionControl("github.release", "Створити реліз", { task_id: state.selectedTaskId || "", repository_id: repo.id, tag: "", title: "", notes: "" }, { variant: "danger", disabled: !selectedTask || remoteFor(repo).state !== "merged", disabledReason: "Для цього репозиторію потрібен злитий PR" }),
      initializeRepository: () => actionControl("github.initialize", "Ініціалізувати", { selected_paths: [], message: "" }, { variant: "secondary" }),
    };
  }

  function render() {
    if (destroyed) return;
    const previousFeed = shell?.content?.querySelector(".conversation-feed");
    const oldFeed = previousFeed?.dataset.conversationProjectId === state.selectedProjectId ? previousFeed : null;
    const oldFeedTop = oldFeed?.scrollTop || 0;
    const oldFeedHeight = oldFeed?.scrollHeight || 0;
    const atFeedBottom = !oldFeed || oldFeed.scrollHeight - oldFeed.clientHeight - oldFeed.scrollTop < 48;
    const activeElement = typeof document === "undefined" ? null : document.activeElement;
    const restoreComposerFocus = Boolean(activeElement?.matches?.(".conversation-composer textarea"));
    const composerSelection = restoreComposerFocus ? [activeElement.selectionStart, activeElement.selectionEnd] : null;
    if (!shell) shell = createOrchidShell(root, state.descriptor || { display_name: "Orchid", product_version: "0.0.1", screens: [] }, { theme: state.theme, onTheme: setTheme, onRefresh: refresh, navCopy: { ...SCREEN_COPY, icons: { project: "folder", execution: "activity", providers: "layers", workers: "bot", github: "external" } }, sidebarFoot: "Orchid · спільна оболонка", footerLabel: "Orchid 0.0.1 · локальна оболонка" });
    const project = selectedProject();
    shell.update({ descriptor: state.descriptor || undefined, activeScreen: state.activeScreen, projectName: project?.name || "Особистий простір", connectionState: state.connectionState, observedAt: state.observedAt, theme: state.theme, footerState: state.error ? "Потрібна увага" : state.snapshot ? `Ревізія ${safeValue(state.snapshot.revision, "?")}` : "Очікування сеансу", onScreen: setActiveScreen, onRefresh: refresh });
    renderCatalogSlot();
    if (!adapter) {
      clear(shell.content);
      shell.content.append(unavailableView(state.error, { refresh: button("Повторити", { variant: "secondary", icon: "activity", onClick: refresh }) }));
      renderDetail(null);
      return;
    }
    if (!state.catalog && !state.snapshot) {
      clear(shell.content);
      shell.content.append(loadingView());
      renderDetail(null);
      return;
    }
    if (!state.snapshot) {
      clear(shell.content);
      shell.content.append(state.selectedProjectId
        ? state.error ? unavailableView(state.error, { refresh: button("Повторити", { variant: "secondary", icon: "activity", onClick: refresh }) }) : loadingView()
        : makeElement("div", { className: "catalog-home" }, [heading("Каталог", "Оберіть робочий простір", "Створіть або підключіть проєкт, щоб переглядати виконання та докази."), state.catalog && projectList().length ? makeElement("p", { className: "muted", textContent: "Ваші проєкти показані ліворуч." }) : null, actionControl("project.create", "Створити проєкт", {}, { variant: "primary", icon: "plus" }, state.catalog)]));
      renderDetail(null);
      return;
    }
    const data = dataOf(state.snapshot);
    const callbacks = domainCallbacks(data);
    let result;
    if (state.activeScreen === "project") result = projectView(state.snapshot, state, callbacks);
    else if (state.activeScreen === "execution") result = executionView(state.snapshot, state, callbacks);
    else if (state.activeScreen === "providers") result = providerView(state.snapshot);
    else if (state.activeScreen === "workers") result = workerView(state.snapshot, state, {
      selectLane: (id) => { state.selectedLaneId = id; loadRuntime(state.selectedProjectId, id); },
      refreshRuntime: () => loadRuntime(state.selectedProjectId, state.selectedLaneId),
    });
    else result = githubView(state.snapshot, callbacks, state.selectedTaskId);
    clear(shell.content);
    shell.content.append(result.content);
    const newFeed = shell.content.querySelector(".conversation-feed");
    if (newFeed) {
      const conversation = conversationFor(state.selectedProjectId);
      newFeed.scrollTop = conversation?.preserveOlderAnchor
        ? oldFeedTop + Math.max(0, newFeed.scrollHeight - oldFeedHeight)
        : atFeedBottom ? newFeed.scrollHeight : oldFeedTop;
      if (conversation) conversation.preserveOlderAnchor = false;
    }
    renderDetail(result.detail);
    if (restoreComposerFocus) {
      const textarea = shell.content.querySelector(".conversation-composer textarea");
      textarea?.focus();
      if (textarea && composerSelection) textarea.setSelectionRange(...composerSelection);
    }
  }

  async function loadRuntime(projectId, selectedLaneId = state.selectedLaneId) {
    if (!adapter?.runtime || !projectId || state.activeScreen !== "workers") return false;
    const request = ++state.runtimeRequest;
    state.runtimeLoading = true;
    render();
    try {
      const runtime = await adapter.runtime(projectId, selectedLaneId);
      if (request !== state.runtimeRequest || state.selectedProjectId !== projectId) return false;
      if (runtime?.project_id !== projectId || !Array.isArray(runtime.lane_overview))
        throw new Error("invalid project runtime response");
      state.runtime = runtime;
      state.runtimeError = null;
      return true;
    } catch (error) {
      if (request === state.runtimeRequest && state.selectedProjectId === projectId) state.runtimeError = error;
      return false;
    } finally {
      if (request === state.runtimeRequest) { state.runtimeLoading = false; render(); }
    }
  }

  async function loadProject(projectId, preserveCursor = false) {
    if (!adapter || state.pending.has("snapshot")) return false;
    state.pending.add("snapshot");
    state.connectionState = state.snapshot ? "updating" : "loading";
    render();
    try {
      const snapshot = await adapter.snapshot(projectId);
      if (state.selectedProjectId !== projectId) return false;
      state.snapshot = snapshot;
      state.lastSnapshot = snapshot;
      state.observedAt = snapshot?.observed_at ?? null;
      state.connectionState = snapshot?.connection_state || "current";
      state.error = null;
      if (!preserveCursor) state.eventCursor = 0;
      const conversation = typeof conversationFor === "function" ? conversationFor(projectId) : null;
      if (conversation) loadTimeline(projectId, conversation.timeline.next_cursor || 0);
      render();
      if (state.activeScreen === "workers") loadRuntime(projectId);
      return true;
    } catch (error) {
      if (state.selectedProjectId !== projectId) return false;
      state.error = error;
      state.connectionState = state.lastSnapshot ? "stale" : normalizeError(error);
      state.observedAt = state.lastSnapshot?.observed_at ?? state.observedAt;
      render();
      return false;
    } finally {
      state.pending.delete("snapshot");
      if (state.selectedProjectId !== projectId && state.selectedProjectId) loadProject(state.selectedProjectId);
    }
  }

  async function refresh() {
    if (!adapter || state.pending.has("refresh")) return;
    state.pending.add("refresh");
    state.connectionState = state.catalog || state.snapshot ? "updating" : "loading";
    render();
    try {
      const catalog = await adapter.snapshot(null);
      state.catalog = catalog;
      state.observedAt = catalog?.observed_at ?? state.observedAt;
      const projects = projectList();
      if (!state.selectedProjectId && state.autoSelectFirst && projects.length === 1) {
        state.selectedProjectId = projects[0].id;
        refreshUrl(state.selectedProjectId);
      }
      if (state.selectedProjectId) await loadProject(state.selectedProjectId);
      else {
        state.connectionState = catalog?.connection_state || "current";
        state.error = null;
        render();
      }
    } catch (error) {
      state.error = error;
      state.connectionState = state.lastSnapshot ? "stale" : normalizeError(error);
      state.observedAt = state.lastSnapshot?.observed_at ?? state.observedAt;
      render();
    } finally {
      state.pending.delete("refresh");
    }
  }

  async function pollEvents() {
    if (!adapter || !state.selectedProjectId || state.pending.has("events")) return;
    const projectId = state.selectedProjectId;
    state.pending.add("events");
    try {
      if (state.activeScreen === "workers" && !state.runtimeLoading &&
          (typeof document === "undefined" || !document.hidden && document.activeElement?.id !== "web-lane-search"))
        loadRuntime(projectId);
      const conversation = typeof conversationFor === "function" ? conversationFor(projectId) : null;
      if (conversation) loadTimeline(projectId, conversation.timeline.next_cursor || 0);
      const result = await adapter.events(projectId, state.eventCursor);
      const events = list(result?.events);
      if (events.length && state.selectedProjectId === projectId && await loadProject(projectId, true)) {
        state.eventCursor = Math.max(state.eventCursor, ...events.map((event) => Number(event.cursor || event.id || 0)).filter(Number.isFinite));
      }
    } catch (error) {
      if (state.selectedProjectId === projectId) {
        state.error = error;
        state.connectionState = state.lastSnapshot ? "stale" : normalizeError(error);
        render();
      }
    } finally {
      state.pending.delete("events");
    }
  }

  async function loadTimeline(projectId, after = 0, before = null) {
    const conversation = conversationFor(projectId);
    if (!adapter || !conversation || conversation.timelineLoading) return false;
    const cursor = Number(after);
    if (!Number.isSafeInteger(cursor) || cursor < 0) return false;
    if (before !== null && (!Number.isSafeInteger(Number(before)) || Number(before) < 1)) return false;
    const request = ++conversation.timelineRequest;
    conversation.timelineLoading = true;
    if (!conversation.timeline.messages.length) conversation.timeline.connection_state = "loading";
    if (state.selectedProjectId === projectId) render();
    try {
      const page = await adapter.timeline(projectId, cursor, 50, before === null ? null : Number(before));
      if (state.conversations.get(projectId) !== conversation || conversation.timelineRequest !== request) return false;
      if (page?.project_id !== projectId || !Array.isArray(page.messages)) throw new Error("invalid project timeline response");
      const merged = new Map((conversation.timeline.messages || []).map((message) => [String(message.id || `cursor:${message.cursor}`), message]));
      for (const message of page.messages) {
        if (message?.project_id !== projectId) throw new Error("timeline message belongs to another project");
        merged.set(String(message.id || `cursor:${message.cursor}`), message);
      }
      const activityMap = new Map((conversation.timeline.activities || []).map((message) => [String(message.id || `cursor:${message.cursor}`), message]));
      for (const activity of list(page.activities)) {
        if (activity?.project_id !== projectId) throw new Error("timeline activity belongs to another project");
        activityMap.set(String(activity.id || `cursor:${activity.cursor}`), activity);
      }
      const messages = [...merged.values()].sort((left, right) => timelineCursor(left) - timelineCursor(right));
      const activities = [...activityMap.values()].sort((left, right) => timelineCursor(left) - timelineCursor(right)).slice(-50);
      const lastCursor = messages.reduce((max, message) => Math.max(max, timelineCursor(message)), 0);
      const nextCursor = Number(page.next_cursor);
      const priorNext = Number(conversation.timeline.next_cursor);
      const firstPage = cursor === 0 && before === null && conversation.timeline.messages.length === 0;
      conversation.timeline = {
        ...conversation.timeline,
        ...page,
        messages,
        activities,
        next_cursor: before !== null && Number.isSafeInteger(priorNext) ? Math.max(priorNext, Number.isSafeInteger(nextCursor) ? nextCursor : 0) :
          Number.isSafeInteger(nextCursor) && nextCursor >= 0 ? nextCursor : lastCursor,
        previous_cursor: before === null && !firstPage ? conversation.timeline.previous_cursor :
          page.has_older === false ? null : page.previous_cursor ?? conversation.timeline.previous_cursor ?? null,
        has_older: before === null && !firstPage ? Boolean(conversation.timeline.has_older || page.has_older) :
          typeof page.has_older === "boolean" ? page.has_older : Boolean(page.has_more),
        connection_state: page.connection_state || "unknown",
      };
      if (before !== null) conversation.preserveOlderAnchor = true;
      conversation.timelineError = null;
      return true;
    } catch (error) {
      if (state.conversations.get(projectId) !== conversation || conversation.timelineRequest !== request) return false;
      conversation.timelineError = error;
      conversation.timeline = {
        ...conversation.timeline,
        connection_state: conversation.timeline.messages.length ? "stale" : "offline",
      };
      return false;
    } finally {
      if (conversation.timelineRequest === request) {
        conversation.timelineLoading = false;
        if (state.selectedProjectId === projectId) render();
      }
    }
  }

  function sendOperationStatus(result) {
    return String(result?.result?.status || result?.status || result?.command?.status ||
      result?.state || result?.command?.state || "unknown").toLowerCase();
  }

  async function sendMessage(value) {
    const projectId = state.selectedProjectId;
    const conversation = conversationFor(projectId);
    const snapshot = state.snapshot;
    const data = dataOf(snapshot);
    const conversationInfo = data.conversation || { state: "route_required", owner_binding: null };
    const text = String(value ?? conversation?.draft ?? "").trim();
    const action = actionFor("conversation.send", snapshot);
    const params = { text };
    if (conversationInfo.state === "ready" && conversationInfo.owner_binding?.route_id && conversationInfo.owner_binding?.native_session_id) {
      params.target_owner_native_session_id = conversationInfo.owner_binding.native_session_id;
    } else if (["route_required", "selection_required"].includes(conversationInfo.state)) {
      const routeId = conversation?.routeId;
      const routeEnum = action?.parameter_schema?.properties?.route_id?.enum;
      const route = list(data.routes).find((item) => (item.id || item.route_id) === routeId && item.enabled === true && item.trusted === true &&
        (!Array.isArray(routeEnum) || routeEnum.includes(routeId)));
      if (route) params.route_id = routeId;
    }
    if (!adapter || !conversation || !text || ["pending", "accepted", "submitted", "observed", "unknown"].includes(conversation.send?.status) ||
        !action || action.available !== true || !snapshot?.ref || snapshot.ref.object_id !== projectId ||
        !Number.isSafeInteger(Number(snapshot.revision)) || Number(snapshot.revision) < 0) return false;
    if (!["ready", "route_required", "selection_required"].includes(conversationInfo.state) ||
        (conversationInfo.state === "ready" && !params.target_owner_native_session_id) ||
        (conversationInfo.state === "selection_required" && !params.route_id)) return false;
    const request = {
      request_id: uuid(), ref: snapshot.ref, action_id: "conversation.send",
      params, expected_revision: Number(snapshot.revision),
    };
    const send = { status: "pending", request_id: request.request_id, text, baseline_cursor: conversation.timeline.next_cursor || 0 };
    conversation.send = send;
    conversation.draft = text;
    announce("Надсилаємо повідомлення проєкту");
    render();
    try {
      const result = await adapter.action(request);
      if (conversation.send !== send) return false;
      const status = String(result?.status || result?.state || "unknown").toLowerCase();
      send.status = ["accepted", "submitted", "completed", "observed", "unknown", "rejected"].includes(status) ? status : "unknown";
      send.operation_id = result?.operation_id || result?.command_id || null;
      send.reason = result?.safe_reason || null;
      if (send.status === "rejected" && UUID.test(String(send.operation_id || ""))) {
        try {
          const receipt = await adapter.result(send.operation_id);
          if (conversation.send !== send) return false;
          if (sendOperationStatus(receipt) === "rejected")
            send.reason = receipt?.safe_reason || receipt?.result?.safe_reason || send.reason;
        } catch {
          // The rejection is known; only its explanatory receipt is unavailable.
        }
      }
      if (send.status === "completed") conversation.draft = "";
      if (state.selectedProjectId === projectId) {
        announce(send.status === "unknown" ? "Надсилання потребує звірки" : send.status === "rejected" ? "Повідомлення відхилено" : "Повідомлення прийняте");
        render();
      }
      if (["accepted", "submitted", "observed"].includes(send.status) && UUID.test(String(send.operation_id || ""))) {
        pollSendResult(projectId, conversation, send);
      } else if (send.status === "completed") {
        loadTimeline(projectId, conversation.timeline.next_cursor || 0);
      }
      return send.status !== "unknown";
    } catch (error) {
      if (conversation.send !== send) return false;
      const status = Number(error?.status);
      send.status = status >= 400 && status < 500 ? "rejected" : "unknown";
      send.reason = send.status === "rejected" ? safeValue(error?.data?.safe_reason, "Повідомлення відхилено. Перевірте стан проєкту перед новою спробою.") : null;
      if (state.selectedProjectId === projectId) {
        announce(send.status === "unknown" ? "Підтвердження не отримано; повторне надсилання призупинене" : "Повідомлення відхилено");
        render();
      }
    return false;
  }

  async function pollSendResult(projectId, conversation, send) {
    if (send.polling) return;
    send.polling = true;
    let delay = Number(options.sendPollInterval) > 0 ? Number(options.sendPollInterval) : 1200;
    try {
      while (!destroyed && conversation.send === send && ["accepted", "submitted", "observed"].includes(send.status)) {
        await new Promise((resolve) => setTimeout(resolve, delay));
        if (destroyed || conversation.send !== send) return;
        try {
          const result = await adapter.result(send.operation_id);
          const status = sendOperationStatus(result);
          if (["completed", "rejected", "unknown"].includes(status)) {
            send.status = status;
            send.reason = result?.safe_reason || result?.result?.safe_reason || send.reason || null;
            if (status === "completed") conversation.draft = "";
            if (status === "completed" || status === "rejected") {
              if (state.selectedProjectId === projectId) await loadProject(projectId, true);
              else loadTimeline(projectId, conversation.timeline.next_cursor || 0);
            }
          } else if (["submitted", "observed"].includes(status)) send.status = status;
          else if (status === "accepted" || status === "admitted" || status === "pending" || status === "running" || status === "dispatching") send.status = "accepted";
          else send.status = "unknown";
        } catch {
          // A failed status read does not prove whether the native turn completed.
        }
        if (state.selectedProjectId === projectId) render();
        delay = Math.min(delay * 1.5, 10000);
      }
    } finally {
      send.polling = false;
    }
    if (!destroyed && conversation.send === send) {
      if (state.selectedProjectId === projectId) render();
      loadTimeline(projectId, conversation.timeline.next_cursor || 0);
    }
  }
  }

  async function reconcileSend() {
    const projectId = state.selectedProjectId;
    const conversation = conversationFor(projectId);
    const send = conversation?.send;
    if (!adapter || !send || send.status !== "unknown") return false;
    if (UUID.test(String(send.operation_id || ""))) {
      try {
        const result = await adapter.result(send.operation_id);
        const status = sendOperationStatus(result);
        if (["accepted", "submitted", "completed", "observed", "rejected"].includes(status)) {
          send.status = status;
          send.reason = result?.safe_reason || result?.result?.safe_reason || null;
          if (status === "completed") conversation.draft = "";
        }
      } catch {
        send.reason = "Звірка ще не підтверджена.";
      }
    }
    await loadTimeline(projectId, conversation.timeline.next_cursor || 0);
    if (["accepted", "submitted", "observed"].includes(send.status) && UUID.test(String(send.operation_id || ""))) {
      pollSendResult(projectId, conversation, send);
    }
    if (state.selectedProjectId === projectId) render();
    return send.status !== "unknown";
  }

  function openAction(actionId, seed = {}) {
    const isCatalog = actionId === "project.create" || actionId === "project.attach";
    const scope = isCatalog ? state.catalog : state.snapshot;
    const action = actionFor(actionId, scope);
    if (!action || action.available !== true) {
      state.connectionState = "denied";
      state.error = new Error(action?.unavailable_reason || "Дія недоступна");
      announce("Дія недоступна");
      render();
      return;
    }
    const data = dataOf(state.snapshot);
    const taskId = seed.task_id || list(data.attempts).find((attempt) => attempt.id === seed.attempt_id)?.job_id;
    const targetLabel = list(data.tasks).find((task) => task.id === taskId)?.title ||
      (seed.attempt_id ? `спроба ${String(seed.attempt_id).slice(0, 8)}` : "");
    openDialog(root, action, seed, (params) => executeAction(actionId, params, isCatalog ? "catalog" : "project"), null, targetLabel, data.routes);
  }

  async function executeAction(actionId, params, scopeName) {
    if (!adapter || state.pendingRequests.has(actionId)) return;
    const scope = scopeName === "catalog" ? state.catalog : state.snapshot;
    const action = actionFor(actionId, scope);
    if (!action || action.available !== true || !scope?.ref) return;
    const request = { request_id: uuid(), ref: scope.ref, action_id: actionId, params, expected_revision: Number(scope.revision) };
    state.pending.add(actionId);
    state.pendingRequests.set(actionId, request);
    state.operation = { actionId, status: "pending", request_id: request.request_id };
    state.connectionState = "updating";
    announce(`${ACTION_COPY[actionId] || actionId}: очікування підтвердження`);
    render();
    try {
      const result = await adapter.action(request);
      const status = result?.status;
      let operationRecord = { ...result, actionId, request_id: request.request_id };
      if (result?.operation_id && (actionId.startsWith("review.") || actionId.startsWith("github."))) {
        try {
          const saved = await adapter.result(result.operation_id);
          operationRecord = { ...operationRecord, ...saved };
        } catch {
          operationRecord = { ...operationRecord, result: { availability: "unknown" } };
        }
      }
      state.operation = operationRecord;
      if (status !== "completed" && status !== "accepted") {
        state.connectionState = status === "unknown" ? "stale" : "error";
        state.error = new Error(status === "unknown" ? "Результат потребує звірки" : safeValue(result?.safe_reason, "Дію відхилено"));
        announce(status === "unknown" ? "Результат не підтверджено" : "Дію відхилено");
        render();
        return;
      }
      let createdProjectId = null;
      if (["project.create", "project.attach"].includes(actionId)) {
        if (!result.operation_id) {
          state.connectionState = "stale";
          state.error = new Error("Результат створення не має operation_id");
          render();
          return;
        }
        const saved = await adapter.result(result.operation_id);
        createdProjectId = saved?.result?.project_id || saved?.command?.result?.project_id || saved?.project_id || null;
        if (!UUID.test(String(createdProjectId))) {
          state.connectionState = "stale";
          state.error = new Error("Результат створення не містить project_id");
          announce("Потрібна звірка створення");
          render();
          return;
        }
      }
      state.error = null;
      state.connectionState = "current";
      announce(status === "accepted" ? "Дію прийнято" : "Дію завершено");
      state.pending.delete(actionId);
      await refresh();
      if (createdProjectId) setProject(createdProjectId);
    } catch (error) {
      state.error = error;
      state.connectionState = normalizeError(error);
      announce("Дію не виконано");
      render();
    } finally {
      state.pending.delete(actionId);
      state.pendingRequests.delete(actionId);
    }
  }

  async function start() {
    render();
    if (!adapter) return;
    try {
      await adapter.ready;
      state.descriptor = await adapter.descriptor();
      render();
      await refresh();
      if (state.selectedProjectId && !state.snapshot) await loadProject(state.selectedProjectId);
      state.polling = setInterval(pollEvents, options.pollInterval || 15000);
    } catch (error) {
      state.error = error;
      state.connectionState = normalizeError(error);
      render();
    }
  }

  function destroy() {
    destroyed = true;
    if (state.polling) clearInterval(state.polling);
    adapter?.close?.();
  }

  const controller = { state, refresh, selectProject: setProject, openAction, executeAction, destroy, render };
  start();
  return controller;
}
