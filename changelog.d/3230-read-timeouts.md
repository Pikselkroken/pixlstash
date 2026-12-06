- Fixed: while a newly added library was still being tagged and scored, text
  searches, the tag list and the Models tab could take over a minute to answer
  and fail with a timeout. They no longer wait for that background work.
