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
    estimateValue.textContent = currency.format(total) + " сом";
    estimate.hidden = false;
  }

  arrival.addEventListener("change", renderEstimate);
  departure.addEventListener("change", renderEstimate);
  renderEstimate();

  const error = form.querySelector("[data-errors], [aria-invalid='true']");
  if (error) error.focus();
}
