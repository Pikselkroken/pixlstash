- Fixed: a library backup could end without an error and then be refused with
  "Refusing non-regular archive member" when you restored it. This happened
  when a snapshot in the library held a freckle map, when you had just dragged
  or copied a picture out of the desktop app, or when two names in the library
  folder were one linked file. Such libraries are now backed up in full, and
  the backups that older versions made of them can be restored.
