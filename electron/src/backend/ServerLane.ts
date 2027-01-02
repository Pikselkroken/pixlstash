import { StartStoppedError } from './ServerProcess';

/**
 * Runs everything that starts or stops the backend one after another.
 *
 * Two servers on one library lock each other out, and a launch that overlaps a
 * stop can open pack files the stop was meant to release. So each piece of such
 * work takes a turn here, and only the newest launch may bring a server up: it
 * ends the start before it at once instead of waiting for it.
 */
export class ServerLane {
  private tail: Promise<void> = Promise.resolve();
  /** Goes up with every launch and on a quit; a turn with a lower number has been replaced. */
  private newest = 0;
  /** The number of the turn under way, null between turns. */
  private current: number | null = null;
  private lastLaunch: { number: number; outcome: Promise<void> } | null = null;
  /** The app is quitting: no turn may begin any more. */
  private closed = false;

  /** @param endStart Stops the server the turn under way is starting. */
  constructor(private readonly endStart: () => void) {}

  /** Whether the turn under way may no longer bring a server up. */
  get replaced(): boolean {
    return this.current !== null && this.current < this.newest;
  }

  /**
   * Take a turn that ends with a running server, in place of every start asked
   * for before it. A launch that is itself replaced ends as the newer one does,
   * so whoever asked for it still learns how the server came up.
   */
  launch(job: () => Promise<void>): Promise<void> {
    this.cancelStarts();
    const outcome = this.run(job);
    this.lastLaunch = { number: this.newest, outcome };
    return outcome;
  }

  /** Take a turn without ending the start before it. */
  run(job: () => Promise<void>): Promise<void> {
    const number = this.newest;
    const turn = this.tail.then(async () => {
      // The app exits as soon as its server is gone, so file work that begins now
      // could be cut off half way.
      if (this.closed) throw new StartStoppedError();
      this.current = number;
      try {
        await job();
      } finally {
        this.current = null;
      }
    });
    // The next turn waits for this one to end, however it ends. The caller gets
    // the error itself, from the promise returned below.
    this.tail = turn.catch(() => undefined);
    return turn.catch((error) => {
      const newer = this.lastLaunch;
      if (error instanceof StartStoppedError && newer && newer.number > number) return newer.outcome;
      throw error;
    });
  }

  /**
   * For a quit: end the start under way and begin no other turn, whether it is
   * waiting already or asked for later. A turn whose job has begun keeps running.
   */
  close(): void {
    this.closed = true;
    this.cancelStarts();
  }

  /** End every start asked for so far. */
  private cancelStarts(): void {
    this.newest += 1;
    if (this.current !== null) this.endStart();
  }
}
