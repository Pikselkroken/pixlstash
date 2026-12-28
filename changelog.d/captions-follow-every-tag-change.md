- Fixed: with caption files kept in sync, the files beside your pictures now
  also get new tags from the tagger and new descriptions from the captioner. The
  same goes for tags shared by stacking duplicates, tags read during an import
  and folder names taken as tags. Before, the files kept the old text, and a
  later scan could read it back over the new one.
- Fixed: a picture that waits for the tagger is no longer skipped when its tags
  file was changed outside PixlStash and you then remove one of its tags.
- Fixed: when the captioner found no text for a picture, a later tag change no
  longer empties its description file. Asking for a new description does not
  empty it either. Only clearing the description does.
