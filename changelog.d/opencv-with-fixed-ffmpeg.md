- Fixed: an update with pip or the Windows server installer kept an older
  OpenCV, in which a crafted video could write outside memory (CVE-2026-8461 in
  FFmpeg). An update now brings the release that has the fix. macOS 14 has no
  such release, so a pip install there needs a newer macOS to get it.
