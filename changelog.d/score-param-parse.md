- Fixed: a minimum or maximum score that is not a whole number, such as
  `1.0`, made the picture list, count and stream fail with a server error.
  They now refuse it with a validation error, as search already does.
