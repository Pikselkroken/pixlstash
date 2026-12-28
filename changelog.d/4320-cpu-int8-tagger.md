- The PixlStash tagger uses less memory on the CPU. On newer processors, such
  as AMD Zen 4 or 12th-generation Intel Core, it also runs about 1.3 times
  faster. It now uses 8-bit integer math there. A few tags close to their
  threshold can come out differently. To keep full precision, set
  `"cpu_int8": false` in `server-config.json`.
