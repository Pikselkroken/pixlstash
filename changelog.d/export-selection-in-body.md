- Fixed: exporting a large selection could fail behind a reverse proxy, which
  refused the request as too long. The selection now travels in the request
  body.
