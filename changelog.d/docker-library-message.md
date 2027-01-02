- Docker: when PixlStash cannot open its library, the commands in the message now
  work while the container is stopped. Before, they used `docker exec`, which
  needs a running container.
