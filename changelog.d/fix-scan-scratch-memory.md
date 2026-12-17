- Fixed: a tag review over a large library could use several gigabytes of
  memory while it compared pictures, enough to stop the app on a smaller
  computer. The comparison's working memory now stays at about 256 MB, however
  large the library is. The picture data it compares still takes about 4 KB a
  picture, about 400 MB per 100,000 pictures.
