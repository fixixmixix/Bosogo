const form = document.querySelector(".booking-form");

if (form) {
  const arrival = form.elements.check_in;
  const departure = form.elements.check_out;
  const estimate = form.querySelector("[data-estimate]");
  const estimateValue = form.querySelector("[data-estimate-value]");
  const weekdayPrice = Number(form.dataset.weekdayPrice);
  const weekendPrice = Number(form.dataset.weekendPrice);
  const day = 24 * 60 * 60 * 1000;
  const currency = new Intl.NumberFormat("ru");

  function renderEstimate() {
    departure.min = Number.isFinite(arrival.valueAsNumber)
      ? new Date(arrival.valueAsNumber + day).toISOString().slice(0, 10)
      : departure.getAttribute("data-initial-min");
    const nights = (departure.valueAsNumber - arrival.valueAsNumber) / day;
    if (!Number.isFinite(nights) || nights <= 0) {
      estimate.hidden = true;
      return;
    }

    const firstDay = new Date(arrival.valueAsNumber).getUTCDay();
    let weekendNights = Math.floor(nights / 7) * 2;
    for (let offset = 0; offset < nights % 7; offset += 1) {
      const weekday = (firstDay + offset) % 7;
      if (weekday === 5 || weekday === 6) weekendNights += 1;
    }

    const total = (nights - weekendNights) * weekdayPrice + weekendNights * weekendPrice;
    estimateValue.textContent = currency.format(total) + " " + (form.dataset.currency || "сом");
    estimate.hidden = false;
  }

  departure.dataset.initialMin = departure.min;
  arrival.addEventListener("change", renderEstimate);
  departure.addEventListener("change", renderEstimate);
  renderEstimate();

  const error = form.querySelector("[data-errors], [aria-invalid='true']");
  if (error) error.focus();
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

const countdown = document.querySelector("[data-hold-ms]");

if (countdown) {
  const clock = countdown.querySelector("[data-hold-time]");
  const end = performance.now() + Number(countdown.dataset.holdMs);
  const interval = window.setInterval(updateCountdown, 250);

  function updateCountdown() {
    const seconds = Math.max(0, Math.ceil((end - performance.now()) / 1000));
    if (seconds === 0) {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", updateCountdown);
      window.location.reload();
      return;
    }
    const minutes = String(Math.floor(seconds / 60)).padStart(2, "0");
    clock.textContent = minutes + ":" + String(seconds % 60).padStart(2, "0");
    countdown.hidden = false;
  }

  document.addEventListener("visibilitychange", updateCountdown);
  updateCountdown();
}
