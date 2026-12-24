- Fixed: importing many large pictures at once now works through a proxy that
  limits the size of an upload. The app sends about 90 MB at a time, and still
  shows one import.
- Improved: when an upload is refused as too large, the app now says so and
  points to the size limit of the proxy.
