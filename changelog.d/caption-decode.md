- Fixed: Florence-2 and JoyCaption decoded every JPEG at full size before
  shrinking it to the 512 or 640 pixels they read, which slowed captioning.
  They now decode a reduced copy directly.
- Fixed: Florence-2 loaded the pictures of each caption batch one after
  another before it started describing them. It now loads four at a time.
