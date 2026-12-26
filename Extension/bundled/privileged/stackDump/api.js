"use strict";

// A block, because the API scripts of an extension share one lexical scope.
{
  const { ExtensionParent } = ChromeUtils.importESModule(
    "resource://gre/modules/ExtensionParent.sys.mjs",
  );
  // Not a global of API scripts, only of system modules.
  const { ChannelWrapper } = Cu.getGlobalForObject(ExtensionParent);

  const STACK_MESSAGE = "openwpm-stack";
  // Unique, because it can arrive after a reloaded extension's script has run.
  const STOP_MESSAGE = `openwpm-stack-stop-${Services.uuid.generateUUID()}`;
  const MAX_REQUESTS = 4096;
  const MAX_PENDING_STACKS = 1024;

  /**
   * Identifies a WebSocket in the content and the parent process. Its serial is
   * only unique within a content process, the id of its window across them. A
   * dedicated worker's WebSocket has its window only through the browsing
   * context; those of shared and service workers have none and are not covered.
   */
  function webSocketKey(channel) {
    const { loadInfo, serial } = channel.QueryInterface(Ci.nsIWebSocketChannel);
    const windowId =
      loadInfo.innerWindowID ||
      loadInfo.associatedBrowsingContext?.currentWindowContext?.innerWindowId;
    return windowId ? `ws:${windowId}:${serial}` : null;
  }

  /**
   * Runs in every process. Sends the stack a request was initiated from, one
   * `name@file:line:column;asyncCause` line per frame.
   */
  function observeRequests(getWebSocketKey, message, stopMessage) {
    if (
      Services.appinfo.processType !== Services.appinfo.PROCESS_TYPE_CONTENT
    ) {
      return;
    }
    // Reading a frame blocks the page.
    const MAX_FRAMES = 64;
    // No frame is added to a longer stack. The parent process can hold
    // MAX_PENDING_STACKS of them.
    const MAX_STACK_LENGTH = 131072;
    // In code points of a name or file, before escaping.
    const FITTING = /^.{0,4096}/su;
    const ownFile = Components.stack.filename;

    // Function names are chosen by the page. Escaped, they cannot forge frames,
    // and the first `@` always ends the name.
    const escapeUnsafe = (value, unsafe) =>
      String(value)
        .match(FITTING)[0]
        .replace(
          unsafe,
          (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"),
        );
    const escapeName = (name) =>
      escapeUnsafe(name, /[\\@\p{Cc}\u2028\u2029]/gu);
    const escapeFile = (file) =>
      escapeUnsafe(
        file.replace(/^(data:[^,]*,).*/s, "$1<data-stripped>"),
        /[\\\p{Cc}\u2028\u2029]/gu,
      );

    function format(frame, read) {
      const lines = [];
      let length = 0;
      while (frame && lines.length < MAX_FRAMES && length <= MAX_STACK_LENGTH) {
        const { name, file, line, column, asyncCause, parent } = read(frame);
        // Firefox's and our own code, e.g. a wrapper of stealthInstrument.
        if (
          file !== ownFile &&
          !/^(resource|chrome|moz-extension):/.test(file)
        ) {
          const text = `${escapeName(name)}@${escapeFile(file)}:${line}:${column};${asyncCause}`;
          lines.push(text);
          length += text.length;
        }
        frame = parent;
      }
      return lines.join("\n");
    }

    const currentStack = () =>
      format(Components.stack, (frame) => ({
        name: frame.name,
        file: String(frame.filename),
        line: frame.lineNumber,
        column: frame.columnNumber,
        asyncCause: frame.asyncCause,
        parent: frame.caller || frame.asyncCaller,
      }));

    // ref: https://searchfox.org/firefox-main/rev/66b70484481af2e01d4da8bb33f4a756aba77d74/dom/base/SerializedStackHolder.cpp#111-150
    const alternateStack = (json) =>
      format(JSON.parse(json), (frame) => ({
        name: frame.functionDisplayName,
        file: String(frame.source),
        line: frame.line,
        column: frame.column,
        asyncCause: frame.asyncCause ?? null,
        parent: frame.parent || frame.asyncParent,
      }));

    function keyOf(subject) {
      if (subject instanceof Ci.nsIWebSocketChannel) {
        return getWebSocketKey(subject);
      }
      // A worker's fetch is announced by a stand-in for its channel.
      for (const kind of [Ci.nsIIdentChannel, Ci.nsIWorkerChannelInfo]) {
        if (subject instanceof kind) {
          return subject.channelId;
        }
      }
      return null;
    }

    // The frames of `stack` above the script that `blocked` is the stack of.
    // Only the innermost frames are compared, because both can be cut.
    function dropBlocked(stack, blocked) {
      const lines = stack.split("\n");
      const end = lines.findIndex((_, i) =>
        blocked.startsWith(lines.slice(i).join("\n")),
      );
      return end === -1 ? stack : lines.slice(0, end).join("\n");
    }

    // Style and layout open these while being flushed, on top of whatever
    // script reads e.g. offsetWidth.
    function isOpenedByFlush(subject) {
      const type = subject.loadInfo?.internalContentPolicyType;
      return (
        type === Ci.nsIContentPolicy.TYPE_FONT ||
        // SVG <use>, masks, filters and clip paths in other files.
        type === Ci.nsIContentPolicy.TYPE_INTERNAL_EXTERNAL_RESOURCE ||
        // CSS images, background attributes and video posters ("img", like all
        // <img>, which rarely have a stack), but not <input type=image>.
        (type === Ci.nsIContentPolicy.TYPE_INTERNAL_IMAGE &&
          subject instanceof Ci.nsITimedChannel &&
          ["css", "body", "img"].includes(subject.initiatorType))
      );
    }

    async function observe(subject, topic, data) {
      const key = keyOf(subject);
      if (key === null || isOpenedByFlush(subject)) {
        return;
      }
      const stack =
        topic === "network-monitor-alternate-stack"
          ? alternateStack(data)
          : currentStack();
      if (!stack) {
        return;
      }
      const send = (ownStack) => {
        if (ownStack) {
          Services.cpmm.sendAsyncMessage(message, { key, stack: ownStack });
        }
      };
      // Blocks its own script.
      if (
        subject.loadInfo?.internalContentPolicyType ===
        Ci.nsIContentPolicy.TYPE_INTERNAL_XMLHTTPREQUEST_SYNC
      ) {
        send(stack);
        return;
      }
      // While a synchronous XHR, a dialog or window.open blocks a script, other
      // events run on top of its frames. Microtasks run once the script has
      // ended or blocks, so frames that are on the stack then are not the
      // request's.
      await null;
      send(dropBlocked(stack, currentStack()));
    }

    const topics = [
      "http-on-opening-request",
      "document-on-opening-request",
      // For requests opened without their initiator on the stack: a worker's
      // and WebSockets. Needs watchedByDevTools, see watch().
      "network-monitor-alternate-stack",
    ];
    for (const topic of topics) {
      Services.obs.addObserver(observe, topic);
    }
    Services.cpmm.addMessageListener(stopMessage, function stop() {
      Services.cpmm.removeMessageListener(stopMessage, stop);
      for (const topic of topics) {
        Services.obs.removeObserver(observe, topic);
      }
    });
  }

  // A data: URL, because a content process started before the extension was
  // installed cannot read the XPI.
  const PROCESS_SCRIPT =
    "data:application/javascript," +
    encodeURIComponent(
      `(${observeRequests})(${webSocketKey}, ` +
        `${JSON.stringify(STACK_MESSAGE)}, ${JSON.stringify(STOP_MESSAGE)})`,
    );

  /** Channel id or WebSocket key -> WebRequest's requestId. */
  const requestIds = new Map();
  /**
   * Stacks whose request has not opened yet. A WebSocket's can take minutes:
   * Firefox connects to a host one at a time.
   */
  const pendingStacks = new Map();
  const listeners = new Set();
  let enabled = false;

  function setBounded(map, key, value, maxSize) {
    map.set(key, value);
    if (map.size > maxSize) {
      map.delete(map.keys().next().value);
    }
  }

  function emit(requestId, stack) {
    for (const listener of listeners) {
      listener(requestId, stack);
    }
  }

  function onStack({ data: { key, stack } }) {
    const requestId = requestIds.get(key);
    if (requestId === undefined) {
      setBounded(pendingStacks, key, stack, MAX_PENDING_STACKS);
    } else {
      emit(requestId, stack);
    }
  }

  function onOpeningRequest(channel) {
    if (!(channel instanceof Ci.nsIHttpChannel)) {
      return;
    }
    const requestId = String(ChannelWrapper.get(channel).id);
    const keys = [channel.channelId];
    const callbacks = channel.notificationCallbacks;
    if (callbacks instanceof Ci.nsIWebSocketChannel) {
      keys.push(webSocketKey(callbacks));
    }
    for (const key of keys) {
      if (key === null) {
        continue;
      }
      setBounded(requestIds, key, requestId, MAX_REQUESTS);
      const stack = pendingStacks.get(key);
      if (stack !== undefined) {
        pendingStacks.delete(key);
        emit(requestId, stack);
      }
    }
  }

  /**
   * Makes content processes notify `network-monitor-alternate-stack`. Side
   * effect: top-level documents start to load in the content process.
   */
  function watch(browsingContext) {
    if (browsingContext.isContent && !browsingContext.parent) {
      browsingContext.watchedByDevTools = true;
    }
  }

  const OBSERVERS = [
    [onOpeningRequest, "http-on-opening-request"],
    [onOpeningRequest, "document-on-opening-request"],
    [watch, "browsing-context-attached"],
  ];

  this.stackDump = class extends ExtensionAPI {
    getAPI(context) {
      return {
        stackDump: {
          async enable() {
            enabled = true;
            for (const [observer, topic] of OBSERVERS) {
              Services.obs.addObserver(observer, topic);
            }
            // watchedByDevTools can only be set while DevTools count as open,
            // which is counted per process: content processes do not see it.
            ChromeUtils.notifyDevToolsOpened();
            for (const window of Services.wm.getEnumerator(
              "navigator:browser",
            )) {
              for (const browser of window.gBrowser.browsers) {
                if (browser.browsingContext) {
                  watch(browser.browsingContext);
                }
              }
            }
            Services.ppmm.addMessageListener(STACK_MESSAGE, onStack);
            Services.ppmm.loadProcessScript(PROCESS_SCRIPT, true);
          },

          onStackAvailable: new ExtensionCommon.EventManager({
            context,
            name: "stackDump.onStackAvailable",
            register: (fire) => {
              const listener = (requestId, stack) => {
                fire.async(requestId, stack);
              };
              listeners.add(listener);
              return () => {
                listeners.delete(listener);
              };
            },
          }).api(),
        },
      };
    }

    onShutdown() {
      if (!enabled) {
        return;
      }
      for (const [observer, topic] of OBSERVERS) {
        Services.obs.removeObserver(observer, topic);
      }
      ChromeUtils.notifyDevToolsClosed();
      Services.ppmm.removeMessageListener(STACK_MESSAGE, onStack);
      Services.ppmm.removeDelayedProcessScript(PROCESS_SCRIPT);
      Services.ppmm.broadcastAsyncMessage(STOP_MESSAGE);
    }
  };
}
