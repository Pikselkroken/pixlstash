- Fixed: when another change was saved while a bulk action was still sending
  its requests (tagging a large selection, stacking or clearing many
  duplicate groups, Auto-stack, moving pictures to another library), Undo
  could get stuck on both and refuse to go back past them. The action now
  stops at that point, and what it already did can still be undone.
- Fixed: when a bulk stack, keep separate, clear or Auto-stack in the
  Duplicates queue stopped part way, the notice did not say why. It now gives
  the reason.
