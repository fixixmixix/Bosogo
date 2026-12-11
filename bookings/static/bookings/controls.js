// Form controls in Bosogo style, added on top of the plain HTML that already works without JS:
// short drop-down lists become rows of choice buttons (real radio inputs), and paired
// arrival/departure date fields become one range calendar that knows which nights are taken.

(() => {
const lang = ["ky", "en"].includes(document.documentElement.lang) ? document.documentElement.lang : "ru";
const TEXT = {
  ru: {
    none: "Не выбрано",
    pick: "Выберите дату",
    busy: "Занято",
    selected: "Ваши даты",
    reset: "Сбросить",
    prev: "Предыдущий месяц",
    next: "Следующий месяц",
    jump: "Перейти к месяцу",
    pickStart: "Выберите дату заезда",
    pickEnd: "Теперь выберите дату выезда",
    missing: "Выберите даты в календаре.",
    nights: ["ночь", "ночи", "ночей"],
    today: "сегодня",
    takenNight: "ночь занята",
    unavailable: "недоступно",
  },
  ky: {
    none: "Тандалган жок",
    pick: "Күндү тандаңыз",
    busy: "Бош эмес",
    selected: "Сиздин күндөр",
    reset: "Тазалоо",
    prev: "Мурунку ай",
    next: "Кийинки ай",
    jump: "Айга өтүү",
    pickStart: "Келүү күнүн тандаңыз",
    pickEnd: "Эми кетүү күнүн тандаңыз",
    missing: "Календардан күндөрдү тандаңыз.",
    nights: ["түн", "түн", "түн"],
    today: "бүгүн",
    takenNight: "түнү бош эмес",
    unavailable: "жеткиликсиз",
  },
  en: {
    none: "Not chosen",
    pick: "Choose a date",
    busy: "Taken",
    selected: "Your dates",
    reset: "Clear",
    prev: "Previous month",
    next: "Next month",
    jump: "Go to month",
    pickStart: "Choose your check-in date",
    pickEnd: "Now choose your check-out date",
    missing: "Choose your dates in the calendar.",
    nights: ["night", "nights", "nights"],
    today: "today",
    takenNight: "night taken",
    unavailable: "unavailable",
  },
}[lang];

// ---------------------------------------------------------------------------------------------
// Choice buttons
// ---------------------------------------------------------------------------------------------

const MAX_CHOICES = 14;

function choiceButtons(select) {
  if (select.multiple || select.size > 1 || select.options.length > MAX_CHOICES || select.closest("[data-keep-select]")) return;
  const options = [...select.options].filter((option) => !(option.value === "" && select.required));
  if (!options.length) return;

  const group = document.createElement("div");
  group.className = "choice-chips";
  group.setAttribute("role", "radiogroup");
  const label = select.id && document.querySelector(`label[for="${CSS.escape(select.id)}"]`);
  if (label) {
    label.id ||= select.id + "-label";
    group.setAttribute("aria-labelledby", label.id);
    label.removeAttribute("for");
    label.addEventListener("click", () => (group.querySelector("input:checked") || group.querySelector("input")).focus());
  }
  if (select.getAttribute("aria-invalid") === "true") group.setAttribute("aria-invalid", "true");
  const describedBy = select.getAttribute("aria-describedby");
  if (describedBy) group.setAttribute("aria-describedby", describedBy);

  const onlyOne = select.required && options.length === 1;
  options.forEach((option, index) => {
    const chip = document.createElement("label");
    chip.className = "choice-chip";
    const input = document.createElement("input");
    input.type = "radio";
    input.name = select.name;
    input.value = option.value;
    input.id = `${select.id || select.name}_${index}`;
    input.required = select.required;
    input.disabled = option.disabled || select.disabled;
    input.checked = onlyOne || (option.selected && !(option.value === "" && select.required && !select.value));
    if (index === 0 && select.id) input.dataset.selectId = select.id;
    const text = document.createElement("span");
    text.textContent = /^-+$/.test(option.text.trim()) ? TEXT.none : option.text;
    chip.append(input, text);
    group.append(chip);
  });
  select.replaceWith(group);
}

function enhanceChoices(root = document) {
  for (const select of root.querySelectorAll("form select")) choiceButtons(select);
  // Lists Django already renders as radios or checkboxes get the same look.
  for (const box of root.querySelectorAll("form div[id^='id_']")) {
    const inputs = box.querySelectorAll(":scope > div > label > input:is([type='radio'], [type='checkbox'])");
    if (!inputs.length) continue;
    box.classList.add("choice-chips");
    if (inputs[0].type === "checkbox") box.classList.add("is-multiple");
    for (const input of inputs) input.parentElement.classList.add("choice-chip");
  }
}

enhanceChoices();

// ---------------------------------------------------------------------------------------------
// Range calendar
// ---------------------------------------------------------------------------------------------

const DAY = 86_400_000;
const toKey = (ms) => new Date(ms).toISOString().slice(0, 10);
function parseDay(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value || "")) return null;
  const ms = Date.parse(value + "T00:00:00Z");
  return Number.isFinite(ms) ? ms : null;
}
const utc = { timeZone: "UTC" };
// Browsers ship no Kyrgyz calendar names, so Kyrgyz dates are spelled out here.
const KY = {
  months: ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"],
  short: ["янв.", "фев.", "мар.", "апр.", "май", "июн.", "июл.", "авг.", "сен.", "окт.", "ноя.", "дек."],
  days: ["жекшемби", "дүйшөмбү", "шейшемби", "шаршемби", "бейшемби", "жума", "ишемби"],
  dayShort: ["жек", "дүй", "шей", "шар", "бей", "жум", "ише"],
};
const part = (ms) => { const d = new Date(ms); return { y: d.getUTCFullYear(), m: d.getUTCMonth(), d: d.getUTCDate(), w: d.getUTCDay() }; };
const intl = (options) => new Intl.DateTimeFormat(lang, { ...utc, ...options });
const ruEnd = intl({ weekday: "short", day: "numeric", month: "short" });
const ruFull = intl({ weekday: "long", day: "numeric", month: "long", year: "numeric" });
const ruMonth = intl({ month: "long" });
const ruRange = intl({ day: "numeric", month: "long" });
const ruWeekday = intl({ weekday: "short" });
const fmt = lang === "ky" ? {
  end: (ms) => { const p = part(ms); return `${KY.dayShort[p.w]}, ${p.d}-${KY.short[p.m]}`; },
  full: (ms) => { const p = part(ms); return `${KY.days[p.w]}, ${p.d}-${KY.months[p.m]} ${p.y}-ж.`; },
  month: (ms) => KY.months[part(ms).m],
  range: (a, b) => {
    const x = part(a);
    const y = part(b);
    return x.m === y.m ? `${x.d}–${y.d}-${KY.months[y.m]}` : `${x.d}-${KY.months[x.m]} – ${y.d}-${KY.months[y.m]}`;
  },
  weekday: (ms) => KY.dayShort[part(ms).w],
} : {
  end: (ms) => ruEnd.format(ms),
  full: (ms) => ruFull.format(ms),
  month: (ms) => ruMonth.format(ms),
  range: (a, b) => ruRange.formatRange(a, b),
  weekday: (ms) => ruWeekday.format(ms),
};
const plural = new Intl.PluralRules(lang);
const nightsText = (count) => `${count} ${TEXT.nights[{ one: 0, few: 1 }[plural.select(count)] ?? 2]}`;
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const monthStart = (ms) => { const d = new Date(ms); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1); };
const addMonths = (ms, count) => { const d = new Date(ms); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + count, 1); };
const todayKey = (() => {
  const now = new Date();
  return Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
})();

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function rangeCalendar(form, start, end) {
  const pair = start.closest(".date-pair");
  const startField = pair || start.closest(".field");
  const endField = pair || end.closest(".field");
  if (!startField || !endField) return;

  const availability = document.getElementById(form.dataset.availability || "");
  const data = availability ? JSON.parse(availability.textContent) : { busy: [] };
  let busy = new Set(data.busy || []);
  const chosenSet = () => {
    const value = form.querySelector(`input[name="${data.field}"]:checked`)?.value ?? form.elements[data.field]?.value ?? "";
    return new Set(data.sets[value] || []);
  };
  if (data.sets) busy = chosenSet();
  const minDay = parseDay(start.min) ?? null;
  const maxDay = parseDay(data.until) ?? null;
  const labelOf = (input) => (document.querySelector(`label[for="${CSS.escape(input.id)}"]`)?.textContent || "").trim();
  const words = {
    start: labelOf(start),
    end: labelOf(end),
    pickStart: form.dataset.pickStart || TEXT.pickStart,
    pickEnd: form.dataset.pickEnd || TEXT.pickEnd,
  };

  let from = parseDay(start.value);
  let to = parseDay(end.value);
  if (from !== null && to !== null && to <= from) to = null;
  let active = from === null || to !== null ? "start" : "end";
  let preview = null;
  let first = monthStart(from ?? Math.max(todayKey, minDay ?? todayKey));
  let focusDay = from ?? Math.max(todayKey, minDay ?? todayKey);
  let months = 1;

  // --- markup ---
  const root = el("div", "date-picker");
  root.setAttribute("role", "group");
  if (words.start && words.end) root.setAttribute("aria-label", `${words.start} — ${words.end}`);
  const ends = el("div", "date-picker-ends");
  const endButton = (key) => {
    const button = el("button", "date-end");
    button.type = "button";
    button.dataset.end = key;
    button.append(el("span", "date-end-label", words[key]), el("strong", "date-end-value"));
    button.addEventListener("click", () => {
      active = key;
      if (key === "end" && from === null) active = "start";
      focusDay = (active === "start" ? from : to) ?? focusDay;
      render();
      focusCurrent();
    });
    return button;
  };
  const startButton = endButton("start");
  const finishButton = endButton("end");
  ends.append(startButton, el("span", "date-end-arrow", "→"), finishButton);
  ends.lastChild.previousSibling.setAttribute("aria-hidden", "true");

  const errors = el("div", "date-picker-errors");
  for (const list of new Set([...startField.querySelectorAll(".errorlist"), ...endField.querySelectorAll(".errorlist")])) {
    errors.append(list);
  }
  const invalid = start.getAttribute("aria-invalid") === "true" || end.getAttribute("aria-invalid") === "true";
  if (invalid) root.dataset.invalid = "";

  const head = el("div", "date-picker-head");
  const prev = el("button", "date-nav", "‹");
  const next = el("button", "date-nav", "›");
  for (const [button, label] of [[prev, TEXT.prev], [next, TEXT.next]]) {
    button.type = "button";
    button.setAttribute("aria-label", label);
  }
  const titles = el("div", "date-picker-titles");
  titles.setAttribute("aria-live", "polite");
  head.append(prev, titles, next);
  // A month list jumps straight to any month of the bookable year, instead of tapping › many times.
  const jumpRow = el("label", "date-jump-row");
  const jump = el("select", "date-jump");
  jumpRow.append(el("span", "date-jump-label", TEXT.jump), jump);
  const monthsBox = el("div", "date-picker-months");
  const foot = el("div", "date-picker-foot");
  const status = el("p", "date-picker-status");
  status.setAttribute("aria-live", "polite");
  const reset = el("button", "date-reset", TEXT.reset);
  reset.type = "button";
  foot.append(status, reset);
  const legend = el("p", "date-legend");
  legend.setAttribute("aria-hidden", "true");
  legend.append(el("span", "date-legend-item is-selected", TEXT.selected));
  if (busy.size || data.sets) legend.append(el("span", "date-legend-item is-busy", TEXT.busy));

  const keep = el("div");
  keep.hidden = true;
  for (const input of [start, end]) {
    input.dataset.required = input.required ? "1" : "";
    input.required = false;
    input.type = "hidden";
    keep.append(input);
  }
  root.append(ends, errors, jumpRow, head, monthsBox, foot, legend, keep);
  startField.replaceWith(root);
  if (endField !== startField) endField.remove();

  // --- rules ---
  const isBusy = (day) => busy.has(toKey(day));
  const outOfRange = (day) => (minDay !== null && day < minDay) || (maxDay !== null && day > maxDay);
  function rangeFree(a, b) {
    for (let day = a; day < b; day += DAY) if (isBusy(day)) return false;
    return true;
  }
  function canStart(day) {
    return !outOfRange(day) && !isBusy(day) && (maxDay === null || day < maxDay);
  }
  function canEnd(day) {
    return from !== null && day > from && !outOfRange(day) && rangeFree(from, day);
  }
  const choosingEnd = () => active === "end" && from !== null;
  const usable = (day) => (choosingEnd() && day > from ? canEnd(day) : canStart(day));

  function choose(day) {
    if (choosingEnd() && day > from) {
      if (!canEnd(day)) return;
      to = day;
      active = "start";
    } else {
      if (!canStart(day)) return;
      from = day;
      if (to !== null && (to <= from || !rangeFree(from, to))) to = null;
      active = "end";
    }
    focusDay = day;
    preview = null;
    sync();
    render();
    focusCurrent();
  }

  function sync() {
    const values = [[start, from], [end, to]];
    for (const [input, value] of values) {
      const text = value === null ? "" : toKey(value);
      if (input.value !== text) {
        input.value = text;
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    if (from !== null && to !== null) {
      delete root.dataset.invalid;
      errors.replaceChildren();
    }
  }

  // --- drawing ---
  const weekdays = Array.from({ length: 7 }, (_, i) => fmt.weekday(Date.UTC(2024, 0, 1 + i)));

  function dayButton(day) {
    const button = el("button", "date-day", String(new Date(day).getUTCDate()));
    button.type = "button";
    button.dataset.day = String(day);
    const weekday = new Date(day).getUTCDay();
    const states = [];
    if (day === todayKey) { button.classList.add("is-today"); states.push(TEXT.today); }
    if (weekday === 5 || weekday === 6) button.classList.add("is-weekend");
    if (isBusy(day)) { button.classList.add("is-busy"); states.push(TEXT.takenNight); }
    const isEdge = day === from || day === to;
    if (day === from) button.classList.add("is-start");
    if (day === to) button.classList.add("is-end");
    const last = to ?? preview;
    if (from !== null && last !== null && day > from && day < last) button.classList.add(to !== null ? "in-range" : "in-preview");
    if (from !== null && to === null && preview !== null && day === preview) button.classList.add("is-preview-end");
    if (from !== null && (to ?? preview) !== null) button.classList.add("has-range");
    const ok = usable(day);
    if (!ok && !isEdge) {
      button.disabled = true;
      if (!isBusy(day)) states.push(TEXT.unavailable);
    }
    button.setAttribute("aria-pressed", String(isEdge));
    button.setAttribute("aria-label", [capital(fmt.full(day)), ...states].join(", "));
    button.tabIndex = day === focusDay ? 0 : -1;
    return button;
  }

  function monthBlock(month) {
    const block = el("section", "date-month");
    const title = `${capital(fmt.month(month))} ${new Date(month).getUTCFullYear()}`;
    block.setAttribute("aria-label", title);
    block.append(el("p", "date-month-title", title));
    const grid = el("div", "date-grid");
    for (const name of weekdays) grid.append(el("span", "date-weekday", name));
    const offset = (new Date(month).getUTCDay() + 6) % 7;
    for (let i = 0; i < offset; i += 1) grid.append(el("span", "date-blank"));
    for (let day = month; new Date(day).getUTCMonth() === new Date(month).getUTCMonth(); day += DAY) grid.append(dayButton(day));
    block.append(grid);
    return block;
  }

  function render() {
    months = root.clientWidth >= 600 ? 2 : 1;
    root.dataset.months = String(months);
    const minMonth = monthStart(minDay ?? todayKey);
    if (minDay !== null || maxDay !== null) first = Math.max(first, minMonth);
    if (maxDay !== null) first = Math.min(first, addMonths(monthStart(maxDay), 1 - months));
    monthsBox.replaceChildren(...Array.from({ length: months }, (_, i) => monthBlock(addMonths(first, i))));
    const lastMonth = monthStart(maxDay ?? addMonths(monthStart(todayKey), 12));
    const options = [];
    for (let month = minMonth; month <= addMonths(lastMonth, 1 - months); month = addMonths(month, 1)) {
      const option = el("option", "", `${capital(fmt.month(month))} ${new Date(month).getUTCFullYear()}`);
      option.value = String(month);
      option.selected = month === first;
      options.push(option);
    }
    jump.replaceChildren(...options);
    titles.textContent = Array.from({ length: months }, (_, i) => monthsBox.children[i].getAttribute("aria-label")).join(" · ");
    prev.disabled = first <= minMonth && (minDay !== null || first <= monthStart(todayKey));
    next.disabled = maxDay !== null && addMonths(first, months) > maxDay;

    root.dataset.active = active;
    startButton.setAttribute("aria-pressed", String(active === "start"));
    finishButton.setAttribute("aria-pressed", String(active === "end"));
    finishButton.disabled = from === null;
    startButton.querySelector(".date-end-value").textContent = from === null ? TEXT.pick : capital(fmt.end(from));
    finishButton.querySelector(".date-end-value").textContent = to === null ? TEXT.pick : capital(fmt.end(to));
    startButton.classList.toggle("is-empty", from === null);
    finishButton.classList.toggle("is-empty", to === null);

    if (from !== null && to !== null) {
      status.textContent = `${nightsText((to - from) / DAY)} · ${fmt.range(from, to)}`;
      status.classList.add("is-done");
    } else {
      status.textContent = active === "end" && from !== null ? words.pickEnd : words.pickStart;
      status.classList.remove("is-done");
    }
    reset.hidden = from === null;
  }

  function focusCurrent() {
    const target = monthsBox.querySelector(`[data-day="${focusDay}"]`);
    if (target && !target.disabled) target.focus({ preventScroll: true });
  }

  function moveFocus(day) {
    focusDay = day;
    const lastShown = addMonths(first, months) - DAY;
    if (day < first) first = monthStart(day);
    else if (day > lastShown) first = addMonths(monthStart(day), 1 - months);
    render();
    const target = monthsBox.querySelector(`[data-day="${focusDay}"]`);
    if (target) {
      target.tabIndex = 0;
      if (target.disabled) {
        target.disabled = false;
        target.setAttribute("aria-disabled", "true");
        target.dataset.locked = "";
      }
      target.focus({ preventScroll: true });
    }
  }

  // --- events ---
  jump.addEventListener("change", () => {
    first = Number(jump.value);
    render();
  });
  monthsBox.addEventListener("click", (event) => {
    const button = event.target.closest(".date-day");
    if (!button || button.dataset.locked !== undefined) return;
    choose(Number(button.dataset.day));
  });
  monthsBox.addEventListener("pointerover", (event) => {
    if (!choosingEnd()) return;
    const button = event.target.closest(".date-day");
    const day = button ? Number(button.dataset.day) : null;
    const next = day !== null && day > from && canEnd(day) ? day : null;
    if (next === preview) return;
    preview = next;
    for (const node of monthsBox.querySelectorAll(".date-day")) {
      const value = Number(node.dataset.day);
      node.classList.toggle("in-preview", preview !== null && value > from && value < preview);
      node.classList.toggle("is-preview-end", preview !== null && value === preview);
      node.classList.toggle("has-range", preview !== null || to !== null);
    }
  });
  monthsBox.addEventListener("pointerleave", () => {
    if (preview === null) return;
    preview = null;
    for (const node of monthsBox.querySelectorAll(".in-preview, .is-preview-end")) node.classList.remove("in-preview", "is-preview-end");
  });
  monthsBox.addEventListener("keydown", (event) => {
    const button = event.target.closest(".date-day");
    if (!button) return;
    const day = Number(button.dataset.day);
    const steps = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };
    if (event.key in steps) moveFocus(day + steps[event.key] * DAY);
    else if (event.key === "PageUp") moveFocus(Date.UTC(new Date(day).getUTCFullYear(), new Date(day).getUTCMonth() - 1, Math.min(new Date(day).getUTCDate(), 28)));
    else if (event.key === "PageDown") moveFocus(Date.UTC(new Date(day).getUTCFullYear(), new Date(day).getUTCMonth() + 1, Math.min(new Date(day).getUTCDate(), 28)));
    else if (event.key === "Home") moveFocus(day - ((new Date(day).getUTCDay() + 6) % 7) * DAY);
    else if (event.key === "End") moveFocus(day + (6 - ((new Date(day).getUTCDay() + 6) % 7)) * DAY);
    else return;
    event.preventDefault();
  });
  // Quick date chips write both inputs, then ask the calendar to show the new range.
  form.addEventListener("bosogo:dates", () => {
    from = parseDay(start.value);
    to = parseDay(end.value);
    if (from !== null && to !== null && to <= from) to = null;
    active = "start";
    preview = null;
    if (from !== null) {
      first = monthStart(from);
      focusDay = from;
    }
    sync();
    render();
  });
  if (data.sets) {
    // Owner forms: the taken nights follow the cottage picked above the calendar.
    form.addEventListener("change", (event) => {
      if (event.target.name !== data.field) return;
      busy = chosenSet();
      if (from !== null && isBusy(from)) {
        from = null;
        to = null;
        active = "start";
      } else if (from !== null && to !== null && !rangeFree(from, to)) {
        to = null;
        active = "end";
      }
      sync();
      render();
    });
  }
  prev.addEventListener("click", () => { first = addMonths(first, -1); render(); });
  next.addEventListener("click", () => { first = addMonths(first, 1); render(); });
  reset.addEventListener("click", () => {
    from = null;
    to = null;
    active = "start";
    sync();
    render();
    startButton.focus();
  });
  form.addEventListener("submit", (event) => {
    if (from !== null && to !== null) return;
    if (!start.dataset.required && !end.dataset.required && from === null && to === null) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    status.textContent = TEXT.missing;
    status.classList.remove("is-done");
    root.dataset.invalid = "";
    root.scrollIntoView({ block: "center", behavior: "smooth" });
    (from === null ? startButton : finishButton).focus({ preventScroll: true });
  }, true);
  new ResizeObserver(() => {
    const wanted = root.clientWidth >= 600 ? 2 : 1;
    if (wanted !== months) render();
  }).observe(root);

  render();
  root.dataset.ready = "";
  return root;
}

for (const form of document.querySelectorAll("form")) {
  const pairs = [["check_in", "check_out"]];
  for (const [a, b] of pairs) {
    const start = form.elements[a];
    const end = form.elements[b];
    if (start?.type === "date" && end?.type === "date") rangeCalendar(form, start, end);
  }
}

// ---------------------------------------------------------------------------------------------
// Cabinet "More" sheet on phones: a <details> that already opens and closes without JS. Here it
// also closes on Escape and keeps the page behind it from scrolling.
// ---------------------------------------------------------------------------------------------

for (const sheet of document.querySelectorAll("[data-sheet]")) {
  const summary = sheet.querySelector("summary");
  sheet.addEventListener("toggle", () => document.documentElement.classList.toggle("sheet-open", sheet.open));
  sheet.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !sheet.open) return;
    sheet.open = false;
    summary.focus();
  });
}
})();
