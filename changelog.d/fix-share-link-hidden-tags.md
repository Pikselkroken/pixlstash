- Fixed: a share link or read-only API token could ask for its pictures with
  the tag filter on and get the owner's hidden tags applied, which showed which
  of its pictures carry a tag the owner hides. Only the owner's own views apply
  the hidden tags now.
