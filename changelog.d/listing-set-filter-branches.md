- Fixed: in the API, listing or counting pictures with
  `character_id=UNASSIGNED` or `only_deleted=true` ignored `set_id` and
  `set_ids` and answered for the whole library. Both now keep to the set.
