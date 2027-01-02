import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';

const ELECTRON = join(__dirname, '..', '..');
const { build } = JSON.parse(readFileSync(join(ELECTRON, 'package.json'), 'utf8'));

describe('oldest macOS the Mac app opens on', () => {
  it('is the oldest one the bundled Python packages load on', () => {
    // The onnxruntime and torch wheels are built for macOS 14, and onnxruntime
    // needs C++ library functions that macOS 13 lacks. Without this value the
    // window opens on macOS 13 and the server behind it never starts.
    assert.equal(build.mac.minimumSystemVersion, '14.0');
  });

  it('is the one the download page names', () => {
    const page = readFileSync(join(ELECTRON, '..', '.github', 'release-assets.md'), 'utf8');
    const row = page.split('\n').find((line) => line.includes('mac-arm64.dmg'));
    const major = build.mac.minimumSystemVersion?.split('.')[0];
    assert.match(row ?? '', new RegExp(`macOS ${major} or later`));
  });
});
