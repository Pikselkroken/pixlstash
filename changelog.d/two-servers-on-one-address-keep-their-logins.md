- You can stay signed in to several PixlStash servers on one computer at the
  same time, and to one server over both HTTP and HTTPS.
- The login cookie has a new name that depends on the port and on HTTPS. A
  script that looks for `session_id` in the sign-in answer must keep the cookie
  it is given instead.
