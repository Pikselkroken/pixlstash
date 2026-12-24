- Fixed: a workflow that resizes its input picture to fit the model, or
  resizes its result to paste it back, is now known not to upscale. The
  upscale you add in the Run popup now runs on these workflows, ten of the
  built-ins among them, instead of being left out. Upscale… stops warning that
  their pictures were already upscaled, and a workflow read from such a
  picture shows an Upscale stage only when it really upscales.
