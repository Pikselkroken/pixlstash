- Fixed: in a large library, each time new pictures arrived, the matching of
  similar pictures briefly needed about three times as much memory as the
  picture data it keeps while it loaded that data. It now loads it into a
  single copy.
