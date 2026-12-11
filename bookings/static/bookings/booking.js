const form = document.querySelector(".booking-form");

if (form) {
  const arrival = form.elements.check_in;
  const departure = form.elements.check_out;
  const estimate = form.querySelector("[data-estimate]");
  const estimateValue = form.querySelector("[data-estimate-value]");
  const weekdayPrice = Number(form.dataset.weekdayPrice);
  const weekendPrice = Number(form.dataset.weekendPrice);
  const day = 24 * 60 * 60 * 1000;
  const currency = new Intl.NumberFormat(document.documentElement.lang || "ru");
  const nightsLabel = form.querySelector("[data-estimate-nights]");
  const nightWords = (form.dataset.nights || "").split("|");
  const plural = new Intl.PluralRules(document.documentElement.lang || "ru");

  function nightsText(count) {
    const index = { one: 0, few: 1, many: 2 }[plural.select(count)] ?? 2;
    return count + " " + (nightWords[index] || nightWords[0] || "");
  }

  const dayValue = (input) => (/^\d{4}-\d{2}-\d{2}$/.test(input.value) ? Date.parse(input.value + "T00:00:00Z") : NaN);

  function renderEstimate() {
    if (arrival.type === "date") {
      departure.min = Number.isFinite(dayValue(arrival))
        ? new Date(dayValue(arrival) + day).toISOString().slice(0, 10)
        : departure.getAttribute("data-initial-min");
    }
    const nights = (dayValue(departure) - dayValue(arrival)) / day;
    if (!Number.isFinite(nights) || nights <= 0) {
      estimate.hidden = true;
      return;
    }

    const firstDay = new Date(dayValue(arrival)).getUTCDay();
    let weekendNights = Math.floor(nights / 7) * 2;
    for (let offset = 0; offset < nights % 7; offset += 1) {
      const weekday = (firstDay + offset) % 7;
      if (weekday === 5 || weekday === 6) weekendNights += 1;
    }

    const total = (nights - weekendNights) * weekdayPrice + weekendNights * weekendPrice;
    const text = currency.format(total) + " " + (form.dataset.currency || "сом");
    if (estimateValue.textContent !== text && !estimate.hidden) {
      estimateValue.classList.remove("is-updating");
      void estimateValue.offsetWidth;
      estimateValue.classList.add("is-updating");
    }
    estimateValue.textContent = text;
    if (nightsLabel) nightsLabel.textContent = nightsText(nights);
    estimate.hidden = false;
  }

  // Guests: wrap the number input in − and + buttons. Without JS it stays a plain number field.
  const guests = form.querySelector("[data-stepper] input[type='number']");
  if (guests) {
    const box = document.createElement("span");
    box.className = "stepper";
    const less = document.createElement("button");
    const more = document.createElement("button");
    for (const [button, sign, label] of [[less, "−", form.dataset.less], [more, "+", form.dataset.more]]) {
      button.type = "button";
      button.className = "stepper-button";
      button.textContent = sign;
      button.setAttribute("aria-label", label || sign);
    }
    guests.replaceWith(box);
    box.append(less, guests, more);
    guests.inputMode = "numeric";
    if (!guests.value) guests.placeholder = "1";
    const min = Number(guests.min) || 1;
    const max = Number(guests.max) || 99;
    const sync = () => {
      const value = Number(guests.value) || 0;
      less.disabled = value <= min;
      more.disabled = value >= max;
    };
    const step = (delta) => {
      const value = Number(guests.value) || (delta > 0 ? min - 1 : min);
      guests.value = String(Math.min(max, Math.max(min, value + delta)));
      guests.dispatchEvent(new Event("change", { bubbles: true }));
      sync();
    };
    less.addEventListener("click", () => step(-1));
    more.addEventListener("click", () => step(1));
    guests.addEventListener("input", sync);
    sync();
  }

  departure.dataset.initialMin = departure.min;
  arrival.addEventListener("change", renderEstimate);
  departure.addEventListener("change", renderEstimate);
  renderEstimate();

  // Optional service: the time fields only matter once a service is picked. Picking one
  // suggests an evening slot on the arrival day, which the guest can change.
  for (const prefix of ["service", "second_service"]) {
    const times = form.querySelector(`[data-service-times="${prefix}"]`);
    const startTime = form.elements[`${prefix}_start`];
    const endTime = form.elements[`${prefix}_end`];
    if (!times || !startTime || !endTime) continue;
    const choice = () => form.querySelector(`input[name="${prefix}_resource"]:checked`)?.value
      ?? form.elements[`${prefix}_resource`]?.value ?? "";
    const suggest = () => {
      if (!arrival.value) return;
      startTime.value = arrival.value + "T18:00";
      endTime.value = arrival.value + "T20:00";
      times.dataset.suggested = "";
    };
    const showTimes = (picking) => {
      const picked = choice() !== "";
      if (picking && !picked) {
        startTime.value = "";
        endTime.value = "";
        delete times.dataset.suggested;
      }
      if (picked && !startTime.value && !endTime.value) suggest();
      times.hidden = !(picked || startTime.value || endTime.value || times.querySelector(".errorlist"));
    };
    for (const input of [startTime, endTime]) {
      input.addEventListener("input", () => delete times.dataset.suggested);
    }
    form.addEventListener("change", (event) => {
      if (event.target.name === `${prefix}_resource`) showTimes(true);
      if (event.target === arrival && times.dataset.suggested !== undefined && choice() !== "") suggest();
    });
    showTimes(false);
  }

  const error = form.querySelector("[data-errors], [aria-invalid='true']:not([type='hidden'])")
    || (form.querySelector(".date-picker[data-invalid]") && form.querySelector(".date-picker .date-end"));
  if (error) error.focus();
}

// Show that a submit is in progress and block double submits on every form.
for (const busyForm of document.querySelectorAll("form[method='post']")) {
  busyForm.addEventListener("submit", (event) => {
    const button = event.submitter;
    if (!button || !button.classList.contains("button")) return;
    if (busyForm.dataset.submitting) {
      event.preventDefault();
      return;
    }
    busyForm.dataset.submitting = "1";
    window.setTimeout(() => button.setAttribute("aria-busy", "true"), 0);
    window.addEventListener("pageshow", () => {
      delete busyForm.dataset.submitting;
      button.removeAttribute("aria-busy");
    }, { once: true });
  });
}

for (const group of document.querySelectorAll("[data-copy-group]")) {
  const field = group.querySelector("[data-copy-value]");
  const button = group.querySelector("[data-copy-button]");
  const status = group.querySelector("[data-copy-status]");

  button.hidden = false;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(field.value);
      status.textContent = group.dataset.copySuccess ?? "Ссылка скопирована.";
    } catch {
      field.focus();
      field.select();
      status.textContent = group.dataset.copyFallback ?? "Ссылка выделена. Скопируйте её вручную.";
    }
  });
}

// On phones the system share sheet sends the storefront link straight to WhatsApp, Telegram or Instagram.
if (navigator.share) {
  for (const button of document.querySelectorAll("[data-share-button]")) {
    const field = button.closest("[data-copy-group]")?.querySelector("[data-copy-value]");
    if (!field) continue;
    button.hidden = false;
    button.addEventListener("click", async () => {
      try {
        await navigator.share({ title: button.dataset.shareTitle, url: field.value });
      } catch {
        // Closing the share sheet is not an error worth showing.
      }
    });
  }
}

const countdown = document.querySelector("[data-hold-ms]");

if (countdown) {
  const clock = countdown.querySelector("[data-hold-time]");
  const total = Number(countdown.dataset.holdMs);
  const end = performance.now() + total;
  const full = Math.max(total, 30 * 60 * 1000);
  const interval = window.setInterval(updateCountdown, 250);

  function updateCountdown() {
    const seconds = Math.max(0, Math.ceil((end - performance.now()) / 1000));
    if (seconds === 0) {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", updateCountdown);
      window.location.reload();
      return;
    }
    countdown.style.setProperty("--hold-left", String(Math.min(1, (seconds * 1000) / full)));
    if (seconds <= 300) countdown.dataset.low = "";
    const minutes = String(Math.floor(seconds / 60)).padStart(2, "0");
    clock.textContent = minutes + ":" + String(seconds % 60).padStart(2, "0");
    countdown.hidden = false;
  }

  document.addEventListener("visibilitychange", updateCountdown);
  updateCountdown();
}

// Photo gallery: the track scrolls natively (swipe, trackpad); buttons, dots, arrow keys
// and the caption follow the slide closest to the centre.
for (const gallery of document.querySelectorAll("[data-gallery]")) {
  const track = gallery.querySelector("[data-gallery-track]");
  const slides = [...track.children];
  const prev = gallery.querySelector("[data-gallery-prev]");
  const next = gallery.querySelector("[data-gallery-next]");
  const caption = gallery.querySelector("[data-gallery-caption]");
  const count = gallery.querySelector("[data-gallery-count]");
  const dotBox = gallery.querySelector("[data-gallery-dots]");
  const dots = [...dotBox.children];
  const still = window.matchMedia("(prefers-reduced-motion: reduce)");
  let current = -1;

  function show(index) {
    index = Math.max(0, Math.min(slides.length - 1, index));
    track.scrollTo({ left: slides[index].offsetLeft - track.offsetLeft, behavior: still.matches ? "auto" : "smooth" });
  }

  function mark(index) {
    if (index === current) return;
    current = index;
    slides.forEach((slide, i) => slide.classList.toggle("is-current", i === index));
    dots.forEach((dot, i) => dot.setAttribute("aria-current", String(i === index)));
    caption.textContent = slides[index].dataset.caption;
    count.textContent = (index + 1) + " / " + slides.length;
    prev.disabled = index === 0;
    next.disabled = index === slides.length - 1;
  }

  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) mark(slides.indexOf(entry.target));
    }
  }, { root: track, threshold: 0.6 });
  slides.forEach((slide) => observer.observe(slide));

  prev.addEventListener("click", () => show(current - 1));
  next.addEventListener("click", () => show(current + 1));
  dots.forEach((dot, i) => {
    dot.tabIndex = -1;
    dot.addEventListener("click", () => show(i));
  });
  track.addEventListener("keydown", (event) => {
    if (event.key === "ArrowRight") show(current + 1);
    else if (event.key === "ArrowLeft") show(current - 1);
    else return;
    event.preventDefault();
  });

  // Warm the next photo once the page has settled, so the first swipe never shows a blank frame.
  window.addEventListener("load", () => {
    const img = slides[1] && slides[1].querySelector("img");
    if (img) img.loading = "eager";
  }, { once: true });

  mark(0);
  gallery.querySelector("[data-gallery-bar]").hidden = false;
  dotBox.hidden = false;
  gallery.dataset.ready = "";
}

// Storefront: one tap on a free weekend fills both dates.
for (const box of document.querySelectorAll("[data-quick-dates]")) {
  const form = box.closest("form");
  const start = form?.elements.check_in;
  const end = form?.elements.check_out;
  if (!start || !end) continue;
  const mark = () => {
    for (const chip of box.querySelectorAll(".quick-date")) {
      chip.setAttribute("aria-pressed", String(chip.dataset.checkIn === start.value && chip.dataset.checkOut === end.value));
    }
  };
  box.addEventListener("click", (event) => {
    const chip = event.target.closest(".quick-date");
    if (!chip) return;
    for (const [input, value] of [[start, chip.dataset.checkIn], [end, chip.dataset.checkOut]]) {
      input.value = value;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }
    form.dispatchEvent(new Event("bosogo:dates"));
    mark();
  });
  form.addEventListener("change", mark);
  box.hidden = false;
  mark();
}

// Storefront: guests send the cottage to friends; without a share sheet the link is copied.
for (const button of document.querySelectorAll("[data-page-share]")) {
  const status = button.parentElement.querySelector("[data-page-share-status]");
  const url = document.querySelector("link[rel=canonical]")?.href || window.location.href.split("?")[0];
  if (!navigator.share && !navigator.clipboard) continue;
  button.hidden = false;
  button.addEventListener("click", async () => {
    if (navigator.share) {
      try {
        await navigator.share({ title: button.dataset.shareTitle, url });
      } catch {
        // The guest closed the share sheet.
      }
      return;
    }
    try {
      await navigator.clipboard.writeText(url);
      if (status) status.textContent = button.dataset.copied;
    } catch {
      window.prompt(button.textContent.trim(), url);
    }
  });
}

// Selects that only navigate (calendar month) apply at once; the button stays for no-JS use.
for (const select of document.querySelectorAll("[data-autosubmit]")) {
  const form = select.form;
  form?.querySelector("[data-autosubmit-button]")?.setAttribute("hidden", "");
  select.addEventListener("change", () => form?.requestSubmit());
}

// Owner calendar: open with today in view instead of the first day of the month.
const todayColumn = document.querySelector(".calendar-scroll .calendar-head[aria-current='date']");
if (todayColumn) {
  const box = todayColumn.closest(".calendar-scroll");
  const name = box.querySelector(".calendar-corner");
  // The column to the left of today stays visible, so a stay that started yesterday reads correctly.
  box.scrollLeft = Math.max(0, todayColumn.offsetLeft - (name?.offsetWidth || 0) - todayColumn.offsetWidth);
}

// Year calendar: keep the chosen object visible in its list (a sideways row on a phone, a column on a computer).
const chosenObject = document.querySelector(".year-objects [aria-current]");
if (chosenObject) {
  const list = chosenObject.closest(".year-objects");
  const item = chosenObject.getBoundingClientRect();
  const box = list.getBoundingClientRect();
  list.scrollLeft += item.left - box.left - 16;
  list.scrollTop += item.top - box.top - 16;
}

// A hint that can be closed for good on this device (the first-time help banner).
for (const box of document.querySelectorAll("[data-dismiss-key]")) {
  const key = box.dataset.dismissKey;
  let closed = false;
  try { closed = localStorage.getItem(key) === "1"; } catch { /* private mode */ }
  if (closed) continue;
  box.hidden = false;
  box.querySelector("[data-dismiss]")?.addEventListener("click", () => {
    box.hidden = true;
    try { localStorage.setItem(key, "1"); } catch { /* private mode */ }
  });
}
