const panel = document.getElementById("history");
const back = document.getElementById("back");
const keyPattern = /^[a-f0-9]{64}\.[A-Za-z0-9_-]{43}$/;
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
});

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) {
    node.className = className;
  }
  return node;
}

function showMessage(title, text) {
  panel.replaceChildren(element("h1", title), element("p", text));
  document.title = "История сборок";
}

function unavailable() {
  showMessage("Ссылка недоступна", "Проверьте, что скопировали ссылку целиком, или запросите новую у команды.");
}

function refreshPageIfChanged(response) {
  const version = response.headers.get("X-Page-Version");
  if (!version || version === document.documentElement.dataset.version) {
    return;
  }
  // During a rolling deploy the HTML and API may briefly come from different
  // workers. Throttle reloads per history entry, preserving its back button.
  const now = Date.now();
  if (now - (history.state?.lastReload || 0) < 30000) {
    return;
  }
  history.replaceState({ ...history.state, lastReload: now }, "");
  currentRequest.abort();
  location.reload();
}

async function request(path, key, signal) {
  const response = await fetch(path, {
    headers: { Authorization: "Bearer " + key }, signal, cache: "no-store", redirect: "error",
  });
  if (!signal.aborted) {
    refreshPageIfChanged(response);
  }
  if (response.status === 404) {
    return null;
  }
  if (!response.ok) {
    throw new Error();
  }
  return response;
}

function appRow(key, build) {
  const row = element("li", "");
  // Opening or sharing a row gives access to just this application.
  const link = element("a", "");
  link.href = "#" + key;
  link.addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return;
    }
    event.preventDefault();
    history.pushState({ fromList: true }, "", link.href);
    loadHistory();
  });
  const title = build?.app_title || "Без названия";
  const initial = Array.from(title.trim())[0] || "·";
  const icon = element("span", initial.toLocaleUpperCase(), "monogram");
  icon.setAttribute("aria-hidden", "true");
  const description = element("span", "", "app-description");
  const name = element("span", "", "app-name");
  name.append(element("strong", title));
  if (build) {
    name.append(element("span", build.platform, "platform"));
  }
  const version = build?.build_number ? build.bundle_version + " (" + build.build_number + ")" : build?.bundle_version;
  description.append(name, element("span", build ? version : "Сборок пока нет", "details"));
  link.append(icon, description);
  if (build?.created_at) {
    const time = element("time", dateFormat.format(new Date(build.created_at)));
    time.dateTime = build.created_at;
    link.append(time);
  }
  row.append(link);
  return row;
}

async function showApps(keys, signal) {
  // A list is a set of independently revocable links. Never send the complete
  // fragment to the server or store it in cookies or local storage.
  const results = await Promise.allSettled(keys.map(async (key) => {
    const response = await request("/api/history/summary", key, signal);
    if (!response) {
      return null;
    }
    return appRow(key, await response.json());
  }));
  if (signal.aborted) {
    return;
  }
  const list = element("ol", "", "apps");
  for (const result of results) {
    if (result.status === "fulfilled" && result.value) {
      list.append(result.value);
    }
  }
  if (list.childElementCount === 0) {
    if (results.some((r) => r.status === "rejected")) {
      throw new Error();
    }
    unavailable();
    return;
  }
  document.title = "Приложения · История сборок";
  panel.replaceChildren(element("h1", "Приложения"), list);
  if (list.childElementCount < keys.length) {
    panel.append(element("p", "Часть приложений сейчас недоступна."));
  }
}

async function showBuilds(key, signal) {
  const response = await request("/api/history", key, signal);
  if (signal.aborted) {
    return;
  }
  if (!response) {
    unavailable();
    return;
  }
  if (!response.headers.get("content-type")?.startsWith("text/html")) {
    throw new Error();
  }
  // Same-origin, server-rendered Jinja template with escaped build metadata.
  const html = await response.text();
  if (signal.aborted) {
    return;
  }
  panel.innerHTML = html;
  for (const time of panel.querySelectorAll("time")) {
    time.textContent = dateFormat.format(new Date(time.dateTime));
  }
  const app = panel.querySelector(".app h1");
  if (app) {
    document.title = app.textContent + " · История сборок";
  }
}

let currentRequest;
async function loadHistory({ background = false } = {}) {
  currentRequest?.abort();
  currentRequest = new AbortController();
  const { signal } = currentRequest;
  const keys = [...new Set(location.hash.slice(1).split("~"))];
  back.hidden = keys.length !== 1 || !history.state?.fromList;
  if (keys.length > 10 || !keys.every(key => keyPattern.test(key))) {
    unavailable();
    return;
  }
  if (!background) {
    showMessage(keys.length === 1 ? "Загружаем сборки…" : "Загружаем приложения…", "");
  }
  try {
    if (keys.length === 1) {
      await showBuilds(keys[0], signal);
    } else {
      await showApps(keys, signal);
    }
  } catch {
    if (!signal.aborted) {
      showMessage("История временно недоступна", "Обновите страницу через несколько секунд.");
    }
  }
}

back.addEventListener("click", () => history.back());
window.addEventListener("hashchange", loadHistory);
window.addEventListener("pageshow", loadHistory);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && panel.hasChildNodes()) {
    loadHistory({ background: true });
  }
});
window.addEventListener("pagehide", () => {
  currentRequest?.abort();
  panel.replaceChildren();
});
