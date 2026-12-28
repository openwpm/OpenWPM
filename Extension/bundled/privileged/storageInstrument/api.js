"use strict";

// A block, because the API scripts of an extension share one lexical scope and
// stealthInstrument declares some of the same names.
{
  const { ExtensionParent } = ChromeUtils.importESModule(
    "resource://gre/modules/ExtensionParent.sys.mjs",
  );
  const { WebNavigationFrames } = ChromeUtils.importESModule(
    "resource://gre/modules/WebNavigationFrames.sys.mjs",
  );

  const CHANGE_MESSAGE = "openwpm-storage-change";
  const MAX_DESTROYED_WINDOWS = 1000;

  /**
   * Runs in every process. Firefox notifies `dom-storage2-changed` for each
   * change, in the process that made it. Unlike `MozLocalStorageChanged`, which
   * needs a current window, it covers writes during pagehide and in frames
   * removed right after the write.
   */
  function observeStorageChanges(
    message,
    stopMessage,
    maxKeyLength,
    maxValueLength,
  ) {
    const encoder = new TextEncoder();

    // Runs on the page's main thread. A string of the event is cloned unit by
    // unit, for which long ones take ten times as long as bytes. UTF-8 cannot
    // encode lone surrogates.
    function pack(text, maxLength) {
      if (text === null) {
        return { data: null };
      }
      const fullLength = text.length > maxLength ? text.length : undefined;
      if (fullLength) {
        const splitsPair = text.codePointAt(maxLength - 1) > 0xffff;
        text = text.slice(0, splitsPair ? maxLength - 1 : maxLength);
      }
      const data =
        text.length > 1000 && text.isWellFormed() ? encoder.encode(text) : text;
      return { data, fullLength };
    }

    // The notification is asynchronous: by then the change's window proxy can
    // show the next document, so realms are told apart by their Object.prototype.
    // It must not be reached through named properties of the Storage, which
    // would read stored items.
    const innerWindowIds = new WeakMap();
    const onGlobalCreated = (win) => {
      innerWindowIds.set(
        win.Object.prototype,
        win.windowGlobalChild?.innerWindowId,
      );
    };

    const onStorageChanged = (event, _topic, storageType) => {
      const { storageArea } = event;
      // Null for a change made, and reported, in another process.
      if (!storageArea) {
        return;
      }
      const realm = Object.getPrototypeOf(Object.getPrototypeOf(storageArea));
      Services.cpmm.sendAsyncMessage(message, {
        innerWindowId: innerWindowIds.get(realm),
        url: event.url,
        storageType: storageType === "localStorage" ? "local" : "session",
        key: pack(event.key, maxKeyLength),
        oldValue: pack(event.oldValue, maxValueLength),
        newValue: pack(event.newValue, maxValueLength),
        timeStamp: Date.now(),
      });
    };

    const observers = [
      [onGlobalCreated, "content-document-global-created"],
      [onStorageChanged, "dom-storage2-changed"],
    ];
    for (const [observer, topic] of observers) {
      Services.obs.addObserver(observer, topic);
    }
    Services.cpmm.addMessageListener(stopMessage, function stop() {
      Services.cpmm.removeMessageListener(stopMessage, stop);
      for (const [observer, topic] of observers) {
        Services.obs.removeObserver(observer, topic);
      }
    });
  }

  // A data: URL, because a content process started before the extension was
  // installed cannot read the XPI.
  const processScript = (...args) =>
    "data:application/javascript," +
    encodeURIComponent(
      `(${observeStorageChanges})(...${JSON.stringify([CHANGE_MESSAGE, STOP_MESSAGE, ...args])})`,
    );
  let loadedScript = null;
  // Unique, because it can arrive after a reloaded extension's script has run.
  const STOP_MESSAGE = `openwpm-storage-stop-${Services.uuid.generateUUID()}`;

  /** Inner window id -> `{ windowGlobal, tab }`, until the window is destroyed. */
  const liveWindows = new Map();
  /** Inner window id -> its last description, for changes that arrive later. */
  const destroyedWindows = new Map();

  /** `{ tabId, windowId }` of a window global's tab, or null. */
  function tabOf(windowGlobal) {
    const browser = windowGlobal.browsingContext?.top?.embedderElement;
    const data =
      browser &&
      ExtensionParent.apiManager.global.tabTracker.getBrowserData(browser);
    return data?.tabId > 0 ? data : null;
  }

  function describe(entry) {
    const { windowGlobal } = entry;
    // A tab can move to another window. A closed one has none: keep the last.
    entry.tab = tabOf(windowGlobal) ?? entry.tab;
    const principal = windowGlobal.documentStoragePrincipal;
    return {
      isContent:
        principal.isContentPrincipal &&
        !principal.addonPolicy &&
        !principal.schemeIs("about") &&
        // Firefox's PDF viewer
        !principal.schemeIs("resource"),
      origin: principal.originNoSuffix,
      partitionKey: principal.originAttributes.partitionKey,
      documentUrl: windowGlobal.documentURI?.spec,
      topLevelUrl: windowGlobal.topWindowContext?.documentURI?.spec,
      frameId: WebNavigationFrames.getFrameId(windowGlobal.browsingContext),
      tabId: entry.tab?.tabId,
      windowId: entry.tab?.windowId,
    };
  }

  function onWindowCreated(windowGlobal) {
    const entry = { windowGlobal, tab: null };
    liveWindows.set(windowGlobal.innerWindowId, entry);
    entry.tab = tabOf(windowGlobal);
  }

  function onWindowDestroyed(windowGlobal) {
    const id = windowGlobal.innerWindowId;
    const entry = liveWindows.get(id);
    if (!entry) {
      return;
    }
    liveWindows.delete(id);
    destroyedWindows.set(id, describe(entry));
    if (destroyedWindows.size > MAX_DESTROYED_WINDOWS) {
      destroyedWindows.delete(destroyedWindows.keys().next().value);
    }
  }

  const WINDOW_OBSERVERS = [
    [onWindowCreated, "window-global-created"],
    [onWindowDestroyed, "window-global-destroyed"],
  ];

  this.storageInstrument = class extends ExtensionAPI {
    getAPI(context) {
      return {
        storageInstrument: {
          async enable(maxKeyLength, maxValueLength) {
            for (const [observer, topic] of WINDOW_OBSERVERS) {
              Services.obs.addObserver(observer, topic);
            }
            loadedScript = processScript(
              maxKeyLength,
              maxValueLength ?? Number.MAX_SAFE_INTEGER,
            );
            Services.ppmm.loadProcessScript(loadedScript, true);
          },

          onChanged: new ExtensionCommon.EventManager({
            context,
            name: "storageInstrument.onChanged",
            register: (fire) => {
              const listener = ({ data }) => {
                const { innerWindowId, url, ...change } = data;
                const entry = liveWindows.get(innerWindowId);
                const source = entry
                  ? describe(entry)
                  : destroyedWindows.get(innerWindowId);
                if (source && !source.isContent) {
                  return;
                }
                fire.async({ documentUrl: url, ...source, ...change });
              };
              Services.ppmm.addMessageListener(CHANGE_MESSAGE, listener);
              return () => {
                Services.ppmm.removeMessageListener(CHANGE_MESSAGE, listener);
              };
            },
          }).api(),
        },
      };
    }

    onShutdown() {
      if (!loadedScript) {
        return;
      }
      for (const [observer, topic] of WINDOW_OBSERVERS) {
        Services.obs.removeObserver(observer, topic);
      }
      Services.ppmm.removeDelayedProcessScript(loadedScript);
      Services.ppmm.broadcastAsyncMessage(STOP_MESSAGE);
    }
  };
}
