- Fixed: new files in a watch folder were skipped until they changed or
  PixlStash restarted when their import was cancelled before it ran, as a full
  restore does, or stopped on an error. The next scan now picks them up.
