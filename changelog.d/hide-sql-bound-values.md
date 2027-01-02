- Fixed: when a request to the library database failed, its error message in
  the server log and in the app quoted the values the request used, such as
  file paths and labels. The message still names what failed, without them.
