// Plugin catalogue resource: /plugins (Settings > Plugins, #3297).
//
// The catalogue read is owner-only. Installing runs pip on the server's
// computer, so both install routes are on the §16.3 locality tier: a remote
// owner reads the catalogue with `can_install: false` and gets a 403 from the
// install routes, and the pane shows why instead of the buttons. Only a
// catalogue name is ever sent; the server refuses anything else.
//
// Per the §src/api rules the URL strings live only here.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

const CATALOGUE_URL = "/plugins/catalogue";
const INSTALL_URL = "/plugins/install";

/** `{plugins, can_install, in_docker}`: what the plugins repository publishes. */
export async function getPluginCatalogue() {
  return unwrap(apiClient.get(CATALOGUE_URL));
}

/**
 * Start installing the published plugin `name`. Answers the install status at
 * once; poll `getPluginInstall` while it is `running`.
 *
 * @param {string} name A plugin name from the catalogue.
 * @param {{skipPackages?: boolean, accept?: string[]}} [options] `accept`
 *   carries the `key` of every flagged change a `needs_confirmation` answer
 *   listed; `skipPackages` installs the plugin without its packages.
 */
export async function installPlugin(name, { skipPackages = false, accept = [] } = {}) {
  return unwrap(
    apiClient.post(INSTALL_URL, { name, skip_packages: skipPackages, accept }),
  );
}

/** The current or last install, and the plugins waiting for a restart. */
export async function getPluginInstall() {
  return unwrap(apiClient.get(INSTALL_URL));
}
