- Fixed: an AI agent connected with `pixlstash-mcp` could not reach the desktop
  app unless remote access was on. It now finds the desktop app's own address,
  which can change at each start. Connect AI agent also says when the Shell
  command setting is off, since the agent cannot start `pixlstash-mcp` without
  it.
