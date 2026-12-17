- Fixed: after the computer slept, a live-updates connection opened with an
  expiring access token stayed open, and kept receiving updates, past the
  token's expiry.
