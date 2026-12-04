- Fixed: a project export could name ZIP members outside its folder (a project
  named `..`, or an attachment uploaded as `../../x`), which an unzip tool then
  writes outside the folder it extracts to. Every name in the archive is now
  one plain file or folder name.
