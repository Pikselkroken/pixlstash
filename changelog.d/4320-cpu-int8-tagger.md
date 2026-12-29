- The PixlStash tagger runs about 1.3 times faster on the CPU and uses less
  memory. It now uses 8-bit integer math there. A few tags close to their
  threshold can come out differently. To keep full precision, set
  `"cpu_int8": false` in `server-config.json`.
