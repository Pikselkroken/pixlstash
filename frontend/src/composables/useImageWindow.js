// Pictures held ready off-screen for the lightbox (#3879): the one being
// stepped to, and the neighbours the reader is likely to go to next. One owner
// for all of them is what lets a load be cancelled, joined and kept in order.
//
// It knows URLs only. Which pictures are worth holding, and in what order, is
// the lightbox's business (`lightboxWindow` in Lightbox.vue). A held `Image`
// is what makes the browser show the same URL again without a new request.

/**
 * @param {Object} [options]
 * @param {number} [options.parallel] - neighbour loads running at once. The
 *   current picture is never counted and never waits.
 */
export function useImageWindow({ parallel = 2 } = {}) {
  // url -> { img, decode, ahead, loaded, decodedFor, done, settle }; `ahead` is
  // a load the queue started, not one the reader asked for by stepping there.
  const held = new Map();
  // Not asked for again until the reader moves to another picture.
  const failed = new Set();
  let current = "";
  let queue = [];
  let running = false;

  function decodeAhead(url, img) {
    if (typeof img.decode !== "function") return Promise.resolve();
    return img.decode().catch((err) => {
      console.warn(
        "useImageWindow: could not decode %s ahead; it decodes when shown",
        url,
        err,
      );
    });
  }

  /**
   * Decode the held pictures marked for it, once for every current picture:
   * the browser throws decoded pixels away, and stepping is what makes it.
   */
  function decodeMarked() {
    if (!running) return;
    for (const [url, entry] of held) {
      if (!entry.decode || !entry.loaded || entry.decodedFor === current) {
        continue;
      }
      entry.decodedFor = current;
      void decodeAhead(url, entry.img);
    }
  }

  function load(url, { decode = false, ahead = false } = {}) {
    const img = new Image();
    const entry = { img, decode, ahead, loaded: false };
    entry.done = new Promise((resolve) => {
      entry.settle = resolve;
    });
    held.set(url, entry);
    img.onload = () => {
      entry.loaded = true;
      entry.settle();
      decodeMarked();
      pump();
    };
    // A broken URL is reported by the element that finally shows it.
    img.onerror = () => {
      held.delete(url);
      failed.add(url);
      entry.settle();
      pump();
    };
    img.src = url;
    return entry;
  }

  function drop(url) {
    const { img, loaded, settle } = held.get(url);
    held.delete(url);
    if (loaded) return;
    img.onload = null;
    img.onerror = null;
    settle();
    // Letting go of the Image alone does not stop the request.
    img.src = "";
  }

  function pump() {
    if (!running) return;
    let loading = 0;
    for (const [url, entry] of held) {
      if (!entry.loaded && url !== current) loading += 1;
    }
    while (loading < parallel && queue.length) {
      const { url, decode } = queue.shift();
      if (held.has(url) || failed.has(url)) continue;
      load(url, { decode, ahead: true });
      loading += 1;
    }
  }

  /**
   * Load `url` now and decode it, so the next paint that uses it is free.
   *
   * Joins the load if the picture is already held. Never rejects and never
   * blocks for long: it resolves on an error, on a cancel and after `waitMs`,
   * because the caller is holding a visible change on it.
   *
   * @param {string} url
   * @param {number} waitMs - the longest the caller will wait.
   * @returns {Promise<void>}
   */
  function ready(url, waitMs) {
    if (!url) return Promise.resolve();
    const entry = held.get(url) ?? load(url);
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, waitMs);
      entry.done
        // Again even when it was decoded ahead: the browser may have thrown
        // the pixels away since, and a kept decode answers at once.
        .then(() => (entry.loaded ? decodeAhead(url, entry.img) : undefined))
        .then(() => {
          clearTimeout(timer);
          resolve();
        });
    });
  }

  /** Whether `url` is held and has finished loading. */
  function loaded(url) {
    return held.get(url)?.loaded ?? false;
  }

  /**
   * Say which pictures to hold. Everything else is cancelled and let go of;
   * nothing is started until `start`.
   *
   * @param {string} currentUrl - the picture on stage or being stepped to.
   * @param {Array<{url: string, decode: boolean}>} wanted - in loading order.
   */
  function plan(currentUrl, wanted) {
    if (currentUrl !== current) failed.clear();
    current = currentUrl;
    running = false;
    const urls = new Set(wanted.map(({ url }) => url)).add(current);
    for (const url of [...held.keys()]) {
      if (!urls.has(url)) drop(url);
    }
    queue = [];
    for (const { url, decode } of wanted) {
      if (url === current) continue;
      const entry = held.get(url);
      // A picture passed before it had loaded goes back in the queue, or every
      // one passed while a key is held competes with the one stopped on.
      if (entry && !entry.loaded && !entry.ahead) drop(url);
      if (held.has(url)) entry.decode = decode;
      else queue.push({ url, decode });
    }
  }

  /** Load what `plan` asked for, `parallel` at a time. Safe to call again. */
  function start() {
    running = true;
    decodeMarked();
    pump();
  }

  /** Cancel and let go of everything. */
  function clear() {
    plan("", []);
    failed.clear();
  }

  return { ready, loaded, plan, start, clear };
}
