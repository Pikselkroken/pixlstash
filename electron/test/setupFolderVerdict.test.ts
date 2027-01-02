import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import vm from 'node:vm';

const script = readFileSync(join(__dirname, '..', '..', 'src', 'renderer', 'setup.js'), 'utf8');

/** The source of one top-level function of the setup page. */
function source(name: string): string {
  const found = new RegExp(`^(?:async )?function ${name}\\([\\s\\S]*?^\\}`, 'm').exec(script);
  assert.ok(found, `setup.js has no top-level function ${name}`);
  return found[0];
}

type Inspection = Record<string, unknown>;

/**
 * Run the page's own `inspect()` on what the folder check answered and return
 * what the person sees. `setup.js` is a plain script with no module boundary to
 * import, so its functions run here against stand-ins for the page's elements.
 */
async function verdictFor(answer: () => Promise<Inspection>, mode = 'open') {
  let title = '';
  const els = {
    next: { disabled: false },
    hint: { textContent: '' },
    verdict: { dataset: {} as Record<string, string>, querySelector: () => ({}) },
    verdictTitle: {
      set textContent(text: string) {
        title = text;
      },
      set innerHTML(html: string) {
        title = html;
      },
    },
    verdictSub: { textContent: '' },
    verdictStats: { innerHTML: '' },
  };
  const context = vm.createContext({
    els,
    api: { inspectSetupPath: answer },
    console: { error: () => {} },
    renderSteps: () => {},
    updateLegacyIdentityVisibility: () => {},
    humanBytes: String,
    count: String,
    LOGO: '',
    WORDMARK: 'PixlStash',
  });
  const functions = ['setVerdict', 'renderVerdict', 'inspect'].map(source).join('\n');
  await vm.runInContext(
    `let mode = '${mode}', inspection = null, inspectSeq = 0;\n${functions}\ninspect('/pictures');`,
    context,
  );
  return { title, canContinue: !els.next.disabled };
}

const nothingFound = {
  exists: true,
  isLibrary: false,
  pictureCount: 0,
  pictureBytes: 0,
  truncated: false,
  freeBytes: 1000,
  library: null,
};

describe('the setup page’s verdict on a folder it could not read to the end', () => {
  const notChecked = { title: 'Could not check the whole folder', canContinue: true };

  it('does not call a folder empty when the check stopped early', async () => {
    const verdict = await verdictFor(async () => ({ ...nothingFound, truncated: true }));
    assert.deepEqual(verdict, notChecked);
  });

  it('does not call a library empty when neither it nor the whole folder was read', async () => {
    const verdict = await verdictFor(async () => ({
      ...nothingFound,
      isLibrary: true,
      truncated: true,
    }));
    assert.deepEqual(verdict, notChecked);
  });

  it('does not call a folder empty when the check failed', async () => {
    const verdict = await verdictFor(async () => {
      throw new Error('the drive went away');
    });
    assert.deepEqual(verdict, notChecked);
  });

  it('still counts the pictures it saw before it stopped', async () => {
    const verdict = await verdictFor(async () => ({
      ...nothingFound,
      pictureCount: 500,
      truncated: true,
    }));
    assert.deepEqual(verdict, { title: '500+ pictures found here', canContinue: true });
  });

  it('still refuses a folder that was read to the end and holds no pictures', async () => {
    const verdict = await verdictFor(async () => nothingFound);
    assert.deepEqual(verdict, { title: 'No pictures in this folder', canContinue: false });
  });

  it('still calls a library empty when the library itself says so', async () => {
    const verdict = await verdictFor(async () => ({
      ...nothingFound,
      isLibrary: true,
      truncated: true,
      library: { pictures: 0, people: 0, tags: 0 },
    }));
    assert.match(verdict.title, /library found here, and it is empty/);
  });
});
