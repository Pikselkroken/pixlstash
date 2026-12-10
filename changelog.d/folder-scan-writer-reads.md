- Fixed: when a folder writes tag files, every check of it read all the tags
  in the folder through the queue that saves changes, so on a large folder a
  rating, a tag or an import could stall while it ran. The check now reads the
  folder's settings and tags without holding up changes.
