- Fixed: the Docker container's log grew without limit, since Docker keeps
  every line by default. `docker-compose.yml` now keeps at most three 10 MB
  log files.
