/**
 * Ask the running server which library folder is open right now.
 *
 * `server-config.json` holds `image_root`, but that is only the library the
 * first run chose. Switching library in the app changes the hub's active
 * library and leaves the file alone, so reading the file opened the first
 * library after any switch. The hub is the authority, and the app's own sidebar
 * reads the same answer from the same listing.
 */

import type { Fetcher } from '../setup/ReadLibraryFolder';

/** The registry listing. Owner only; folder paths are sent to a local caller. */
const LIBRARIES_PATH = '/api/v1/libraries';

/**
 * Where the window keeps its session cookie: Electron's `session.cookies`.
 *
 * The shell seeds a session at start, but a password change ends every session
 * and signing in again gives the window a new cookie. So the cookie is read at
 * each request, not kept from the start.
 */
export type SessionCookies = {
  get(filter: { url: string; name: string }): Promise<Array<{ value: string }>>;
};

type LibraryListing = {
  libraries?: Array<{ is_active?: boolean; path?: string | null }>;
  importing_path?: string | null;
};

/** The server answered, but not with the listing. */
class ListingRefused extends Error {
  constructor(readonly status: number) {
    super(`GET ${LIBRARIES_PATH} answered ${status}`);
  }
}

/**
 * The folder of the active library, or null when the server has none to name.
 *
 * A library still on its first import is left out of `libraries` and named by
 * `importing_path` instead, so that is the active folder while it imports. This
 * is the same rule the sidebar uses.
 *
 * Throws when the server cannot be reached or refuses the read, so the caller
 * can say so instead of opening a folder from an older answer.
 */
export async function activeLibraryFolder(
  fetcher: Fetcher,
  baseUrl: string,
  cookies: SessionCookies,
): Promise<string | null> {
  const [session] = await cookies.get({ url: baseUrl, name: 'session_id' });
  const response = await fetcher(`${baseUrl}${LIBRARIES_PATH}`, {
    headers: session ? { cookie: `session_id=${session.value}` } : {},
  });
  if (!response.ok) {
    throw new ListingRefused(response.status);
  }
  const listing = (await response.json()) as LibraryListing;
  const active = listing.libraries?.find((library) => library.is_active);
  return active?.path || listing.importing_path || null;
}

/** What to tell the person when `activeLibraryFolder` threw *error*. */
export function listingFailureText(error: unknown): string {
  if (!(error instanceof ListingRefused)) return 'The PixlStash server could not be reached.';
  if (error.status === 401 || error.status === 403) {
    return 'This window is no longer signed in. Sign in and try again.';
  }
  // A restore, for one, answers 503 until it is done.
  return 'The PixlStash server could not say which library is open. Try again in a moment.';
}
