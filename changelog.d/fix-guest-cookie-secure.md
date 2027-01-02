- Fixed: share-link guest cookies ignored `cookie_secure`, so behind an HTTPS
  proxy the server does not trust they were sent without the `Secure` flag.
