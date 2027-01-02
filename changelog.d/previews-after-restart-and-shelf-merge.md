- Fixed: a training run that keeps its previews for the end now draws them, also
  when PixlStash was closed while it was training or while it was drawing them.
- Fixed: while a model is being moved or imported, reading the checksum of
  another checkpoint no longer holds up the other background work.
