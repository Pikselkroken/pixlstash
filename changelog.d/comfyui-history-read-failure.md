- Fixed: a ComfyUI run was reported as failed when ComfyUI was slow to answer
  one of PixlStash's checks on it while the run went on, and the pictures
  PixlStash fetches from ComfyUI once a run ends were not imported. A run now
  ends that way only when ComfyUI has not answered for half a minute.
