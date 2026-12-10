- Fixed: a text search sent back every picture that matched, so a common word
  in a large library meant a long wait. It now sends back at most 10,000, the
  most the picture grid asks for.
