import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';

const { build } = JSON.parse(readFileSync(join(__dirname, '..', '..', 'package.json'), 'utf8'));

describe('fuses of the packaged app', () => {
  it('ignore ELECTRON_RUN_AS_NODE, NODE_OPTIONS and --inspect', () => {
    // Each lets another program start the signed binary and run its own code
    // as PixlStash, with the folder access macOS granted to PixlStash.
    assert.equal(build.electronFuses?.runAsNode, false);
    assert.equal(build.electronFuses?.enableNodeOptionsEnvironmentVariable, false);
    assert.equal(build.electronFuses?.enableNodeCliInspectArguments, false);
  });

  it('leave an unsigned Apple Silicon build able to start', () => {
    // Flipping a fuse rewrites the binary. A signed build is signed after it;
    // an unsigned one keeps the old signature, which arm64 macOS then refuses.
    assert.equal(build.electronFuses?.resetAdHocDarwinSignature, true);
  });
});
