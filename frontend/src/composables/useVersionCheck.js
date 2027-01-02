import { ref, computed, watch, onMounted, onUnmounted, toValue } from "vue";

// "New version available" check, run by the title bar in both shells (#2158).
// The `enabled` flag no-ops the fetch/interval for a caller that should not
// own it, so the check never runs twice. `installType` and `checkForUpdates` may be refs or getters.

const appVersion = __APP_VERSION__;

// PEP 440-aware version comparison: treats rc/a/b/dev as pre-releases.
function parseVersion(v) {
  const m = String(v).match(
    /^(\d+)\.(\d+)\.(\d+)(?:(\.?(?:a|b|rc|dev))(\d+))?/i,
  );
  if (!m) return null;
  const preTag = m[4]?.toLowerCase().replace(/^\./, "");
  const preWeight = { dev: -4, a: -3, b: -2, rc: -1 }[preTag] ?? 0;
  return [
    Number(m[1]),
    Number(m[2]),
    Number(m[3]),
    preWeight,
    Number(m[5] || 0),
  ];
}
function isRemoteNewer(current, remote) {
  const a = parseVersion(current);
  const b = parseVersion(remote);
  if (!a || !b) return false; // conservatively: don't advertise if we can't parse
  for (let i = 0; i < a.length; i++) {
    if (b[i] > a[i]) return true;
    if (b[i] < a[i]) return false;
  }
  return false;
}

// Telemetry endpoint. The install type lives in the PATH (not the query
// string) because Cloudflare zone analytics can only filter on path - see
// issue #402. The response body is identical across all buckets.
const LATEST_VERSION_BASE_URL = "https://pixlstash.dev/latest-version";
// Install-type buckets allowed in the telemetry path; anything else (or
// empty) collapses to "other". Detection must never block the check.
// Every bucket here needs a matching latest-version/<bucket>.json on the website: a
// path with no manifest answers 404 HTML, and see checkForUpdatesNow for why
// that used to mean an unthrottled check.
const TELEMETRY_INSTALL_BUCKETS = new Set([
  "docker",
  "pip",
  "electron",
  "other",
  "dev",
]);
const UPDATE_PAGE_URL = "https://pixlstash.dev/upgrade.html";

const VERSION_CHECK_STORAGE_KEY = "pixlstash:lastVersionCheck";
const VERSION_CHECK_SECURITY_KEY = "pixlstash:lastSecurityLevel";
const VERSION_CHECK_DISMISSED_KEY = "pixlstash:dismissedUpdateVersion";
const VERSION_CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000;

// A request from the page carries the address PixlStash is opened at, in
// `Origin` and `Referer`. For a self-hosted server that can be a personal
// domain name, and PRIVACY.md promises that only the version and install type
// are sent. `referrerPolicy` does not cover `Origin`. A worker made from a
// `data:` URL has no origin of its own, so the browser sends `Origin: null` and
// no `Referer`.
const REQUEST_WORKER_URL = `data:text/javascript,${encodeURIComponent(`
onmessage = ({ data: url }) =>
  fetch(url)
    .then((r) => r.json())
    .then(
      (body) => postMessage({ body }),
      (e) => postMessage({ error: String(e) }),
    );
`)}`;

/** GET `url` as JSON without telling the other server where this page lives. */
function fetchJsonWithoutOrigin(url) {
  return new Promise((resolve, reject) => {
    const worker = new Worker(REQUEST_WORKER_URL);
    worker.onmessage = ({ data }) => {
      worker.terminate();
      if (data.error) reject(new Error(data.error));
      else resolve(data.body);
    };
    worker.onerror = (e) => {
      worker.terminate();
      reject(new Error(e.message || "the request worker did not start"));
    };
    worker.postMessage(url);
  });
}

export function useVersionCheck(installType, checkForUpdates, enabled = true) {
  const latestVersion = ref(null);
  const latestVersionUrl = ref(null);
  const latestSecurityLevel = ref(null);
  // Only meaningful once a remote version exists; default to "not dismissed".
  // The fetch path recomputes this as `dismissed === remote` once a version
  // arrives. Initialising from `localStorage === latestVersion.value` here would
  // be `null === null` → true on a fresh load, which is wrong.
  const updateDismissed = ref(false);

  const isEnabled = () => Boolean(toValue(enabled));

  const updateAvailable = computed(
    () => latestVersion.value && isRemoteNewer(appVersion, latestVersion.value),
  );

  const isHighSecurity = computed(() => {
    const level = latestSecurityLevel.value;
    return Boolean(level) && ["critical", "high"].includes(level.toLowerCase());
  });

  const securityUpdateTitle = computed(() => {
    if (!latestSecurityLevel.value) return undefined;
    return `v${latestVersion.value} includes a ${latestSecurityLevel.value}-severity security fix. Update as soon as possible.`;
  });

  function dismissUpdateAlert() {
    localStorage.setItem(VERSION_CHECK_DISMISSED_KEY, latestVersion.value);
    updateDismissed.value = true;
  }

  function checkForUpdatesNow() {
    if (!isEnabled()) return;
    const last = parseInt(
      localStorage.getItem(VERSION_CHECK_STORAGE_KEY) ?? "0",
      10,
    );
    const lastSecurity = localStorage.getItem(VERSION_CHECK_SECURITY_KEY) ?? "";
    const isHigh = ["critical", "high"].includes(lastSecurity.toLowerCase());
    // Bypass the 24h throttle when the last known release was a High/Critical
    // security patch so it re-checks (and re-shows) on every page load.
    if (Date.now() - last < VERSION_CHECK_INTERVAL_MS && !isHigh) return;

    const type = toValue(installType);
    const bucket = TELEMETRY_INSTALL_BUCKETS.has(type) ? type : "other";
    const url = `${LATEST_VERSION_BASE_URL}/${encodeURIComponent(appVersion)}/${bucket}.json`;
    // Stamp the attempt before the request, not after a successful parse. A
    // failing check is the one that must not repeat, and stamping inside
    // `.then()` inverted that: any response that would not parse as JSON - a
    // 404 page for a bucket with no manifest is the reachable case - left the
    // throttle unset and re-fired the check on every page load. Latent so far
    // (every shipped bucket has a manifest, so every check got JSON), and this
    // is what stops the first missing manifest from being an outbound loop. The
    // cost of stamping first is one missed check per outage, which is the right
    // trade for a value that changes on release day.
    //
    // Note what this throttle can and cannot do: `localStorage` is scoped to the
    // origin, so it only spaces out checks from a *stable* one. Anything that
    // changes host or port lands on an empty throttle and checks once more --
    // see the port derivation in electron/src/backend/ServerProcess.ts.
    localStorage.setItem(VERSION_CHECK_STORAGE_KEY, String(Date.now()));
    fetchJsonWithoutOrigin(url)
      .then((data) => {
        localStorage.setItem(VERSION_CHECK_SECURITY_KEY, data?.security ?? "");
        const remote = data?.version;
        if (remote && isRemoteNewer(appVersion, remote)) {
          const dismissed = localStorage.getItem(VERSION_CHECK_DISMISSED_KEY);
          latestVersion.value = remote;
          latestVersionUrl.value = `${UPDATE_PAGE_URL}?v=${encodeURIComponent(appVersion)}&i=${encodeURIComponent(type ?? "pip")}`;
          latestSecurityLevel.value = data?.security ?? null;
          updateDismissed.value = dismissed === remote;
        }
      })
      .catch((e) => {
        console.warn("Version update check failed:", e);
      });
  }

  let versionCheckInterval = null;
  function startVersionCheckInterval() {
    if (versionCheckInterval) return;
    versionCheckInterval = setInterval(() => {
      if (toValue(checkForUpdates) === true) {
        checkForUpdatesNow();
      }
    }, VERSION_CHECK_INTERVAL_MS);
  }
  function stopVersionCheckInterval() {
    if (versionCheckInterval) {
      clearInterval(versionCheckInterval);
      versionCheckInterval = null;
    }
  }

  watch(
    () => toValue(checkForUpdates),
    (val) => {
      if (!isEnabled()) return;
      if (val === true) {
        if (!latestVersion.value) {
          checkForUpdatesNow();
        }
        startVersionCheckInterval();
      } else {
        stopVersionCheckInterval();
      }
    },
  );

  onMounted(() => {
    // Fetch the latest version directly from pixlstash.dev when the user has
    // opted in. The watcher above covers the case where the prop resolves
    // after mount.
    if (!isEnabled()) return;
    if (toValue(checkForUpdates) === true) {
      checkForUpdatesNow();
      startVersionCheckInterval();
    }
  });

  onUnmounted(stopVersionCheckInterval);

  return {
    latestVersion,
    latestVersionUrl,
    latestSecurityLevel,
    updateAvailable,
    updateDismissed,
    isHighSecurity,
    securityUpdateTitle,
    checkForUpdatesNow,
    dismissUpdateAlert,
  };
}
