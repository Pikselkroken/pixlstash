- Fixed: editing a picture through the API changes only what a person edits:
  its description, rating, tags, favourite, project and stack. Fields PixlStash
  keeps itself, such as where the file is stored, which folder holds it,
  whether it is in the Scrapheap and its hashes, are ignored in such a request.
