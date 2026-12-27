- Fixed: updating or uninstalling the Windows desktop app no longer deletes a
  picture library, or any other files of yours, kept inside its install folder.
  Only the app's own files are removed. A folder link (junction) is removed as a
  link only, and the folder it leads to stays. The fix also protects the update
  from an older version, but not uninstalling that older version without updating
  first.
