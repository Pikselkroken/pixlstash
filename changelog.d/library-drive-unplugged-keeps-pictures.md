- Fixed: a drive, network share or Docker volume inside your library folder can
  now be unplugged without losing its pictures. They used to leave the library,
  and came back without tags, scores, people and sets. PixlStash has to scan the
  library once with the drive connected before it knows about it.
- Fixed: with caption sync on, a scan no longer reads or writes caption files in
  the empty folder that an unplugged drive leaves behind. This could replace the
  tags of pictures on the drive, in the library folder and in reference folders.
