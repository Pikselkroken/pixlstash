- Fixed: a model folder in a restricted system directory, or one a link now
  leads into, is no longer scanned, watched or searched for a missing model.
  Such a Downloads folder is no longer emptied, such a default or download
  folder no longer receives added files, downloads or trained LoRAs, and
  training no longer writes its runs into such an ai-toolkit folder; the log or
  the error says which folder and why, and its row in Settings › Model folders
  says "Not scanned" and gives the reason.
