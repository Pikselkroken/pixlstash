- Fixed: the MCP server now refuses a set, person or project filter that is not
  an id, such as a name. Before, the filter could be ignored, so the answer was
  for the whole library.
