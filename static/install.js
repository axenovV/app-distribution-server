const time = document.querySelector("time");
if (time) {
  time.textContent = new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(new Date(time.dateTime));
}

const toggle = document.getElementById("qr-toggle");
toggle.hidden = false;
toggle.addEventListener("click", () => {
  const opening = toggle.getAttribute("aria-expanded") !== "true";
  toggle.setAttribute("aria-expanded", String(opening));
  toggle.querySelector("span").textContent = opening ? "Скрыть QR-код" : "Показать QR-код";
});

const copy = document.getElementById("copy");
const feedback = document.getElementById("feedback");
const field = document.getElementById("url");
let timer;
copy.hidden = false;
copy.addEventListener("click", async () => {
  const link = location.origin + location.pathname;
  clearTimeout(timer);
  try {
    await navigator.clipboard.writeText(link);
    field.hidden = true;
    feedback.textContent = "Ссылка скопирована";
    timer = setTimeout(() => {
      feedback.textContent = "";
    }, 2500);
  } catch {
    feedback.textContent = "Скопируйте ссылку из поля";
    field.value = link;
    field.hidden = false;
    field.focus();
    field.select();
  }
});
