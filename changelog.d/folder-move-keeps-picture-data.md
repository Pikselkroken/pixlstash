- Moving a reference folder, or moving pictures into one, through the API keeps the pictures' tags, score and sets when the folder is scanned at the same moment.
- Fixed: removing a reference folder through the API no longer deletes a picture
  whose file a failed move left in another place. The removal is refused until
  that place is added as a reference folder.
