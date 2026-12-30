declare namespace browser.profileDirIO {
  export function readFile(filename: string): Promise<string>;
  export function writeFile(
    filename: string,
    content: string,
  ): Promise<boolean>;
}

declare namespace browser.sockets {
  export const onDataReceived: {
    // `data` is a UTF-8 string for the "j"/"u" tags (isJson is true only for
    // "j") and a raw Uint8Array for the "n" (no-serialization) tag, mirroring
    // the Python reader (socket_interface._parse).
    addListener(
      receiver: (
        socketId: number,
        data: string | Uint8Array,
        isJson: boolean,
        // Sends to whoever sent the data.
        connection: SendingSocketId,
      ) => void,
    ): void;
  };
  export type ServerSocketId = number;
  export function createServerSocket(): Promise<ServerSocketId>;
  export function startListening(id: ServerSocketId): void;
  export type SendingSocketId = number;
  export function createSendingSocket(): Promise<SendingSocketId>;
  export function connect(
    id: SendingSocketId,
    host: string,
    port: number,
  ): void;
  // Returns true on a successful framed write, false if the write failed
  // (e.g. the connection dropped) or the socket id is unknown.
  export function sendData(
    id: SendingSocketId,
    data: string,
    json: boolean,
  ): boolean;
  export function close(id: SendingSocketId | ServerSocketId): void;
}

/**
 * Privileged actor that runs the stealth JS instrument in every content realm.
 *
 * See ``bundled/privileged/stealthInstrument/``. ``enable`` registers the window
 * actor (and the ``resource://openwpm/`` substitution it needs) and rejects if
 * it cannot; ``onRecord`` delivers each instrumentation record, with the
 * tab/frame identity resolved in the parent process, and the results of calls.
 */
declare namespace browser.stealthInstrument {
  export function enable(settings?: unknown): Promise<void>;
  export const onRecord: {
    addListener(receiver: (record: any) => void): void;
    removeListener(receiver: (record: any) => void): void;
  };
}

/** Knows which windows of pages are open, also after their tab has closed. */
declare namespace browser.pageWindows {
  export function count(endUnusedProcesses: boolean): Promise<{
    windows: number;
    processes: number;
    updateChecks: number;
    workerSetups: number;
    newRegistrations: string[];
  }>;
  export const onChanged: {
    addListener(receiver: () => void): void;
  };
}

/** Reports the JS call stack that initiated a request. */
declare namespace browser.stackDump {
  export function enable(): Promise<void>;
  export const onStackAvailable: {
    addListener(receiver: (requestId: string, stack: string) => void): void;
  };
}

/** Reports every localStorage and sessionStorage change made by a page. */
declare namespace browser.storageInstrument {
  export interface Text {
    /** UTF-8 if a Uint8Array. */
    data: string | Uint8Array<ArrayBuffer> | null;
    /** Length in UTF-16 units before `data` was cut; absent if it is complete. */
    fullLength?: number;
  }
  export interface StorageChange {
    storageType: "local" | "session";
    /** Null when the whole storage was cleared. */
    key: Text;
    oldValue: Text;
    /** Null when the key was removed. */
    newValue: Text;
    timeStamp: number;
    documentUrl: string;
    // Absent if the window is unknown.
    origin?: string;
    partitionKey?: string;
    topLevelUrl?: string;
    frameId?: number;
    tabId?: number;
    windowId?: number;
  }
  export function enable(
    maxKeyLength: number,
    maxValueLength: number | null,
  ): Promise<void>;
  /** Hex digest, computed synchronously. */
  export function sha256(buffer: ArrayBuffer): string;
  export const onChanged: {
    addListener(receiver: (change: StorageChange) => void): void;
    removeListener(receiver: (change: StorageChange) => void): void;
  };
}
