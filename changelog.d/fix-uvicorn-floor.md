- PixlStash now requires uvicorn 0.53.0 or newer, the web server it runs on.
  With 0.50 to 0.52.0, a browser tab that stopped reading live updates made
  the server hold every update for it in memory, without limit. Please update.
