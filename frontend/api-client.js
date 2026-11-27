// ArchitectOS API client: auth headers, fetch wrapper, health probe, SSE reader.
// ES module; `api()` is imported by nearly every other module.
import { t } from "./state.js";

const AUTH_TOKEN = (document.querySelector('meta[name="architectos-token"]') || {}).content || "";
// X-ArchitectOS-Client tells the server the request comes from the app window, not from an agent that holds the
// token too: a restarted launcher opens no new window only once this window is back.
function authHeaders(extra = {}) {
  return AUTH_TOKEN ? { "X-ArchitectOS-Token": AUTH_TOKEN, "X-ArchitectOS-Client": "app", ...extra } : { ...extra };
}

async function api(path, options = {}) {
  const { timeoutMs, ...fetchOptions } = options;
  const controller = Number(timeoutMs) > 0 ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), Number(timeoutMs)) : null;
  let response;
  try {
    response = await fetch(path, {
      ...fetchOptions,
      signal: controller ? controller.signal : fetchOptions.signal,
      headers: authHeaders({ "Content-Type": "application/json", ...(fetchOptions.headers || {}) }),
    });
  } catch (error) {
    if (error?.name === "AbortError") {
      throw new Error(t("error.requestTimeout"));
    }
    const message = error?.message || "network error";
    if (/failed to fetch|networkerror|load failed/i.test(message)) {
      throw new Error(t("error.serverUnreachable"));
    }
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
  }
  let payload = {};
  try {
    payload = await response.json();
  } catch (error) {
    throw new Error(t("error.invalidResponse"));
  }
  if (!response.ok || payload.error) throw new Error(payload.error || payload.message || `Request failed: ${response.status}`);
  return payload;
}
async function ensureServerOnline() {
  try {
    await fetch("/api/health", { method: "GET", cache: "no-store", headers: authHeaders() });
    return true;
  } catch (error) {
    return false;
  }
}
// A restarted server issues a new API token, so a window left open from the previous run gets 403 on every
// call. Poll the server and reload once the served page carries a different token; the reloaded page then
// tells the restarted launcher that a window is open, so it does not open a second one.
const SERVER_RESTART_POLL_MS = 3000;
const SERVER_RESTART_POLL_TIMEOUT_MS = 10000;
function watchServerRestart() {
  let polling = false;
  setInterval(async () => {
    if (polling) return;
    polling = true;
    try {
      const signal = AbortSignal.timeout(SERVER_RESTART_POLL_TIMEOUT_MS);
      const response = await fetch("/api/health", { method: "GET", cache: "no-store", headers: authHeaders(), signal });
      if (response.status !== 403) return;
      const page = await (await fetch("/", { cache: "no-store", signal })).text();
      const match = page.match(/<meta name="architectos-token" content="([^"]*)">/);
      if (match && match[1] && match[1] !== AUTH_TOKEN) window.location.reload();
    } catch (_error) {
      // The server is down or restarting: keep polling.
    } finally {
      polling = false;
    }
  }, SERVER_RESTART_POLL_MS);
}
// Shared SSE reader for the /api/*/stream endpoints: yields parsed `data:` events,
// skipping malformed frames instead of killing the stream.
async function* readSseEvents(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop() || "";
    for (const frame of frames) {
      const line = frame.split("\n").find(item => item.startsWith("data:"));
      if (!line) continue;
      try {
        yield JSON.parse(line.slice(5).trim());
      } catch (_parseError) {
        continue;
      }
    }
  }
}

export { api, authHeaders, ensureServerOnline, readSseEvents, watchServerRestart };
