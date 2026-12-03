- Fixed: a share link could tell which of its pictures were stacked, or
  grouped as undecided duplicates, with pictures it does not cover. Stack
  positions, the stack views, the Stacked and Unstacked filters and the
  "Recently changed stacks" sort now count only the pictures it covers, and a
  picture it covers alone in its stack is shown as unstacked. The link ignores
  a filter by stored stack id or position, and its filter for undecided
  duplicates matches nothing.
- Fixed: under a share link, a look-alike group whose pictures were each
  stacked only with pictures the link does not cover was left out; it now
  shows.
