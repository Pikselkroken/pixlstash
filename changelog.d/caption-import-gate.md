- Fixed: a text file beside an imported picture was read as its tags even with
  caption files switched off. A ComfyUI prompt saved this way put weights, LoRA
  names and the negative prompt on the picture, and the tagger skipped it.
  Caption files are now read only while Settings, Libraries, Caption files has
  that type on. This covers uploads, zip files, watch folders and pictures
  already in the library folder.
- Caption files has a new switch, "Also run the tagger on pictures that have a
  tags file". With it on, the tagger adds its tags beside the file's tags.
- Uploads, zip files and watch folders now read tags from the file named by
  the tags suffix in Caption files. With `_tags.txt` set, a prompt in
  `img.txt` is no longer read as tags.
