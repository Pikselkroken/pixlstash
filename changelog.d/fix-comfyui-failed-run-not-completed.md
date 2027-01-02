- Fixed: a ComfyUI run that failed or was interrupted after an earlier node had
  saved a picture was shown as completed. The saved picture is still imported,
  and the run now ends as failed, or as out of GPU memory, with the node and
  the reason.
