- Fixed: a watch-folder import that ran for over a minute could give a picture
  two entries in the library when the library's own scan found the new file
  first. Deleting either entry for good also deleted the file the other one
  still showed.
- Fixed: an image plugin's edit of a picture in a reference folder could get two
  entries in the library when the folder's scan found the new file before the
  edit was saved.
- Fixed: an import could change the tags of a picture in a locked set.
- Fixed: a picture the library's scan found before an import saved it now gets
  the import's file name, date, captions and description.
- Fixed: a picture the library's scan found before an import saved it kept its
  old smart score when the import added a flaw tag such as "watermark" from a
  caption file.
