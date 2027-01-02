- Fixed: an import or a retag started while a full restore waited for background
  work to stop could run on into the restored library. PixlStash now stops
  taking requests from the start of that wait, and takes them again if the
  restore gives up before replacing the library.
- Fixed: a full restore that gives up because other work is still running now
  says that it did not start, that nothing changed and what was still running.
