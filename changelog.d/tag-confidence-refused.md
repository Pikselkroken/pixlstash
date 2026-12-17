- Fixed: a tag confidence filter in an API request whose confidence is missing
  or not a number from 0 to 1, such as `hat:1.5`, is now refused with a message
  saying so. Search used to ignore a malformed one, the other listings failed
  with a server error, and a number out of range was used as given.
