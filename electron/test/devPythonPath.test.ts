import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import { dropUserPythonSetup } from '../src/backend/pythonFlags';
import { devPythonPath } from '../src/backend/ServerProcess';

describe('devPythonPath — a dev launch imports its own checkout', () => {
  it('puts the checkout first when nothing is set', () => {
    assert.equal(devPythonPath('/home/me/branch-a', undefined, ':'), '/home/me/branch-a');
    assert.equal(devPythonPath('/home/me/branch-a', '', ':'), '/home/me/branch-a');
  });

  it('keeps the shell\'s entries after the checkout', () => {
    assert.equal(
      devPythonPath('/home/me/branch-a', '/home/me/extra:/opt/lib', ':'),
      '/home/me/branch-a:/home/me/extra:/opt/lib',
    );
  });

  it('moves another checkout the shell put first behind this one', () => {
    // The failure this exists for: a PYTHONPATH (or a venv) naming a different
    // branch must not win over the checkout the app was built from.
    assert.equal(
      devPythonPath('/home/me/branch-a', '/home/me/branch-b:/home/me/branch-a', ':'),
      '/home/me/branch-a:/home/me/branch-b',
    );
  });

  it('uses the platform separator on Windows', () => {
    assert.equal(
      devPythonPath('C:\\src\\branch-a', 'C:\\lib', ';'),
      'C:\\src\\branch-a;C:\\lib',
    );
  });

});

describe("dropUserPythonSetup — the installed app runs on its own Python only", () => {
  it("takes out the user's folders and standard library, and nothing else", () => {
    const env = { PYTHONPATH: '/opt/lib', PYTHONHOME: '/opt/python', PYTHONUTF8: '1', PATH: '/bin' };
    dropUserPythonSetup(env);
    assert.deepEqual(env, { PYTHONUTF8: '1', PATH: '/bin' });
  });

  // Source text: importing main.ts would start the app.
  it('runs in the installed app, and not in a dev run, which needs PYTHONPATH', () => {
    const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');
    assert.match(main, /^if \(!isDevBackend\(\)\) dropUserPythonSetup\(process\.env\);$/m);
  });
});
