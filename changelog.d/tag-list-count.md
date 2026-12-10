- Fixed: the tag list behind the search field, the filter menu's Tags and the
  tag field took seconds to load in a large library, as counting each tag
  looked up the picture of every tag row. Tags are now counted from their own
  index, in about a quarter of the time.
