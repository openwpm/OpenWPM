/* eslint no-eval: "off" */
// Intrumentation injection code is based on privacybadgerfirefox
// https://github.com/EFForg/privacybadgerfirefox/blob/master/data/fingerprinting.js

interface LogSettings {
  propertiesToInstrument: string[] | null;
  nonExistingPropertiesToInstrument: string[];
  excludedProperties: string[];
  logCallStack: boolean;
  logFunctionsAsStrings: boolean;
  logFunctionGets: boolean;
  preventSets: boolean;
  recursive: boolean;
  depth: number;
}

export interface JSInstrumentRequest {
  object: string;
  instrumentedName: string;
  logSettings: LogSettings;
}

/**
 * The payload of a single instrumented call/value observation, as produced by
 * `logCall` / `logValue` before it is forwarded to the background page.
 */
export interface JSLogMessageContent {
  operation: string;
  symbol: string;
  value: string;
  scriptUrl: string;
  scriptLine: string;
  scriptCol: string;
  funcName: string;
  scriptLocEval: string;
  callStack: string;
  ordinal: number;
  args?: string[];
  /** Stealth only; null when the receiver's interface could not be read. */
  receiver?: string | null;
  /** Legacy: in milliseconds, until the content script formats it. */
  timeStamp?: string | number;
  /** Legacy only */
  documentUrl?: string;
}

/** An envelope queued for delivery to the background page. */
export interface InstrumentMessage {
  type: string;
  content: JSLogMessageContent;
}

/** Forwards a batch of queued messages out of the page scope. */
export type SendMessagesToLogger = (
  eventId: string,
  messages: InstrumentMessage[],
) => void;

interface CallContext {
  scriptUrl: string;
  scriptLine: string;
  scriptCol: string;
  funcName: string;
  scriptLocEval: string;
  callStack: string;
  timeStamp: number;
  documentUrl: string;
}

/** Why nothing is recorded. `blocked`: by the page, as opposed to a bad request */
export interface InstrumentFailure {
  message: string;
  blocked: boolean;
}

/**
 * Gives wrappers the native `length` and `name`, which the page sees as 0 and ""
 * otherwise. Not part of getInstrumentJS, as call stacks record its line numbers
 * and those of the code below it.
 */
export function getKeep() {
  // The page can replace these later.
  const { defineProperty, getOwnPropertyDescriptor, setPrototypeOf } = Object;
  const { construct } = Reflect;
  type Kept = { length?: PropertyDescriptor; name?: PropertyDescriptor };
  const kept = new WeakMap<object, Kept>();
  const get = kept.get.bind(kept);
  const set = kept.set.bind(kept);

  function read(func: object, key: keyof Kept) {
    const descriptor = getOwnPropertyDescriptor(func, key);
    // Without a prototype, as the page can add e.g. Object.prototype.get.
    return descriptor && setPrototypeOf(descriptor, null);
  }

  // Reads at install time: at a get, a page's Proxy would see it.
  function keep<T>(value: T): T {
    if (typeof value === "function") {
      set(value, { length: read(value, "length"), name: read(value, "name") });
    }
    return value;
  }

  // With `new`, a native has to be constructed, as e.g. Image throws otherwise.
  // The page's own functions are applied either way.
  type Callee = { apply(self: unknown, args: ArrayLike<unknown>): unknown };
  type Class = new () => unknown;
  keep.callee = (func: Callee & Class, newTarget: unknown): Callee =>
    newTarget && get(func)
      ? { apply: (_, args) => construct(func, args as [], newTarget as Class) }
      : func;

  keep.copyTo = function <T extends object>(func: object, wrapper: T) {
    const saved = get(func);
    // Nothing is saved for the page's own functions. Reading off a stand-in
    // would reach the page's Object.prototype.
    if (!saved) return wrapper;
    if (saved.length) defineProperty(wrapper, "length", saved.length);
    if (saved.name) defineProperty(wrapper, "name", saved.name);
    return wrapper;
  };
  return keep;
}

type Keep = ReturnType<typeof getKeep>;

/** Type of {@link getInstrumentJS}, used by the stringified page script. */
export type GetInstrumentJS = typeof getInstrumentJS;

export function getInstrumentJS(
  eventId: string,
  sendMessagesToLogger: SendMessagesToLogger,
  keep: Keep,
) {
  /*
   * Instrumentation helpers
   * (Inlined in order for jsInstruments to be easily exportable as a string)
   */

  // Counter to cap # of calls logged for each script/api combination
  const maxLogCount = 500;
  // logCounter
  const logCounter: Record<string, number> = {};
  // Prevent logging of gets arising from logging
  let inLog = false;
  // To keep track of the original order of events
  let ordinal = 0;
  // The page can replace these later.
  const now = Date.now;
  const getDocumentUrl = Object.getOwnPropertyDescriptor(
    Document.prototype,
    "URL",
  )!.get!.bind(document) as () => string;

  // Options for JSOperation
  const JSOperation = {
    call: "call",
    get: "get",
    get_failed: "get(failed)",
    get_function: "get(function)",
    set: "set",
    set_failed: "set(failed)",
    set_prevented: "set(prevented)",
  };

  // Rough implementations of getPropertyDescriptor and getPropertyNames
  // See http://wiki.ecmascript.org/doku.php?id=harmony:extended_object_api
  function getPropertyDescriptor(subject: any, name: PropertyKey) {
    if (subject === undefined) {
      throw new Error("Can't get property descriptor for undefined");
    }
    let pd = Object.getOwnPropertyDescriptor(subject, name);
    let proto = Object.getPrototypeOf(subject);
    while (pd === undefined && proto !== null) {
      pd = Object.getOwnPropertyDescriptor(proto, name);
      proto = Object.getPrototypeOf(proto);
    }
    return pd;
  }

  function getPropertyNames(subject: any) {
    if (subject === undefined) {
      throw new Error("Can't get property names for undefined");
    }
    let props = Object.getOwnPropertyNames(subject);
    let proto = Object.getPrototypeOf(subject);
    while (proto !== null) {
      props = props.concat(Object.getOwnPropertyNames(proto));
      proto = Object.getPrototypeOf(proto);
    }
    // FIXME: remove duplicate property names from props
    return props;
  }

  // Recursively generates a path for an element
  function getPathToDomElement(
    element: any,
    visibilityAttr: boolean = false,
  ): string | undefined {
    if (element === document.body) {
      return element.tagName;
    }
    if (element.parentNode === null) {
      return "NULL/" + element.tagName;
    }

    let siblingIndex = 1;
    const siblings = element.parentNode.childNodes;
    for (const sibling of siblings) {
      if (sibling === element) {
        let path = getPathToDomElement(element.parentNode, visibilityAttr);
        path += "/" + element.tagName + "[" + siblingIndex;
        path += "," + element.id;
        path += "," + element.className;
        if (visibilityAttr) {
          path += "," + element.hidden;
          path += "," + element.style.display;
          path += "," + element.style.visibility;
        }
        if (element.tagName === "A") {
          path += "," + element.href;
        }
        path += "]";
        return path;
      }
      if (sibling.nodeType === 1 && sibling.tagName === element.tagName) {
        siblingIndex++;
      }
    }
    return undefined;
  }

  // Helper for JSONifying objects
  function serializeObject(
    object: unknown,
    stringifyFunctions: boolean = false,
  ): string {
    // Handle permissions errors
    try {
      if (object === null) {
        return "null";
      }
      if (typeof object === "function") {
        return stringifyFunctions ? object.toString() : "FUNCTION";
      }
      if (typeof object !== "object") {
        // Preserve the value's native type (number/boolean/string). The
        // transport JSON.stringify downstream records e.g. 125 as `125`, not
        // `"125"`. Do NOT wrap in String() — that coerces numeric call
        // arguments to strings and corrupts captured data. The `: string`
        // return type is a deliberate imprecision the callers rely on.
        return object as string;
      }
      const seenObjects: unknown[] = [];
      return JSON.stringify(object, function (key, value) {
        if (value === null) {
          return "null";
        }
        if (typeof value === "function") {
          return stringifyFunctions ? value.toString() : "FUNCTION";
        }
        if (typeof value === "object") {
          // Remove wrapping on content objects
          if ("wrappedJSObject" in value) {
            value = value.wrappedJSObject;
          }

          // Serialize DOM elements
          if (value instanceof HTMLElement) {
            return getPathToDomElement(value);
          }

          // Prevent serialization cycles
          if (key === "" || !seenObjects.includes(value)) {
            seenObjects.push(value);
            return value;
          } else {
            return typeof value;
          }
        }
        return value;
      });
    } catch (error) {
      console.log("OpenWPM: SERIALIZATION ERROR: " + error);
      return "SERIALIZATION ERROR: " + error;
    }
  }

  function updateCounterAndCheckIfOver(scriptUrl: string, symbol: string) {
    const key = scriptUrl + "|" + symbol;
    const count = logCounter[key] ?? 0;
    if (count >= maxLogCount) {
      return true;
    }
    logCounter[key] = count + 1;
    return false;
  }

  // For gets, sets, etc. on a single value
  function logValue(
    instrumentedVariableName: string,
    value: unknown,
    operation: string, // from JSOperation object please
    callContext: CallContext,
    logSettings: LogSettings,
  ) {
    if (inLog) {
      return;
    }
    inLog = true;
    try {
      const overLimit = updateCounterAndCheckIfOver(
        callContext.scriptUrl,
        instrumentedVariableName,
      );
      if (overLimit) {
        return;
      }

      const msg = {
        operation,
        symbol: instrumentedVariableName,
        value: serializeObject(value, logSettings.logFunctionsAsStrings),
        scriptUrl: callContext.scriptUrl,
        scriptLine: callContext.scriptLine,
        scriptCol: callContext.scriptCol,
        funcName: callContext.funcName,
        scriptLocEval: callContext.scriptLocEval,
        callStack: callContext.callStack,
        ordinal: ordinal++,
        timeStamp: callContext.timeStamp,
        documentUrl: callContext.documentUrl,
      };
      send("logValue", msg);
    } catch (error) {
      console.log("OpenWPM: Unsuccessful value log!");
      logErrorToConsole(error);
    } finally {
      // Near the stack limit any call throws, even those in the catch.
      inLog = false;
    }
  }

  // For functions
  function logCall(
    instrumentedFunctionName: string,
    args: IArguments,
    callContext: CallContext,
    logSettings: LogSettings,
  ) {
    if (inLog) {
      return;
    }
    inLog = true;
    try {
      const overLimit = updateCounterAndCheckIfOver(
        callContext.scriptUrl,
        instrumentedFunctionName,
      );
      if (overLimit) {
        return;
      }

      // Convert special arguments array to a standard array for JSONifying
      const serialArgs: string[] = [];
      for (const arg of args) {
        serialArgs.push(
          serializeObject(arg, logSettings.logFunctionsAsStrings),
        );
      }
      const msg = {
        operation: JSOperation.call,
        symbol: instrumentedFunctionName,
        args: serialArgs,
        value: "",
        scriptUrl: callContext.scriptUrl,
        scriptLine: callContext.scriptLine,
        scriptCol: callContext.scriptCol,
        funcName: callContext.funcName,
        scriptLocEval: callContext.scriptLocEval,
        callStack: callContext.callStack,
        ordinal: ordinal++,
        timeStamp: callContext.timeStamp,
        documentUrl: callContext.documentUrl,
      };
      send("logCall", msg);
    } catch (error) {
      console.log(
        "OpenWPM: Unsuccessful call log: " + instrumentedFunctionName,
      );
      logErrorToConsole(error);
    } finally {
      inLog = false;
    }
  }

  function logErrorToConsole(error: unknown, context: unknown = false) {
    // Firefox errors expose non-standard fileName/lineNumber fields.
    const err = error as {
      name?: string;
      message?: string;
      fileName?: string;
      lineNumber?: number;
      stack?: string;
    };
    console.error("OpenWPM: Error name: " + err.name);
    console.error("OpenWPM: Error message: " + err.message);
    console.error("OpenWPM: Error filename: " + err.fileName);
    console.error("OpenWPM: Error line number: " + err.lineNumber);
    console.error("OpenWPM: Error stack: " + err.stack);
    if (context) {
      console.error("OpenWPM: Error context: " + JSON.stringify(context));
    }
  }

  // Helper to get originating script urls
  function getStackTrace(): string {
    let stack: string;

    try {
      throw new Error();
    } catch (err) {
      stack = err instanceof Error ? (err.stack ?? "") : "";
    }

    return stack;
  }

  // Splits LOCATION:LINE_NO:COLUMN_NO, whose location may contain ":" too.
  function splitPosition(frame: string) {
    const parts = frame.split(":");
    const columnNo = parts.pop() ?? "";
    const lineNo = parts.pop() ?? "";
    return { location: parts.join(":"), lineNo, columnNo };
  }

  // A fixed list, as names may contain e.g. "@npm:".
  const URL_SCHEMES = [
    "http:",
    "https:",
    "file:",
    "blob:",
    "data:",
    "resource:",
    "chrome:",
    "moz-extension:",
    "about:",
    "javascript:",
  ];

  // Index of the "@" between function name and URL. Both may contain "@" too,
  // e.g. ./node_modules/@scope/pkg/i.js@https://cdn.example/npm/pkg@1/x.js
  // Not a regex: matching one would clobber the page's RegExp.$1 etc.
  function indexOfUrlSeparator(location: string): number {
    const first = location.indexOf("@");
    for (let at = first; at !== -1; at = location.indexOf("@", at + 1)) {
      if (URL_SCHEMES.some((scheme) => location.startsWith(scheme, at + 1))) {
        return at;
      }
    }
    return first;
  }

  // To be called first: an accessor or serializeObject can run the page's code.
  function getOriginatingScriptContext(getCallStack = false): CallContext {
    const timeStamp = now();
    const documentUrl = getDocumentUrl();
    const trace = getStackTrace().trim().split("\n");
    // return a context object even if there is an error
    const empty_context = {
      scriptUrl: "",
      scriptLine: "",
      scriptCol: "",
      funcName: "",
      scriptLocEval: "",
      callStack: "",
      timeStamp,
      documentUrl,
    };
    if (trace.length < 4) {
      return empty_context;
    }
    // 0, 1 and 2 are OpenWPM's own functions (e.g. getStackTrace), skip them.
    const callSite = trace[3];
    if (!callSite) {
      return empty_context;
    }
    /*
     * Stack frame format is simply: FUNC_NAME@FILENAME:LINE_NO:COLUMN_NO
     *
     * If eval or Function is involved we have an additional part after the FILENAME, e.g.:
     * FUNC_NAME@FILENAME line 123 > eval line 1 > eval:LINE_NO:COLUMN_NO
     * or FUNC_NAME@FILENAME line 234 > Function:LINE_NO:COLUMN_NO
     *
     * We store the part between the FILENAME and the LINE_NO in scriptLocEval
     */
    try {
      let scriptUrl = "";
      let scriptLocEval = ""; // for eval or Function calls
      // Line and column first, so that their ":" cannot complete a scheme.
      const { location, lineNo, columnNo } = splitPosition(callSite);
      const at = indexOfUrlSeparator(location);
      if (at === -1) {
        return empty_context;
      }
      const funcName = location.slice(0, at);
      const scriptFileName = location.slice(at + 1);
      const lineNoIdx = scriptFileName.indexOf(" line "); // line in the URL means eval or Function
      if (lineNoIdx === -1) {
        scriptUrl = scriptFileName; // TODO: sometimes we have filename only, e.g. XX.js
      } else {
        scriptUrl = scriptFileName.slice(0, lineNoIdx);
        scriptLocEval = scriptFileName.slice(
          lineNoIdx + 1,
          scriptFileName.length,
        );
      }
      const callContext = {
        scriptUrl,
        scriptLine: lineNo,
        scriptCol: columnNo,
        funcName,
        scriptLocEval,
        callStack: getCallStack ? trace.slice(3).join("\n").trim() : "",
        timeStamp,
        documentUrl,
      };
      return callContext;
    } catch (e) {
      console.log(
        "OpenWPM: Error parsing the script context",
        String(e),
        callSite,
      );
      return empty_context;
    }
  }

  function isObject(
    object: Record<PropertyKey, unknown>,
    propertyName: string,
  ) {
    let property;
    try {
      property = object[propertyName];
    } catch {
      return false;
    }
    // null is type "object"
    return property !== null && typeof property === "object";
  }

  // Log calls to a given function
  // This helper function returns a wrapper around `func` which logs calls
  // to `func`. `objectName` and `methodName` are used strictly to identify
  // which object method `func` is coming from in the logs
  function instrumentFunction(
    objectName: string,
    methodName: string,
    original: any,
    logSettings: LogSettings,
  ) {
    return keep.copyTo(original, function (this: unknown) {
      const callContext = getOriginatingScriptContext(logSettings.logCallStack);
      logCall(
        objectName + "." + methodName,
        arguments, // eslint-disable-line prefer-rest-params
        callContext,
        logSettings,
      );
      const func = keep.callee(original, new.target);
      return func.apply(this, arguments); // eslint-disable-line prefer-rest-params
    });
  }

  // Log properties of prototypes and objects
  function instrumentObjectProperty(
    object: any,
    objectName: string,
    propertyName: string,
    logSettings: LogSettings,
  ) {
    if (
      !object ||
      !objectName ||
      !propertyName ||
      propertyName === "undefined"
    ) {
      throw new Error(
        `Invalid request to instrumentObjectProperty.
        Object: ${object}
        objectName: ${objectName}
        propertyName: ${propertyName}
        `,
      );
    }

    // Store original descriptor in closure
    const propDesc = getPropertyDescriptor(object, propertyName);

    // Property descriptor must exist unless we are instrumenting a nonExisting property
    if (
      !propDesc &&
      !logSettings.nonExistingPropertiesToInstrument.includes(propertyName)
    ) {
      console.error(
        "Property descriptor not found for",
        objectName,
        propertyName,
        object,
      );
      return;
    }

    // Property descriptor for undefined properties
    let undefinedPropValue: unknown;
    const undefinedPropDesc = {
      get: () => {
        return undefinedPropValue;
      },
      set: (value: unknown) => {
        undefinedPropValue = value;
      },
      enumerable: false,
    };

    // Instrument data or accessor property descriptors
    const originalGetter = propDesc ? propDesc.get : undefinedPropDesc.get;
    const originalSetter = propDesc ? propDesc.set : undefinedPropDesc.set;
    let originalValue = keep(propDesc ? propDesc.value : undefinedPropValue);

    // We overwrite both data and accessor properties as an instrumented
    // accessor property
    Object.defineProperty(object, propertyName, {
      configurable: true,
      get: (function () {
        return function (this: any) {
          let origProperty;
          const callContext = getOriginatingScriptContext(
            logSettings.logCallStack,
          );
          const instrumentedVariableName = `${objectName}.${propertyName}`;

          // get original value
          if (!propDesc) {
            // if undefined property
            origProperty = undefinedPropValue;
          } else if (originalGetter) {
            // if accessor property
            origProperty = originalGetter.call(this);
          } else if ("value" in propDesc) {
            // if data property
            origProperty = originalValue;
          } else {
            console.error(
              `Property descriptor for ${instrumentedVariableName} doesn't have getter or value?`,
            );
            logValue(
              instrumentedVariableName,
              "",
              JSOperation.get_failed,
              callContext,
              logSettings,
            );
            return;
          }

          // Log `gets` except those that have instrumented return values
          // * All returned functions are instrumented with a wrapper
          // * Returned objects may be instrumented if recursive
          //   instrumentation is enabled and this isn't at the depth limit.
          if (typeof origProperty === "function") {
            if (logSettings.logFunctionGets) {
              logValue(
                instrumentedVariableName,
                origProperty,
                JSOperation.get_function,
                callContext,
                logSettings,
              );
            }
            const instrumentedFunctionWrapper = instrumentFunction(
              objectName,
              propertyName,
              origProperty,
              logSettings,
            );
            // Restore the original prototype and constructor so that instrumented classes remain intact
            // TODO: This may have introduced prototype pollution as per https://github.com/openwpm/OpenWPM/issues/471
            if (origProperty.prototype) {
              instrumentedFunctionWrapper.prototype = origProperty.prototype;
              if (origProperty.prototype.constructor) {
                instrumentedFunctionWrapper.prototype.constructor =
                  origProperty.prototype.constructor;
              }
            }
            return instrumentedFunctionWrapper;
          } else if (
            typeof origProperty === "object" &&
            logSettings.recursive &&
            logSettings.depth > 0
          ) {
            return origProperty;
          } else {
            logValue(
              instrumentedVariableName,
              origProperty,
              JSOperation.get,
              callContext,
              logSettings,
            );
            return origProperty;
          }
        };
      })(),
      set: (function () {
        return function (this: any, value: unknown) {
          const callContext = getOriginatingScriptContext(
            logSettings.logCallStack,
          );
          const instrumentedVariableName = `${objectName}.${propertyName}`;
          let returnValue;

          // Prevent sets for functions and objects if enabled
          if (
            logSettings.preventSets &&
            (typeof originalValue === "function" ||
              typeof originalValue === "object")
          ) {
            logValue(
              instrumentedVariableName,
              value,
              JSOperation.set_prevented,
              callContext,
              logSettings,
            );
            return value;
          }

          // set new value to original setter/location
          if (originalSetter) {
            // if accessor property
            returnValue = originalSetter.call(this, value);
          } else if (propDesc && "value" in propDesc) {
            // The page can also set it from its toJSON, while a use is logged.
            const wasInLog = inLog;
            inLog = true;
            try {
              if (Object.prototype.isPrototypeOf.call(object, this)) {
                Object.defineProperty(this, propertyName, {
                  value,
                });
              } else {
                originalValue = value;
              }
            } finally {
              inLog = wasInLog;
            }
            returnValue = value;
          } else {
            console.error(
              `Property descriptor for ${instrumentedVariableName} doesn't have setter or value?`,
            );
            logValue(
              instrumentedVariableName,
              value,
              JSOperation.set_failed,
              callContext,
              logSettings,
            );
            return value;
          }
          logValue(
            instrumentedVariableName,
            value,
            JSOperation.set,
            callContext,
            logSettings,
          );
          return returnValue;
        };
      })(),
    });
  }

  function instrumentObject(
    object: any,
    instrumentedName: string,
    logSettings: LogSettings,
  ) {
    // Set propertiesToInstrument to null to force no properties to be instrumented.
    // (this is used in testing for example)
    let propertiesToInstrument: string[];
    if (logSettings.propertiesToInstrument === null) {
      propertiesToInstrument = [];
    } else if (logSettings.propertiesToInstrument.length === 0) {
      propertiesToInstrument = getPropertyNames(object);
    } else {
      propertiesToInstrument = logSettings.propertiesToInstrument;
    }
    for (const propertyName of propertiesToInstrument) {
      if (logSettings.excludedProperties.includes(propertyName)) {
        continue;
      }
      // If `recursive` flag set we want to recursively instrument any
      // object properties that aren't the prototype object.
      if (
        logSettings.recursive &&
        logSettings.depth > 0 &&
        isObject(object, propertyName) &&
        propertyName !== "__proto__"
      ) {
        const newInstrumentedName = `${instrumentedName}.${propertyName}`;
        const newLogSettings = { ...logSettings };
        newLogSettings.depth = logSettings.depth - 1;
        newLogSettings.propertiesToInstrument = [];
        instrumentObject(
          object[propertyName],
          newInstrumentedName,
          newLogSettings,
        );
      }
      try {
        instrumentObjectProperty(
          object,
          instrumentedName,
          propertyName,
          logSettings,
        );
      } catch (error) {
        if (
          error instanceof TypeError &&
          error.message.includes("can't redefine non-configurable property")
        ) {
          console.warn(
            `Cannot instrument non-configurable property: ${instrumentedName}:${propertyName}`,
          );
        } else {
          logErrorToConsole(error, { instrumentedName, propertyName });
        }
      }
    }
    for (const propertyName of logSettings.nonExistingPropertiesToInstrument) {
      if (logSettings.excludedProperties.includes(propertyName)) {
        continue;
      }
      try {
        instrumentObjectProperty(
          object,
          instrumentedName,
          propertyName,
          logSettings,
        );
      } catch (error) {
        logErrorToConsole(error, { instrumentedName, propertyName });
      }
    }
  }

  const sendFactory = function (
    eventId: string,
    $sendMessagesToLogger: SendMessagesToLogger,
  ) {
    let messages: InstrumentMessage[] = [];
    let timeout: ReturnType<typeof setTimeout> | null = null;
    let leaving = false;

    const flush = function () {
      timeout = null;
      if (messages.length) {
        $sendMessagesToLogger(eventId, messages);
        messages = [];
      }
    };

    // Timers no longer fire after pagehide, so what the page does from then on
    // is sent right away. pageshow: the page came back from the bfcache.
    window.addEventListener("pagehide", () => {
      flush();
      leaving = true;
    });
    window.addEventListener("pageshow", () => {
      leaving = false;
    });

    return function (msgType: string, msg: JSLogMessageContent) {
      // queue the message
      messages.push({ type: msgType, content: msg });
      if (leaving) {
        flush();
      } else if (timeout === null) {
        timeout = setTimeout(flush, 100);
      }
    };
  };

  const send = sendFactory(eventId, sendMessagesToLogger);

  function instrumentJS(
    JSInstrumentRequests: JSInstrumentRequest[],
  ): InstrumentFailure | null {
    // The JS Instrument Requests are setup and validated python side
    // including setting defaults for logSettings.

    // More details about how this function is invoked are in
    // content/javascript-instrument-content-scope.ts
    const failures: string[] = [];
    let blocked = false;
    for (const item of JSInstrumentRequests) {
      try {
        instrumentObject(
          eval(item.object),
          item.instrumentedName,
          item.logSettings,
        );
      } catch (e) {
        const message =
          e && (e as Error).message ? (e as Error).message : String(e);
        failures.push(`${item.instrumentedName}: ${message}`);
        // The page's CSP forbids eval.
        blocked ||= e instanceof EvalError;
      }
    }
    return failures.length ? { message: failures.join("; "), blocked } : null;
  }

  // This whole function getInstrumentJS returns just the function `instrumentJS`.
  return instrumentJS;
}
