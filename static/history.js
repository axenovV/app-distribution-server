const historyPanel = document.getElementById("history");
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
});

function showMessage(title, text) {
  const heading = document.createElement("h1");
  const description = document.createElement("p");
  heading.textContent = title;
  description.textContent = text;
  historyPanel.replaceChildren(heading, description);
  document.title = "История сборок";
}

let currentRequest;
async function loadHistory() {
  currentRequest?.abort();
  currentRequest = new AbortController();
  const { signal } = currentRequest;
  const key = location.hash.slice(1);
  const unavailable = () => showMessage(
    "Ссылка недоступна", "Проверьте, что скопировали ссылку целиком, или запросите новую у команды."
  );
  if (!/^[a-f0-9]{64}\.[A-Za-z0-9_-]{43}$/.test(key)) {
    unavailable();
    return;
  }
  showMessage("Загружаем сборки…", "");
  try {
    const response = await fetch("/api/history", {
      headers: { Authorization: "Bearer " + key }, signal, cache: "no-store", redirect: "error",
    });
    if (response.status === 404) {
      unavailable();
      return;
    }
    if (!response.ok || !response.headers.get("content-type")?.startsWith("text/html")) {
      throw new Error();
    }
    // Same-origin, server-rendered Jinja template with escaped build metadata.
    const html = await response.text();
    if (signal.aborted) {
      return;
    }
    historyPanel.innerHTML = html;
    for (const time of historyPanel.querySelectorAll("time")) {
      time.textContent = dateFormat.format(new Date(time.dateTime));
    }
    const app = historyPanel.querySelector(".app h1");
    if (app) {
      document.title = app.textContent + " · История сборок";
    }
  } catch {
    if (!signal.aborted) {
      showMessage("История временно недоступна", "Обновите страницу через несколько секунд.");
    }
  }
}

window.addEventListener("hashchange", loadHistory);
window.addEventListener("pageshow", loadHistory);
window.addEventListener("pagehide", () => {
  currentRequest?.abort();
  historyPanel.replaceChildren();
});
