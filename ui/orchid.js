const SVG_NS = "http://www.w3.org/2000/svg";
const THEME_KEYS = new Set([
  "--bg", "--surface", "--surface-raised", "--ink", "--muted", "--line",
  "--plum", "--plum-strong", "--plum-wash", "--mint", "--mint-wash",
  "--amber", "--amber-wash", "--red", "--red-wash", "--color-blue",
  "--color-amber", "--color-red", "--color-green", "--bg-canvas",
  "--bg-surface", "--border-default",
]);
const HEX_COLOR = /^#[0-9a-f]{6}(?:[0-9a-f]{2})?$/i;

export function validateTheme(theme) {
  if (theme === "dark" || theme === "light") return { mode: theme, tokens: {} };
  if (!theme || typeof theme !== "object") return { mode: "light", tokens: {} };
  const mode = theme.mode === "dark" ? "dark" : "light";
  const source = theme.tokens && typeof theme.tokens === "object" ? theme.tokens : {};
  const tokens = {};
  for (const [key, value] of Object.entries(source)) {
    if (THEME_KEYS.has(key) && typeof value === "string" && HEX_COLOR.test(value)) tokens[key] = value;
  }
  return { mode, tokens };
}

export function applyTheme(element, theme, requestedMode) {
  const normalized = validateTheme(theme);
  const mode = requestedMode === "dark" || requestedMode === "light" ? requestedMode : normalized.mode;
  element.dataset.theme = mode;
  if (!element.style) return { mode, tokens: normalized.tokens };
  for (const key of THEME_KEYS) element.style.removeProperty(key);
  for (const [key, value] of Object.entries(normalized.tokens)) element.style.setProperty(key, value);
  return { mode, tokens: normalized.tokens };
}

export function makeElement(tag, attributes = {}, children = []) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "className") node.className = String(value);
    else if (name === "textContent") node.textContent = String(value);
    else if (name === "dataset" && value && typeof value === "object") {
      for (const [key, item] of Object.entries(value)) node.dataset[key] = String(item);
    } else if (["checked", "disabled", "hidden", "open"].includes(name)) node[name] = Boolean(value);
    else node.setAttribute(name, String(value));
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function clear(node) {
  node.replaceChildren();
  return node;
}

export function icon(name, label = "") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", label ? "false" : "true");
  svg.setAttribute("focusable", "false");
  if (label) svg.setAttribute("aria-label", label);
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", {
    grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
    folder: "M3 6.5A2.5 2.5 0 0 1 5.5 4H10l2 2h6.5A2.5 2.5 0 0 1 21 8.5v8A2.5 2.5 0 0 1 18.5 19h-13A2.5 2.5 0 0 1 3 16.5z",
    activity: "M3 12h4l2.2-6 4.1 12L16 12h5",
    layers: "M12 4 3 9l9 5 9-5zM3 14l9 5 9-5",
    bot: "M8 9h8a3 3 0 0 1 3 3v5a3 3 0 0 1-3 3H8a3 3 0 0 1-3-3v-5a3 3 0 0 1 3-3zM12 9V5m-2 0h4M8 14h.01M16 14h.01",
    check: "m5 12 4 4L19 6",
    search: "m20 20-4.4-4.4m2.4-5.1a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0z",
    settings: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zm0-5v3m0 12v3m9-9h-3M6 12H3m15.36-6.36-2.12 2.12M7.76 16.24l-2.12 2.12m12.72 0-2.12-2.12M7.76 7.76 5.64 5.64",
    close: "M6 6l12 12M18 6 6 18",
    arrow: "M5 12h13m-5-5 5 5-5 5",
    external: "M14 5h5v5m0-5-8 8M19 14v4a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h4",
  }[name] || "M12 5v14M5 12h14");
  path.setAttribute("fill", "none");
  path.setAttribute("stroke", "currentColor");
  path.setAttribute("stroke-width", "1.7");
  path.setAttribute("stroke-linecap", "round");
  path.setAttribute("stroke-linejoin", "round");
  svg.append(path);
  return svg;
}

export function button(label, options = {}) {
  const children = [];
  if (options.icon) children.push(icon(options.icon, options.iconOnly ? label : ""));
  if (!options.iconOnly) children.push(document.createTextNode(label));
  const node = makeElement("button", {
    type: "button",
    className: `orchid-button ${options.variant || "secondary"} ${options.iconOnly ? "icon-only" : ""}`.trim(),
    title: options.title,
    "aria-label": options.iconOnly ? label : options.ariaLabel,
    disabled: options.disabled,
    dataset: options.dataset,
  }, children);
  if (options.onClick && !options.disabled) node.addEventListener("click", options.onClick);
  return node;
}

const COPY = {
  loading: ["Завантаження", "Отримуємо актуальний стан."],
  empty: ["Поки що порожньо", "Коли з’являться дані, вони будуть показані тут."],
  current: ["Стан синхронізовано", "Останні доступні дані отримано."],
  updating: ["Оновлення", "Оновлюємо стан із локального сервісу."],
  stale: ["Дані можуть бути застарілими", "Показано останній безпечний знімок."],
  offline: ["Немає з’єднання", "Останній знімок залишено на екрані до повторної спроби."],
  denied: ["Доступ обмежено", "Ця дія недоступна для поточного сеансу."],
  error: ["Не вдалося отримати дані", "Повторіть запит, коли з’єднання відновиться."],
  unknown: ["Потрібна звірка", "Результат дії не підтверджено. Оновіть стан перед повторною дією."],
};

export function statusText(state) {
  return COPY[state] || COPY.error;
}

export function statusBadge(state, label) {
  const safeState = COPY[state] ? state : "current";
  return makeElement("span", { className: `orchid-badge status-${safeState}` }, [
    makeElement("span", { className: "status-dot", "aria-hidden": "true" }),
    label || statusText(safeState)[0],
  ]);
}

export function observedTime(value) {
  if (value === null || value === undefined || value === "") return "Невідомо";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return "Невідомо";
  try {
    return new Intl.DateTimeFormat("uk-UA", { dateStyle: "medium", timeStyle: "short" }).format(date);
  } catch {
    return date.toISOString();
  }
}

export function renderConnectionBanner(container, state, observedAt, onRefresh) {
  clear(container);
  const [heading, message] = statusText(state);
  const banner = makeElement("section", {
    className: `orchid-connection connection-${state}`,
    role: state === "error" || state === "denied" ? "alert" : "status",
    "aria-live": "polite",
    "aria-label": heading,
  });
  banner.append(
    statusBadge(state, heading),
    makeElement("span", { className: "connection-copy", textContent: message }),
  );
  if (observedAt !== null && observedAt !== undefined) {
    banner.append(makeElement("span", { className: "connection-time", textContent: `Станом на ${observedTime(observedAt)}` }));
  }
  if (onRefresh) banner.append(button("Оновити", { variant: "quiet", icon: "activity", onClick: onRefresh }));
  container.append(banner);
  return banner;
}

export function renderEmptyState(container, title, message, action) {
  clear(container);
  const box = makeElement("section", { className: "orchid-empty", role: "status" }, [
    makeElement("div", { className: "empty-mark", "aria-hidden": "true" }, ["—"]),
    makeElement("h2", { textContent: title }),
    makeElement("p", { textContent: message }),
  ]);
  if (action) box.append(action);
  container.append(box);
  return box;
}

export function renderPrimaryNav(container, screens, active, onSelect, copy = {}) {
  clear(container);
  const nav = makeElement("nav", { className: "orchid-nav", "aria-label": copy.ariaLabel || "Навігація" });
  const list = makeElement("div", { className: "nav-list" });
  screens.forEach((screen) => {
    const label = copy[screen.screen_id] || screen.label || screen.screen_id;
    const item = button(label, { icon: copy.icons?.[screen.screen_id] || "grid", variant: active === screen.screen_id ? "nav-active" : "nav", ariaLabel: label, dataset: { screen: screen.screen_id } });
    item.setAttribute("aria-current", active === screen.screen_id ? "page" : "false");
    item.addEventListener("keydown", (event) => {
      if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const buttons = [...list.querySelectorAll("button")];
      const index = buttons.indexOf(item);
      const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1 : (index + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length;
      buttons[next]?.focus();
    });
    item.addEventListener("click", () => onSelect(screen.screen_id));
    list.append(item);
  });
  nav.append(list);
  container.append(nav);
  return nav;
}

export function renderCatalog(container, projects, selectedId, options = {}) {
  clear(container);
  const title = makeElement("div", { className: "catalog-heading" }, [
    makeElement("span", { className: "eyebrow", textContent: options.title || "Проєкти" }),
    options.onCreate ? button(options.createLabel || "Новий проєкт", { variant: "quiet", icon: "plus", onClick: options.onCreate }) : null,
  ]);
  container.append(title);
  if (options.onSearch) {
    const search = makeElement("label", { className: "catalog-search" }, [
      icon("search"),
      makeElement("span", { className: "sr-only", textContent: options.searchLabel || "Пошук проєктів" }),
      makeElement("input", { type: "search", placeholder: options.searchPlaceholder || "Знайти проєкт", value: options.searchValue || "", "aria-label": options.searchLabel || "Пошук проєктів" }),
    ]);
    const input = search.querySelector("input");
    input.addEventListener("input", () => options.onSearch(input.value));
    container.append(search);
  }
  const list = makeElement("div", { className: "catalog-list" });
  if (!projects.length) {
    list.append(makeElement("p", { className: "catalog-empty", textContent: options.emptyLabel || "Проєктів ще немає." }));
  } else projects.forEach((project) => {
    const id = project.id || project.project_id;
    const item = button("", { variant: selectedId === id ? "catalog-active" : "catalog", dataset: { projectId: id }, onClick: () => options.onSelect?.(id) });
    item.classList.add("catalog-record");
    item.setAttribute("aria-label", `Відкрити проєкт ${project.name || "Без назви"}`);
    item.setAttribute("aria-current", selectedId === id ? "true" : "false");
    item.append(
      makeElement("strong", { className: "catalog-record-name", textContent: project.name || "Без назви" }),
      makeElement("span", { className: "catalog-record-meta", textContent: project.goal || project.workspace || "Стан невідомий" }),
      makeElement("span", { className: "catalog-record-state" }, [statusBadge(project.availability === "available" ? "current" : "unknown", project.availability === "available" ? "Доступний" : "Невідомо")]),
    );
    list.append(item);
  });
  container.append(list);
  if (options.onAttach) container.append(makeElement("div", { className: "catalog-footer" }, [button(options.attachLabel || "Підключити проєкт", { variant: "link", icon: "plus", onClick: options.onAttach })]));
  return container;
}

export function renderDetailRail(container, content, options = {}) {
  clear(container);
  if (!content) {
    container.classList.remove("is-open");
    container.setAttribute("aria-hidden", "true");
    return container;
  }
  container.classList.add("is-open");
  container.removeAttribute("aria-hidden");
  if (options.onClose) container.append(makeElement("div", { className: "detail-close-row" }, [button(options.closeLabel || "Закрити", { variant: "quiet", icon: "close", onClick: options.onClose })]));
  container.append(content);
  return container;
}

export function renderEvidenceRail(container, entries = []) {
  clear(container);
  const rail = makeElement("ol", { className: "evidence-rail", "aria-label": "Ланцюжок доказів" });
  entries.forEach((entry) => {
    const state = entry.state || "unknown";
    rail.append(makeElement("li", { className: `evidence-node evidence-${state}` }, [
      makeElement("span", { className: "evidence-marker", "aria-hidden": "true" }),
      makeElement("div", { className: "evidence-copy" }, [
        makeElement("strong", { textContent: entry.label || "Невідомо" }),
        makeElement("span", { textContent: entry.detail || "Доказ відсутній" }),
        entry.observedAt !== undefined ? makeElement("small", { textContent: observedTime(entry.observedAt) }) : null,
      ]),
    ]));
  });
  container.append(rail);
  return rail;
}

export function createActionButton(action, label, onClick, options = {}) {
  const available = Boolean(action?.available);
  const disabled = Boolean(options.disabled || !available);
  const node = button(label || action?.label || "Дія", {
    variant: options.variant || "secondary",
    icon: options.icon,
    disabled,
    title: !available ? (action?.unavailable_reason || "Дія недоступна") : disabled ? (options.disabledReason || options.title) : options.title,
  });
  if (available && onClick && !disabled) node.addEventListener("click", onClick);
  node.dataset.actionId = action?.action_id || "";
  if (disabled) node.setAttribute("aria-disabled", "true");
  return node;
}

export function createOrchidShell(root, descriptor, options = {}) {
  clear(root);
  root.className = "orchid-root orchid-shell-root";
  const theme = validateTheme(descriptor?.theme || options.theme);
  const app = makeElement("div", { className: "orchid-app", "data-theme": theme.mode });
  const live = makeElement("div", { className: "sr-only", role: "status", "aria-live": "polite", "aria-atomic": "true", id: "orchid-live" });
  const topbar = makeElement("header", { className: "orchid-topbar" });
  const brand = makeElement("a", { className: "orchid-brand", href: "?", "aria-label": "На початок" }, [
    makeElement("span", { className: "orchid-mark", "aria-hidden": "true" }, ["◇"]),
    makeElement("span", { className: "orchid-brand-name" }),
    makeElement("span", { className: "orchid-version" }),
  ]);
  const topProject = makeElement("div", { className: "top-project" });
  const topActions = makeElement("div", { className: "top-actions" });
  const menuButton = button("Відкрити меню", { variant: "quiet", icon: "grid", iconOnly: true });
  menuButton.id = "orchid-menu-toggle";
  const themeButton = button(options.theme === "dark" ? "Світла тема" : "Темна тема", { variant: "quiet", icon: "layers", onClick: options.onTheme });
  themeButton.id = "orchid-theme-toggle";
  const refreshButton = button("Оновити", { variant: "quiet", icon: "activity", onClick: options.onRefresh });
  refreshButton.id = "orchid-refresh";
  menuButton.addEventListener("click", () => sidebar?.classList.toggle("drawer-open"));
  topActions.append(menuButton, themeButton, refreshButton);
  topbar.append(brand, topProject, topActions);

  const body = makeElement("div", { className: "orchid-body" });
  const sidebar = makeElement("aside", { className: "orchid-sidebar", "aria-label": options.sidebarLabel || "Проєкти" });
  const catalogSlot = makeElement("div", { className: "catalog-slot" });
  const navSlot = makeElement("div", { className: "nav-slot" });
  sidebar.append(catalogSlot, navSlot, makeElement("div", { className: "sidebar-foot", textContent: options.sidebarFoot || "Спільна оболонка" }));
  sidebar.addEventListener("click", (event) => {
    if (event.target.closest("button")) sidebar.classList.remove("drawer-open");
  });
  const main = makeElement("main", { className: "orchid-main" });
  const connectionSlot = makeElement("div", { className: "connection-slot" });
  const content = makeElement("div", { className: "orchid-content" });
  main.append(connectionSlot, content);
  const detail = makeElement("aside", { className: "orchid-detail", "aria-hidden": "true", "aria-label": options.detailLabel || "Деталі" });
  body.append(sidebar, main, detail);
  const footer = makeElement("footer", { className: "orchid-footer" }, [
    makeElement("span", { textContent: options.footerLabel || "Локальна оболонка" }),
    makeElement("span", { className: "footer-state", textContent: "Стан невідомий" }),
  ]);
  app.append(topbar, body, footer, live);
  root.append(app);

  function update(next = {}) {
    const current = next.descriptor || descriptor || {};
    applyTheme(app, current.theme || options.theme, next.theme);
    brand.querySelector(".orchid-brand-name").textContent = current.display_name || options.brand || "Orchid";
    brand.querySelector(".orchid-version").textContent = current.product_version || "0.0.1";
    topProject.textContent = next.projectName || options.projectPlaceholder || "Особистий простір";
    renderPrimaryNav(navSlot, current.screens || [], next.activeScreen || "", next.onScreen || (() => {}), options.navCopy || {});
    renderConnectionBanner(connectionSlot, next.connectionState || "loading", next.observedAt, next.onRefresh || options.onRefresh);
    footer.querySelector(".footer-state").textContent = next.footerState || "Стан невідомий";
    themeButton.textContent = next.theme === "dark" ? "Світла тема" : "Темна тема";
    themeButton.prepend(icon("layers"));
  }
  return { root, app, topbar, topProject, catalogSlot, navSlot, main, content, connectionSlot, detail, footer, live, menuButton, themeButton, refreshButton, update };
}

export function OrchidRecordList(container, records, options = {}) {
  clear(container);
  const list = makeElement("div", { className: options.className || "orchid-record-list" });
  records.forEach((record) => {
    const item = makeElement("button", { type: "button", className: "orchid-record" }, [
      makeElement("strong", { textContent: record.title || record.name || "Без назви" }),
      makeElement("span", { textContent: record.subtitle || "" }),
    ]);
    if (options.onSelect) item.addEventListener("click", () => options.onSelect(record));
    list.append(item);
  });
  container.append(list);
  return list;
}
