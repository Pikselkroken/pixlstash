import assert from 'node:assert/strict';
import { it } from 'node:test';
import { ServerLane } from '../src/backend/ServerLane';
import { StartStoppedError } from '../src/backend/ServerProcess';

const tick = () => new Promise((resolve) => setImmediate(resolve));

/** A lane whose turns are started by hand and ended by hand or by `endStart`. */
function lane() {
  const log: string[] = [];
  let end: ((error?: Error) => void) | null = null;
  const serverLane = new ServerLane(() => end?.(new StartStoppedError()));
  const job = (name: string) => async () => {
    if (serverLane.replaced) throw new StartStoppedError();
    log.push(`${name} starts`);
    await new Promise<void>((resolve, reject) => {
      end = (error) => (error ? reject(error) : resolve());
    });
    log.push(`${name} is up`);
  };
  return { serverLane, log, job, finish: (error?: Error) => end?.(error) };
}

it('ends the start under way, skips the one waiting, and gives both the newest result', async () => {
  const { serverLane, log, job, finish } = lane();
  const launches = ['first', 'second', 'third'].map((name) => {
    const launched = serverLane.launch(job(name));
    return launched;
  });
  await tick();
  assert.deepEqual(log, ['third starts']);
  finish(new Error('no disk'));
  for (const launched of launches) await assert.rejects(launched, /no disk/);
});

it('ends a start that is already under way', async () => {
  const { serverLane, log, job, finish } = lane();
  const first = serverLane.launch(job('first'));
  await tick();
  const second = serverLane.launch(job('second'));
  await tick();
  assert.deepEqual(log, ['first starts', 'second starts']);
  finish();
  await Promise.all([first, second]);
  assert.deepEqual(log, ['first starts', 'second starts', 'second is up']);
});

it('lets other work wait for the start before it, and runs on after a failure', async () => {
  const { serverLane, log, job, finish } = lane();
  const launched = serverLane.launch(job('launch'));
  const moved = serverLane.run(async () => void log.push('move'));
  await tick();
  assert.deepEqual(log, ['launch starts']);
  finish(new Error('no disk'));
  await assert.rejects(launched, /no disk/);
  await moved;
  assert.deepEqual(log, ['launch starts', 'move']);
});

it('still does the file work of a launch that a newer one replaces', async () => {
  const { serverLane, log, job, finish } = lane();
  const running = serverLane.launch(job('first'));
  await tick();
  const removed = serverLane.launch(async () => {
    log.push('remove the pack');
    await job('second')();
  });
  const newest = serverLane.launch(job('third'));
  await tick();
  finish();
  await Promise.all([running, removed, newest]);
  assert.deepEqual(log, ['first starts', 'remove the pack', 'third starts', 'third is up']);
});

it('ends the start under way on a quit, and begins no other turn', async () => {
  const { serverLane, log, job } = lane();
  const fileWork = (name: string) => async () => void log.push(name);
  const running = serverLane.launch(job('first'));
  await tick();
  const waiting = [serverLane.run(fileWork('move')), serverLane.launch(fileWork('remove'))];
  serverLane.close();
  const later = [serverLane.run(fileWork('late move')), serverLane.launch(fileWork('late install'))];
  for (const turn of [running, ...waiting, ...later]) await assert.rejects(turn, StartStoppedError);
  assert.deepEqual(log, ['first starts']);
});

it('lets the file work under way on a quit come to its end', async () => {
  const { serverLane, log } = lane();
  let copied: () => void = () => undefined;
  const moving = serverLane.run(async () => {
    log.push('move starts');
    await new Promise<void>((resolve) => (copied = resolve));
    log.push('move is done');
  });
  await tick();
  serverLane.close();
  copied();
  await moving;
  assert.deepEqual(log, ['move starts', 'move is done']);
});
