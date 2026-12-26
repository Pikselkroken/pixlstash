// Comfy Cloud as one of the ComfyUI connections. Its rules live on the server
// (`services/comfy_cloud.py`); here it is only told apart, for what a screen
// offers on it: it has no address to edit, no link key and no PixlStash nodes.

/** Where a Comfy account makes its API keys. */
export const COMFY_CLOUD_KEYS_URL = "https://platform.comfy.org/login";

/** The account's own page of what is left and where to buy more. */
export const COMFY_CLOUD_BILLING_URL = "https://cloud.comfy.org/billing";

/** The plans, and where to sign up for one that takes the owner's own LoRAs. */
export const COMFY_CLOUD_PLANS_URL = "https://www.comfy.org/cloud/pricing";

/** Whether `url` is Comfy Cloud's own address. */
export function isComfyCloud(url) {
  try {
    return new URL(url).origin === "https://cloud.comfy.org";
  } catch {
    return false;
  }
}
