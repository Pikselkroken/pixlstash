- Fixed: on a large library, the Auto-stack dialog in the duplicate queue could
  take about a minute to show its figures, and then fail. It now answers in
  under a second.
- Fixed: when a locked set held a group's chosen cover, the Auto-stack dialog
  could pick a different new cover than the run did, so its count of covers
  gaining stars or tags could be wrong.
- Fixed: closing the Auto-stack dialog, widening the queue and opening it again
  could show the earlier figures while Stack ran over the whole library.
