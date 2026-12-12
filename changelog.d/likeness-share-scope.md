- Fixed: a share link could score one of its pictures against any person in
  the library, including people the link does not show, and so learn how much
  a face in the picture looks like them. The single-picture likeness score now
  refuses a person outside the link, as a reference or as a face filter, and
  its unassigned filter counts only the people and sets the link shows.
