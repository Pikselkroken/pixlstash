- Fixed: a power cut shortly after a watch folder set to delete after import
  imported a picture could leave the library copy empty, with the original
  already deleted. The copy is now flushed to disk before the original goes.
