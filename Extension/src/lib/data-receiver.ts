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
  logInfo(msg: string): void;
  logDebug(msg: string): void;
  logWarn(msg: string): void;
  logError(msg: string): void;
  logCritical(msg: string): void;
}

/** An event handler's rejection loses its record and reaches no other log. */
export const logRejection = (
  dataReceiver: DataReceiver,
  event: string,
  handler: Promise<void>,
) => {
  handler.catch((error) => {
    dataReceiver.logError(`${event} handler failed: ${error}\n${error?.stack}`);
  });
};
