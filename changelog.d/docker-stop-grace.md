- Fixed: stopping or restarting the Docker container killed PixlStash 10
  seconds after asking it to stop, cutting off tasks that were still finishing
  and the last database writes. The container now gets 90 seconds to shut
  down.
