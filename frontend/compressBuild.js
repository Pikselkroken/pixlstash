import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

/**
 * Vite plugin: writes a gzip copy beside each script and style sheet of the
 * build. The server sends that copy (`BuildAssets` in `pixlstash/server.py`),
 * so it never compresses anything while it answers.
 *
 * gzip and not brotli: a browser asks for brotli only over HTTPS or on
 * localhost, and most PixlStash servers are reached over plain HTTP.
 */
export default function compressBuild() {
  return {
    name: "pixlstash-compress-build",
    apply: "build",
    writeBundle({ dir }, bundle) {
      for (const name of Object.keys(bundle)) {
        if (!/\.(js|css)$/.test(name)) continue;
        const file = join(dir, name);
        writeFileSync(`${file}.gz`, gzipSync(readFileSync(file), { level: 9 }));
      }
    },
  };
}
