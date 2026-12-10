- Fixed: every five minutes, the check of the library folder and of each
  reference folder read every picture it had already indexed through the queue
  that saves changes, so on a large library a rating, a tag or an import could
  stall for several seconds. The check now reads without holding up changes.
