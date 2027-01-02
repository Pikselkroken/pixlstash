- Fixed: an update with pip or the Windows server installer kept an older
  Pillow, in which a crafted picture could write outside memory or keep the
  server busy without end (CVE-2026-142585 and others).
