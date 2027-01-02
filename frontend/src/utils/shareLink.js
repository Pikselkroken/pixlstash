// The address of a share link, for the two places that make one: the share
// dialog and Settings.

// The page each kind of shared resource opens on.
const SHARE_PAGES = {
  picture_set: "set",
  character: "character",
  project: "project",
};

/**
 * The address a share link starts with: the public URL when one is set, so the
 * link works from outside the LAN, else this page's own.
 *
 * Trimmed here because the store holds whatever the config file says, and a
 * trailing slash there would double the one the path starts with.
 *
 * @param {string|null|undefined} publicUrl
 * @returns {string}
 */
export function shareOrigin(publicUrl) {
  return publicUrl?.trim().replace(/\/$/, "") || window.location.origin;
}

/**
 * The link that opens the app on what a token covers.
 *
 * Never built from the page behind the dialog: a link made there opened on that
 * page, so a person shared from Duplicates opened on an empty Duplicates.
 *
 * @param {Object} share
 * @param {string|null|undefined} share.publicUrl
 * @param {string|null|undefined} share.resourceType - What the token covers.
 *   None is the whole library, which opens on the front page, as does a kind
 *   with no page of its own.
 * @param {number|string|null|undefined} share.resourceId
 * @param {string} share.token
 * @returns {string}
 */
export function galleryShareUrl({ publicUrl, resourceType, resourceId, token }) {
  const page = SHARE_PAGES[resourceType];
  const path = page ? `/${page}/${resourceId}` : "/";
  return `${shareOrigin(publicUrl)}${path}?token=${token}`;
}
