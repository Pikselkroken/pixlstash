- Fixed: anyone who could reach the server, with no password or only a share
  link, could send it a request body of any size and it read all of it. It now
  refuses a request body over 128 MiB. Imports and search-by-picture uploads
  keep their own limits.
