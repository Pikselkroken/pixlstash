- Fixed: a Studio scene name longer than 200 characters could not be saved,
  and the message did not say why. The name fields now stop at 200 characters,
  and duplicating a scene with a long name cuts the copy's name to fit.
- Fixed: when a text is too long to save, such as the name of a recipe, the
  message now names the limit. It said only "Request failed with status code
  422".
