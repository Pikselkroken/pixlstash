// The computer training runs on, and Vast.ai's connection: /training/computers
// (#4581, `pixlstash/routes/training_computers.py`).
//
// The READ and the quote are owner-only. Storing or deleting the Vast.ai key
// and changing the rental terms are §16.3 local-owner routes: a remote owner
// sees everything and gets a 403 on those three. No route returns the key.
//
// Per the §src/api rules the URL strings live only here.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

const URL = "/training/computers";

/**
 * Where training runs and Vast.ai's state.
 *
 * @returns {Promise<Object>} `{default, this, vast, huggingface}`: `default`
 *   is `this` or `vastai`; `this` is `{gpu_name, vram_mb}`; `vast` is
 *   `{connected, balance_usd, balance_error, countries, preference,
 *   limit_usd, idle_timeout_minutes, referral_url, keys_url}`, `countries`
 *   null for anywhere and `[]` before the owner chose, `idle_timeout_minutes`
 *   null for never; `huggingface` is `{connected, new_token_url}`.
 */
export const getTrainingComputers = () => unwrap(apiClient.get(URL));

/** Choose `this` or `vastai`; answers the listing. */
export const setDefaultComputer = (computer) =>
  unwrap(apiClient.put(`${URL}/default`, { computer }));

/**
 * Check a Vast.ai API key and keep it on the server. 400 when Vast refuses
 * it, 502 when Vast does not answer. Answers the listing.
 */
export const connectVast = (apiKey) =>
  unwrap(apiClient.post(`${URL}/vastai/key`, { api_key: apiKey }));

/** Delete the stored key; the default moves back to this computer. */
export const disconnectVast = () => unwrap(apiClient.delete(`${URL}/vastai/key`));

/**
 * Change any of `{countries, preference, limit_usd, idle_timeout_minutes}`;
 * answers the listing.
 */
export const updateVastTerms = (patch) =>
  unwrap(apiClient.patch(`${URL}/vastai/settings`, patch));

/**
 * The one machine PixlStash would rent for a run, and its estimated cost.
 *
 * @param {{preset, subject, effort, picture_count, pins}} run
 * @returns {Promise<Object>} `{recommendation, reason, preference, limit_usd,
 *   countries, offers_found, cheapest_usd}`. `recommendation` is
 *   null with a `reason` when nothing fits; else `{offer_id, gpu_name,
 *   country, place, vram_mb, seconds, cost_usd, storage_usd_per_day,
 *   retrieval_days, reliability, dph_total, basis, profile_label, parts}`.
 */
export const quoteVast = (run) =>
  unwrap(apiClient.post(`${URL}/vastai/quote`, run));

/**
 * Check the owner's HuggingFace token and keep it on the server (a local
 * owner only). 400 when HuggingFace refuses it. Answers the listing.
 */
export const storeHuggingFaceToken = (token) =>
  unwrap(apiClient.post("/training/huggingface/token", { token }));

/**
 * The recipe's gated models and whether the owner's token may download each:
 * `{models: [{repo, access, url}]}`, `access` one of `open`, `accepted`,
 * `needs_licence`, `no_token`, `unknown`.
 */
export const getModelLicences = (preset) =>
  unwrap(apiClient.post("/training/huggingface/licences", { preset }));

/** Delete the stored HuggingFace token; answers the listing. */
export const forgetHuggingFaceToken = () =>
  unwrap(apiClient.delete("/training/huggingface/token"));
