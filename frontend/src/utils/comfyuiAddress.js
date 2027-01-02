const ADDRESS =
  /^(?:(https?):\/\/)?(\[[^\]/]+\]|[^\s:/?#@\\[\]]+)(?::(\d+))?\/?(?:#.*)?$/i;

/** What to say when `splitComfyuiAddress` cannot read the Host box. */
export const COMFYUI_HOST_HINT = "Enter a host, such as 127.0.0.1.";

/**
 * Read what was typed or pasted in the Host box: a host, `host:port`, or an
 * address copied from the browser, where ComfyUI puts `#` and the open graph's
 * id at the end. IPv6 is taken with or without brackets and returned bare.
 *
 * @param {string} text
 * @returns {{host: string, scheme?: string, port?: string}|null} `scheme` and
 *   `port` only when the text names them; null when it is not an address these
 *   three fields can hold, such as one with a path.
 */
export function splitComfyuiAddress(text) {
  const typed = text.trim();
  if (/^[^/[\]]*:[^/[\]]*:[^/[\]]*$/.test(typed)) return { host: typed };
  const [, scheme, host, port] = ADDRESS.exec(typed) || [];
  if (!host) return null;
  return {
    host: host.replace(/^\[|\]$/g, ""),
    ...(scheme && { scheme: scheme.toLowerCase() }),
    ...(port && { port }),
  };
}
