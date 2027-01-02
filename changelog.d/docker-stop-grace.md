- Fixed: stopping or restarting the Docker container killed PixlStash 10
  seconds after asking it to stop, cutting off tasks that were still finishing
  and the last database writes. With Docker Compose, and with the README
  command that runs in the background, the container now gets 90 seconds to
  shut down.
