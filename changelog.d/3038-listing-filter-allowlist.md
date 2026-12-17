- Fixed: a share link could narrow its picture list by values its pictures do
  not show, such as a file hash or recognised text, and so learn them one
  guess at a time. The picture list now answers a filter it does not offer
  with an error, for everyone: that includes filtering by stored stack id or
  stack position, which used to work.
