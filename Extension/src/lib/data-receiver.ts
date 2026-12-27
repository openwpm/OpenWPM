/**
 * Shared shape of the object instruments use to persist records and content.
 *
 * In production this is the `loggingdb` module namespace; the instruments only
 * ever touch `saveRecord` / `saveContent`, so this narrow interface is enough
 * to type their constructors without coupling to the full module.
 */
export interface DataReceiver {
  getVisitId(): number | null;
  /**
   * `visitId` defaults to the current visit. A handler that awaits before
   * saving must pass the one it started with, the visit may have ended since.
   */
  saveRecord(instrument: string, record: object, visitId?: number | null): void;
  saveContent(content: string | Uint8Array, contentHash: string): Promise<void>;
  logDebug(msg: string): void;
  logWarn(msg: string): void;
  logError(msg: string): void;
}

const running = new Map<Promise<void>, string>();

/** The events whose handlers still run, once for each handler. */
export const runningHandlers = () => [...running.values()];

/**
 * Waits until no handler runs, at most `timeout` ms.
 *
 * @returns the events of those that still run
 */
export const handlersDone = async (timeout: number) => {
  const limit = new Promise((resolve) => setTimeout(resolve, timeout));
  const allDone = async () => {
    while (running.size) {
      await Promise.all(running.keys());
    }
  };
  await Promise.race([allDone(), limit]);
  return runningHandlers();
};

/** Without it, a handler that hangs would hold up every later visit. */
export const forgetHandlers = () => running.clear();

/**
 * Counts an event handler as running, and logs its rejection, which loses its
 * record and reaches no other log.
 */
export const trackHandler = (
  dataReceiver: DataReceiver,
  event: string,
  handler: Promise<void>,
) => {
  const finish = async () => {
    await handler.catch((error) => {
      dataReceiver.logError(
        `${event} handler failed: ${error}\n${error?.stack}`,
      );
    });
    running.delete(done);
  };
  const done = finish();
  running.set(done, event);
};
