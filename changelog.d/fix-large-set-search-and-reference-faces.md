- Fixed: a text search inside a very large picture set no longer fails. A
  search among the pictures of a person who appears in very many works too.
- Fixed: a very large picture set now opens and exports without an error.
  Exporting a person who appears in very many pictures works too.
- Fixed: likeness features no longer fail for a person who appears in very
  many pictures. This happened when no reference cluster was picked and few of
  their pictures had 4 or 5 stars. It affected sorting and searching by
  likeness, adding faces and listing reference pictures. It also affected
  ranking character sheets and scoring training previews. They are also
  faster now and use less memory. The same reference faces are still chosen,
  in the same order.
