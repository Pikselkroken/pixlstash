- Fixed: a ComfyUI run was reported as failed, and its finished picture was not
  imported, when ComfyUI was slow or dropped one answer while PixlStash fetched
  the picture. PixlStash now asks again for up to half a minute.
- Fixed: one slow or dropped answer from ComfyUI ended a 3D-figure shoot. The
  shoot now waits for ComfyUI the way every other run does.
