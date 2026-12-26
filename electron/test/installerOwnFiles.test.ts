import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';

const electronDir = join(__dirname, '..', '..');
const read = (...path: string[]) => readFileSync(join(electronDir, ...path), 'utf8');

function macroBody(script: string, name: string): string {
  const body = new RegExp(`^!macro ${name}\\b.*\\n([\\s\\S]*?)^!macroend`, 'm').exec(script);
  assert.ok(body, `installer.nsh must define ${name}`);
  // Comments may name what the code must not do.
  return body[1].replace(/^\s*#.*$/gm, '');
}

describe('Windows installer', () => {
  it('removes its own files from the install folder, never the folder with all it holds', () => {
    // electron-builder's own removal is `RMDir /r $INSTDIR`, which deleted a
    // photo library kept in the install folder on every update.
    const script = read('assets', 'installer.nsh');
    const removal = macroBody(script, 'customRemoveFiles');
    assert.match(removal, /pixlForEachAppEntry pixlRemoveDir pixlRemoveFile/);
    assert.doesNotMatch(removal, /RMDir\s+\/r/i);
    assert.match(macroBody(script, 'pixlRemoveDir'), /^\s*RMDir \/r "\$INSTDIR\$\{ENTRY\}"\s*$/);

    // A folder we ship but do not list here would stay on disk after an uninstall.
    const entries = [
      ...macroBody(script, 'pixlForEachAppEntry').matchAll(/_MACRO\} "(.*)"$/gm),
    ].map((match) => match[1]);
    const shipped = JSON.parse(read('package.json')).build.extraResources.map(
      (resource: { to: string }) => `\\resources\\${resource.to}`,
    );
    const accels = /OVERLAY_ACCELS: Accel\[\] = \[(.*)\]/.exec(
      read('src', 'backend', 'BackendManager.ts'),
    );
    assert.ok(accels);
    for (const [, accel] of accels[1].matchAll(/'(\w+)'/g)) shipped.push(`\\backends\\${accel}`);
    assert.deepEqual(shipped.filter((entry: string) => !entries.includes(entry)), []);
    // Each entry goes with all it holds, so none may be a folder that is shared.
    for (const entry of entries) {
      assert.match(entry, /^(\\[^\\]+)+$/);
      assert.ok(!['\\resources', '\\backends'].includes(entry), `${entry} may hold other files`);
    }

    // An update runs the uninstaller the old version left on disk. Up to 2.1.1
    // that is the stock one, so ours must be in its place before it starts.
    assert.match(
      macroBody(script, 'customHeader'),
      /Section "-PixlReplaceOldUninstaller"\s+!insertmacro pixlReplaceOldUninstaller HKCU/,
    );
  });

  it('takes a folder link away before any step that would go into it', () => {
    // `RMDir /r` and electron-builder's un.atomicRMDir both follow a junction,
    // so a `backends` folder linked to another place lost what that place held.
    const script = read('assets', 'installer.nsh');
    const removal = macroBody(script, 'customRemoveFiles');
    const intoFolders = removal.search(/pixlStageDir|pixlRemoveDir|RMDir/);
    const links = removal.slice(0, intoFolders);
    assert.match(links, /pixlForEachAppEntry pixlRemoveLinks /);
    assert.match(links, /\$\{If\} \$R0 != 0\s+Abort/);
    // An entry can also be reached through a link in place of its parent.
    const parents = [
      ...macroBody(script, 'pixlForEachAppEntry').matchAll(/_MACRO\} "(\\[^"\\]+)\\/gm),
    ].map((match) => match[1]);
    assert.ok(parents.includes('\\backends'));
    for (const parent of parents) {
      assert.ok(links.includes(`pixlRemoveLink "$INSTDIR${parent}"`), parent);
    }
  });
});
