- Fixed: Ideogram JSON caption files from an export were written with spaces,
  line breaks and escaped accents. Ideogram's own tools expect compact UTF-8
  JSON and flag the escapes. The files are now written in that form.
