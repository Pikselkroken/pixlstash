- Fixed: with a proxy set in the environment (HTTP_PROXY, HTTPS_PROXY or
  ALL_PROXY), PixlStash sent the prompts and pictures of a ComfyUI run through
  that proxy, and followed a redirect from ComfyUI to another host. Every
  request of a run now goes straight to the ComfyUI address in Settings, as the
  connection check already did. A ComfyUI that can only be reached through a
  proxy, or that redirects, can no longer run workflows.
