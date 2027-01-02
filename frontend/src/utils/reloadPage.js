/**
 * Reload the SPA after a library identity change invalidates all client state.
 *
 * The address is part of that state. Picture, person, set, project and folder
 * ids belong to one library, so in another they name something else or nothing:
 * a view that has one in its path goes home, and the query (an open picture, a
 * scope) is dropped. Only a share link's token stays, which is its session.
 */
export function reloadPage() {
  const { pathname, search } = window.location;
  const path = /^\/(character|set|project|ref-folder)\//.test(pathname)
    ? "/"
    : pathname;
  const token = new URLSearchParams(search).get("token");
  const query = token ? `?${new URLSearchParams({ token })}` : "";
  window.history.replaceState(null, "", path + query);
  window.location.reload();
}
