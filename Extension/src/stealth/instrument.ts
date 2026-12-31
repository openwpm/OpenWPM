// Derived from WPMhide by Benjamin Krumnow, Hugo Jonker and Stefan Karsch (MPL-2.0):
// https://github.com/bkrumnow/OpenWPM/tree/stealth_extension/Extension/firefox/stealth.js

import { jsInstrumentationSettings as defaultSettings } from "./settings";
import {
  filterExtensionFrames,
  getBeginOfScriptCalls,
  getStackTrace,
} from "./error";
import {
  StealthJSInstrumentSettings,
  LogSettings,
  PropertiesToInstrument,
  SettingsObjects,
} from "../types/stealth_js_instrument_settings";
import { getHost } from "./host";

/**
 * Resolves the stealth instrumentation settings.
 *
 * When a study configures a custom set the host supplies it (an empty list
 * means an empty surface); when it does not, fall back to the bundled default
 * (``settings.ts``), so the out-of-the-box behaviour is the curated
 * fingerprinting surface.
 */
function resolveInstrumentationSettings(): StealthJSInstrumentSettings {
  const injected = getHost().settings();
  return injected !== undefined ? injected : defaultSettings;
}

// Captured from the instrument's sandbox at load: page script can neither
// observe nor replace them.
const reflectApply = Reflect.apply;
const functionToString = Function.prototype.toString;
const objectToString = Object.prototype.toString;

type AnyFunction = (...args: unknown[]) => unknown;
type Invoker = (thisArg: unknown, args: ArrayLike<unknown>) => unknown;

/** The globals of a page. Any of them may be missing or replaced. */
interface PageGlobals {
  [name: string]: unknown;
}
/** The page's own view of its window, through the waiver. */
interface WaivedWindow extends PageGlobals {
  Error: ErrorConstructor;
  Object: ObjectConstructor;
}
/** The window that is instrumented, as an Xray. */
interface PageWindow extends PageGlobals {
  Object: ObjectConstructor;
  document: unknown;
  isSecureContext: boolean;
  wrappedJSObject: WaivedWindow;
}
type PageObjectAt = (depth: number) => object;

// Accessors of non-existing properties: sandbox functions, not page natives.
const ownAccessors = new WeakSet<object>();

/**
 * A caller for the page native ``original``, or undefined if there is none.
 *
 * Never a reference held by this sandbox: Firefox cuts the wrappers a
 * privileged compartment holds into a window shortly after that window is
 * destroyed, which would break every member a page took from a removed frame.
 * The host pins the native in a compartment Firefox leaves alone. Arguments are
 * unpacked here, so no sandbox object reaches the native.
 */
// The page's window, through the waiver; set when the realm is instrumented.
let pageGlobal: WaivedWindow;
const SANDBOX_ERROR = new Error();
const PAGE_ERROR_NAMES = [
  "InternalError",
  "RangeError",
  "TypeError",
  "ReferenceError",
  "SyntaxError",
  "EvalError",
  "URIError",
];

/**
 * ``error`` itself, unless it was created in one of the instrument's own realms
 * (this sandbox, or the one natives are called from: near the stack limit the
 * call itself throws there). Such an error is replaced by the page-realm error
 * of the same name and message, so the page never holds an object of either.
 */
function toPageError(error: unknown): unknown {
  try {
    if (
      typeof error !== "object" ||
      error === null ||
      !(error instanceof Error || getHost().isPinnerError(error))
    ) {
      return error;
    }
    const name = String((error as Error).name);
    const Ctor = PAGE_ERROR_NAMES.includes(name)
      ? (pageGlobal[name] as ErrorConstructor)
      : pageGlobal.Error;
    return new Ctor(String((error as Error).message));
  } catch {
    // Near the stack limit the checks above can fail too; a sandbox error
    // reaches the page as the boundary's own DOMException, never as itself.
    return SANDBOX_ERROR;
  }
}

function pinNative(original: unknown): Invoker | undefined {
  if (typeof original !== "function") {
    return undefined;
  }
  if (ownAccessors.has(original)) {
    return (thisArg, args) =>
      reflectApply(original as AnyFunction, thisArg, args);
  }
  const pinned = getHost().pinNative(original);
  return (thisArg, args) =>
    reflectApply(pinned as AnyFunction, undefined, [
      thisArg,
      ...Array.from(args),
    ]);
}

// Counter to cap # of calls logged for each script/api combination
const maxLogCount = 500;
// logCounter
let logCounter: { [key: string]: number } = {};
// To keep track of the original order of events
let ordinal = 0;
// Both are per document, as legacy's live in a script injected into each
// document: a realm outlives its initial about:blank when the next document
// reuses its window. Read through Xrays, never waived.
let realmWindow: PageWindow;
let realmGlobal: unknown;
let realmDocument: unknown;

function resetCountersOnNewDocument() {
  try {
    // Once the window shows another realm, its last document's counters stand.
    if (
      realmWindow.Object === realmGlobal &&
      realmWindow.document !== realmDocument
    ) {
      realmDocument = realmWindow.document;
      logCounter = {};
      ordinal = 0;
    }
  } catch {
    // The window is gone.
  }
}

// Options for JSOperation
const JSOperation = {
  call: "call",
  get: "get",
  get_function: "get(function)",
  set: "set",
};

// Splits LOCATION:LINE_NO:COLUMN_NO, whose location may contain ":" too.
function splitPosition(frame: string) {
  const parts = frame.split(":");
  const columnNo = parts.pop() ?? "";
  const lineNo = parts.pop() ?? "";
  return { location: parts.join(":"), lineNo, columnNo };
}

// Page objects arrive as Xrays and are never waived. Plain objects, arrays and
// typed arrays are copied from own enumerable data properties, so recording
// runs no page getter, toJSON or Proxy trap; the Xray hides entries whose
// values are functions, accessors or Proxies. HOST_SNAPSHOTS lists the host
// objects whose contents are recorded; every other object is recorded as its
// brand ("[object Storage]"): reading a host object's named properties can
// change its state, and reading a Storage takes time that grows with its size.
// Symbols and BigInts become strings.
// The page chooses the arguments' size, so the object arguments of one call
// share a budget of MAX_SERIALIZED_VALUES values, MAX_SERIALIZED_DEPTH deep,
// and strings of at most MAX_SERIALIZED_STRING characters; the rest is
// TRUNCATED.
const MAX_SERIALIZED_VALUES = 128;
const MAX_SERIALIZED_DEPTH = 16;
const MAX_SERIALIZED_STRING = 65536;
const TRUNCATED = "TRUNCATED";
const TYPED_ARRAY_BRAND =
  /^\[object (Big)?(Int|Uint|Float)\d+(Clamped)?Array\]$/;
function truncate(value: string): string {
  return value.length > MAX_SERIALIZED_STRING
    ? value.slice(0, MAX_SERIALIZED_STRING) + TRUNCATED
    : value;
}
interface SerializationState {
  seen: Set<unknown>;
  budget: number;
}
function newSerializationState(): SerializationState {
  return { seen: new Set(), budget: MAX_SERIALIZED_VALUES };
}

/**
 * The value of the native getter ``name``, or the result of the native method
 * ``name``, of a host object. The Xray's prototype holds the natives, whatever
 * the page redefined.
 */
function readNative(object: object, name: string, ...args: unknown[]): unknown {
  const { get, value } = Object.getOwnPropertyDescriptor(
    Object.getPrototypeOf(object),
    name,
  )!;
  return reflectApply(get ?? value, object, args);
}

// Plain copies, which toPlainData then serializes like any other value.
const HOST_SNAPSHOTS: {
  [brand: string]: ((object: object) => object) | undefined;
} = {
  "[object RTCSessionDescription]": (description) => ({
    type: readNative(description, "type"),
    sdp: readNative(description, "sdp"),
  }),
  "[object URL]": (url) => ({ href: readNative(url, "href") }),
  "[object TrustedScriptURL]": (url) => ({
    href: readNative(url, "toString"),
  }),
  "[object PluginArray]": (plugins) =>
    Array.from({ length: readNative(plugins, "length") as number }, (_, i) => {
      const plugin = readNative(plugins, "item", i) as object;
      return {
        name: readNative(plugin, "name"),
        filename: readNative(plugin, "filename"),
      };
    }),
};

function toPlainData(
  value: unknown,
  stringifyFunctions: boolean,
  state: SerializationState,
  depth = 0,
): unknown {
  if (state.budget <= 0 || depth > MAX_SERIALIZED_DEPTH) {
    state.budget = 0;
    return TRUNCATED;
  }
  state.budget--;
  if (value === null) {
    return "null";
  }
  if (typeof value === "symbol") {
    return String(value);
  }
  if (typeof value === "bigint") {
    return value + "n";
  }
  if (typeof value === "function") {
    return stringifyFunctions
      ? truncate(reflectApply(functionToString, value, []))
      : "FUNCTION";
  }
  if (typeof value === "string") {
    return truncate(value);
  }
  if (typeof value !== "object") {
    return value;
  }
  // An opaque Xray shows a Proxy as an empty object or array.
  if (getHost().isProxy(value)) {
    return "[object Proxy]";
  }
  if (value instanceof HTMLElement) {
    return getPathToDomElement(value);
  }
  let isArray = Array.isArray(value);
  const brand = reflectApply(objectToString, value, []);
  const isTypedArray = TYPED_ARRAY_BRAND.test(brand);
  if (!isArray && !isTypedArray && brand !== "[object Object]") {
    const snapshot = HOST_SNAPSHOTS[brand];
    if (!snapshot) {
      return brand;
    }
    try {
      value = snapshot(value);
      isArray = Array.isArray(value);
    } catch {
      // The object's window is gone, or the brand is the page's invention.
      return brand;
    }
  }
  // Prevent serialization cycles
  if (state.seen.has(value)) {
    return typeof value;
  }
  state.seen.add(value);
  const copy = (isArray ? [] : {}) as Record<string, unknown>;
  // Indices are not listed: Object.keys would cost the length.
  const keys =
    isArray || isTypedArray
      ? Array.from(
          { length: Math.min((value as unknown[]).length, state.budget + 1) },
          (_, i) => String(i),
        )
      : Object.keys(value as object);
  for (const key of keys) {
    if (state.budget <= 0) {
      copy[key] = TRUNCATED;
      break;
    }
    const descriptor = Object.getOwnPropertyDescriptor(value, key);
    if (descriptor && "value" in descriptor) {
      copy[truncate(key)] = toPlainData(
        descriptor.value,
        stringifyFunctions,
        state,
        depth + 1,
      );
    }
  }
  return copy;
}

// Top-level arguments that are not objects cost no budget, so a large argument
// does not blank the ones after it.
function serializeObject(
  object: unknown,
  stringifyFunctions: boolean,
  state: SerializationState = newSerializationState(),
) {
  // Handle permissions errors
  try {
    if (object === null) {
      return "null";
    }
    if (typeof object === "function") {
      return stringifyFunctions
        ? truncate(reflectApply(functionToString, object, []))
        : "FUNCTION";
    }
    if (typeof object !== "object") {
      return toPlainData(object, stringifyFunctions, newSerializationState());
    }
    return state.budget <= 0
      ? TRUNCATED
      : JSON.stringify(toPlainData(object, stringifyFunctions, state));
  } catch (error) {
    getHost().reportError("SERIALIZATION ERROR", error);
    return "SERIALIZATION ERROR: " + error;
  }
}

// Module-local, not on any Object: the page could observe them there
// (``no_instrument_helpers_leaked``).
function getPropertyDescriptor(
  subject: object | undefined,
  name: string,
): PropertyDescriptor | undefined {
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

function updateCounterAndCheckIfOver(scriptUrl: string, symbol: string) {
  const key = scriptUrl + "|" + symbol;
  const count = logCounter[key] ?? 0;
  if (count >= maxLogCount) {
    return true;
  }
  logCounter[key] = count + 1;
  return false;
}

/** A node on the way up from an element; not all of them are elements. */
interface PathNode {
  nodeType: number;
  ownerDocument: Document | null;
  parentNode: PathNode | null;
  childNodes: Iterable<PathNode>;
  tagName?: string;
  id?: string;
  className?: unknown;
  href?: unknown;
}

// Recursively generates a path for an element
function getPathToDomElement(element: PathNode): string | undefined {
  if (element === element.ownerDocument?.body) {
    return element.tagName;
  }
  if (element.parentNode === null) {
    return "NULL/" + element.tagName;
  }

  let siblingIndex = 1;
  const siblings = element.parentNode.childNodes;
  for (const sibling of siblings) {
    if (sibling === element) {
      let path = getPathToDomElement(element.parentNode);
      path += "/" + element.tagName + "[" + siblingIndex;
      path += "," + element.id;
      path += "," + element.className;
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

// The schemes a script's URL can have. Not any scheme: Yarn bundles name
// functions after modules such as "lodash@npm:4.17/index.js".
const URL_START =
  /@(https?|blob|data|javascript|about|file|moz-extension|resource|chrome):/;

/** The context of a record without a caller, or after an error. */
const EMPTY_CONTEXT = {
  scriptUrl: "",
  scriptLine: "",
  scriptCol: "",
  funcName: "",
  scriptLocEval: "",
  callStack: "",
};

function getOriginatingScriptContext(getCallStack: boolean) {
  const trace = getStackTrace().trim().split("\n");
  const traceStart = getBeginOfScriptCalls(trace);
  if (trace.length < 4) {
    return EMPTY_CONTEXT;
  }

  if (traceStart === -1) {
    // Every frame is an extension frame (e.g. an API invoked purely from
    // within instrumentation, or a stack truncated to extension frames).
    // There is no honest page attribution, so emit a blank context rather
    // than guessing a fixed offset — guessing would slice extension frames
    // into the recorded call_stack and re-leak moz-extension:// URLs.
    return EMPTY_CONTEXT;
  }
  const callSite: string | null = trace[traceStart];
  if (!callSite) {
    return EMPTY_CONTEXT;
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
    // Names (m["./node_modules/@scope/pkg/i.js"]) and URLs may both contain "@":
    // the URL starts at the first one followed by a scheme. LINE_NO:COLUMN_NO
    // goes first, or "@data:12:34" would pass for a scheme.
    const { location, lineNo, columnNo } = splitPosition(callSite);
    const beforeUrl = location.search(URL_START);
    const at = beforeUrl === -1 ? location.indexOf("@") : beforeUrl;
    if (at === -1) {
      return EMPTY_CONTEXT;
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
      // Page frames only: the page can call back into instrumented APIs,
      // interleaving the instrument's frames. Built only for a record that
      // is under the cap.
      get callStack() {
        return getCallStack
          ? filterExtensionFrames(trace.slice(traceStart)).join("\n").trim()
          : "";
      },
    };
    return callContext;
  } catch (e) {
    getHost().reportError("Error parsing the script context", e);
    return EMPTY_CONTEXT;
  }
}

type CallContext = ReturnType<typeof getOriginatingScriptContext>;

/** One record. `send` adds `ordinal`. */
interface LogRecord extends CallContext {
  operation: string;
  symbol: string;
  receiver: string | null;
  value: unknown;
  args?: unknown[];
  ordinal?: number;
  /** A "callResult" record follows. */
  awaitsResult?: boolean;
}

function deliver(
  type: string,
  scriptUrl: string,
  symbol: string,
  build: () => LogRecord,
): number | undefined {
  resetCountersOnNewDocument();
  return updateCounterAndCheckIfOver(scriptUrl, symbol)
    ? undefined
    : send(type, build());
}

function send(type: string, msg: LogRecord) {
  msg.ordinal = ordinal++;
  return getHost().send(type, msg);
}

// For gets, sets, etc. on a single value
function logValue(
  instrumentedVariableName: string,
  value: unknown,
  operation: string, // from JSOperation object please
  callContext: CallContext,
  logSettings: LogSettings,
  receiverName: ReceiverName,
) {
  deliver("logValue", callContext.scriptUrl, instrumentedVariableName, () => ({
    operation,
    symbol: instrumentedVariableName,
    receiver: receiverName(),
    value: serializeObject(value, logSettings.logFunctionsAsStrings),
    scriptUrl: callContext.scriptUrl,
    scriptLine: callContext.scriptLine,
    scriptCol: callContext.scriptCol,
    funcName: callContext.funcName,
    scriptLocEval: callContext.scriptLocEval,
    callStack: callContext.callStack,
  }));
}

/** What a member is used on. The page chooses it. */
type Receiver = { constructor?: { name?: unknown } } | null | undefined;

/**
 * The interface name of a member's receiver, or null. Read through the Xray,
 * which shows the native ``constructor`` whatever the page redefined, and runs
 * no page getter.
 */
function getReceiverInterfaceName(receiver: Receiver): string | null {
  if (receiver === null || receiver === undefined) {
    return null;
  }
  try {
    const proto = Object.getPrototypeOf(receiver);
    if (
      proto &&
      proto.constructor &&
      typeof proto.constructor.name === "string"
    ) {
      return proto.constructor.name;
    }
  } catch {
    // fall through to the instance-level read
  }
  try {
    if (receiver.constructor && typeof receiver.constructor.name === "string") {
      return receiver.constructor.name;
    }
  } catch {
    return null;
  }
  return null;
}

/** Yields a receiver's interface name. Lazy, for accesses that go unrecorded. */
type ReceiverName = () => string | null;

/**
 * The name of ``receiver``, or null if an entry's ``receiverInterfaces`` does
 * not select it. Checked before the stack is captured, the costly part of a
 * record.
 */
function selectReceiver(
  receiverInterfaces: string[] | undefined,
  receiver: Receiver,
): ReceiverName | null {
  if (receiverInterfaces === undefined) {
    return () => getReceiverInterfaceName(receiver);
  }
  const name = getReceiverInterfaceName(receiver);
  return name !== null && receiverInterfaces.includes(name) ? () => name : null;
}

// For functions. Returns the id for logCallResult if the row awaits a result.
function logCall(
  instrumentedFunctionName: string,
  args: Iterable<unknown>,
  callContext: CallContext,
  logFunctionsAsStrings: boolean,
  receiverName: ReceiverName,
  awaitsResult: boolean,
): number | undefined {
  const build = (): LogRecord => {
    // One budget for all arguments, however many the page passes.
    const state = newSerializationState();
    const serialArgs = [];
    for (const arg of args) {
      serialArgs.push(serializeObject(arg, logFunctionsAsStrings, state));
    }
    return {
      operation: JSOperation.call,
      symbol: instrumentedFunctionName,
      receiver: receiverName(),
      args: serialArgs,
      value: "",
      scriptUrl: callContext.scriptUrl,
      scriptLine: callContext.scriptLine,
      scriptCol: callContext.scriptCol,
      funcName: callContext.funcName,
      scriptLocEval: callContext.scriptLocEval,
      callStack: callContext.callStack,
      awaitsResult,
    };
  };
  const id = deliver(
    "logCall",
    callContext.scriptUrl,
    instrumentedFunctionName,
    build,
  );
  return awaitsResult ? id : undefined;
}

/** Without a ``serialize``, for a call that threw. */
function logCallResult(callId: number, serialize?: () => unknown) {
  try {
    const value = serialize && String(serialize());
    getHost().send("callResult", { callId, value });
  } catch {
    // The row is stored without a result.
  }
}

/** Members of the object that is `depth` prototypes up from an entry's. */
interface PropertyGroup {
  depth: number;
  propertyNames: string[];
  object: object;
}

/**
 * Provides the properties per prototype object.
 *
 * The three helpers below (``getPrototypeByDepth``, ``getPropertyNamesPerDepth``,
 * ``findPropertyInChain``) are module-local functions: defining them on a
 * prototype would be observable to a hostile page (see the
 * ``no_instrument_helpers_leaked`` detection vector).
 */

/**
 * Walks ``depth`` steps up the prototype chain of ``subject``.
 */
function getPrototypeByDepth(
  subject: object | undefined,
  depth: number,
): object {
  if (subject === undefined) {
    throw new Error("Can't get property names for undefined");
  }
  if (typeof depth !== "number") {
    throw new Error("Depth " + depth + " is invalid");
  }
  let proto: object | null = subject;
  for (let i = 1; i <= depth; i++) {
    proto = Object.getPrototypeOf(proto);
  }
  if (proto === null) {
    throw new Error("Depth " + depth + " is past the prototype chain");
  }
  return proto;
}

/**
 * Traverses the prototype chain to collect properties. Returns an array containing
 * an object with the depth, propertyNames and scanned subject
 */
function getPropertyNamesPerDepth(
  subject: object | undefined,
  maxDepth = 0,
): PropertyGroup[] {
  if (subject === undefined) {
    throw new Error("Can't get property names for undefined");
  }
  const res = [];
  let depth = 0;
  let properties = Object.getOwnPropertyNames(subject);
  res.push({ depth, propertyNames: properties, object: subject });
  let proto = Object.getPrototypeOf(subject);

  while (proto !== null && depth < maxDepth) {
    depth++;
    properties = Object.getOwnPropertyNames(proto);
    res.push({ depth, propertyNames: properties, object: proto });
    proto = Object.getPrototypeOf(proto);
  }
  return res;
}

/**
 * Finds a property along the prototype chain
 */
function findPropertyInChain(
  subject: object | null | undefined,
  propertyName: string,
) {
  if (subject === undefined) {
    throw new Error("Object must be defined");
  }
  let properties: string[];
  let depth = 0;
  while (subject !== null) {
    properties = Object.getOwnPropertyNames(subject);
    if (properties.includes(propertyName)) {
      return { depth, propertyName };
    }
    depth++;
    subject = Object.getPrototypeOf(subject);
  }
  throw Error("Property not found. Check whether configuration is correct!");
}

/*
 * Get all keys for properties that shall be overwritten
 */
function getPropertyKeysToOverwrite(item: SettingsObjects) {
  const res: string[] = [];
  (item.logSettings.overwrittenProperties || []).forEach((obj) => {
    res.push(obj.key);
  });
  return res;
}

/**
 * Prepares a list of properties that need to be instrumented
 * Here, this can be a previous created list (settings.js: propertiesToInstrument)
 * or all properties of a given object (settings.js: propertiesToInstrument is empty)
 */
function getObjectProperties(
  context: PageWindow,
  item: SettingsObjects,
  pageObjectAt: PageObjectAt,
): PropertyGroup[] {
  // Normalised below to {depth, propertyNames, object} entries.
  let propertiesToInstrument: any = item.logSettings.propertiesToInstrument;
  const root = getPageObjectInContext(context, item.object);
  if (!root) {
    throw Error("Object " + item.object + " was undefined or a primitive.");
  }

  if (propertiesToInstrument === undefined || !propertiesToInstrument.length) {
    propertiesToInstrument = getPropertyNamesPerDepth(root, item.depth);
    // filter excluded and overwritten properties
    const excluded = getPropertyKeysToOverwrite(item).concat(
      item.logSettings.excludedProperties,
    );
    propertiesToInstrument = filterPropertiesPerDepth(
      propertiesToInstrument,
      excluded,
    );
  } else {
    // Copies: the list may be the shared default surface, which must not
    // collect this realm's objects.
    propertiesToInstrument = propertiesToInstrument.map(
      (propertyList: PropertiesToInstrument[number]) =>
        typeof propertyList === "string"
          ? { depth: 0, propertyNames: [propertyList] }
          : { ...propertyList, propertyNames: [...propertyList.propertyNames] },
    );
    const excluded = getPropertyKeysToOverwrite(item).concat(
      item.logSettings.excludedProperties,
    );
    propertiesToInstrument = filterPropertiesPerDepth(
      propertiesToInstrument,
      excluded,
    );
  }
  // The object each depth installs on, which is also what claims are keyed by.
  propertiesToInstrument.forEach((propertyList: PropertyGroup) => {
    propertyList.object = pageObjectAt(propertyList.depth);
  });
  return propertiesToInstrument;
}

function filterPropertiesPerDepth<T>(
  collection: { propertyNames: T[] }[],
  excluded: T[],
) {
  for (const elem of collection) {
    elem.propertyNames = elem.propertyNames.filter(
      (p) => !excluded.includes(p),
    );
  }
  return collection;
}

/*
 * Injects a function into the page context
 *
 * @param func: Function that shall be exported
 * @param context: target DOM
 * @param name: Name of the function (e.g., get width)
 */
// One page-compartment object per realm receives every `defineAs`; the page
// never reaches it.
let exportTarget: object | undefined;
function exportCustomFunction(
  func: unknown,
  context: PageWindow,
  name: string,
) {
  exportTarget ??= context.wrappedJSObject.Object.create(null);
  const exportedTry = getHost().exportFunction(func, exportTarget, {
    allowCrossOriginArguments: true,
    defineAs: name,
  });
  return exportedTry;
}

/*
 * Export an instrumented accessor into the page compartment under its
 * spec-prefixed native name ("get <prop>" / "set <prop>"): `defineAs` is the
 * only hook that names the page-side forwarder, and a bare property name would
 * leave `descriptor.get.name === "name"` where the native reports "get name".
 * The accessor literal already declares the native arity (0 or 1).
 */
function exportAccessor(
  context: PageWindow,
  accessor: unknown,
  functionType: "get" | "set",
  propertyName: string,
) {
  return exportCustomFunction(
    accessor,
    context,
    functionType + " " + propertyName,
  );
}

/*
 * Add notifications when a property is requested
 * TODO: Bring everything together at this point
 *
 * @param original: the original getter/setter function
 * @param object:
 * @param args:
 */
function instrumentGetObjectProperty(
  identifier: string,
  original: Invoker,
  newValue: unknown,
  object: Receiver,
  logSettings: LogSettings,
) {
  const originalValue = original(object, []);
  const returnValue = newValue !== undefined ? newValue : originalValue;
  try {
    const receiverName = selectReceiver(logSettings.receiverInterfaces, object);
    if (receiverName) {
      logGet(identifier, returnValue, logSettings, receiverName);
    }
  } catch {
    // never surface instrumentation failures
  }
  return returnValue;
}

function logGet(
  identifier: string,
  returnValue: unknown,
  logSettings: LogSettings,
  receiverName: ReceiverName,
) {
  const callContext = getOriginatingScriptContext(
    Boolean(logSettings.logCallStack),
  );
  // Match legacy semantics for function-valued gets: a plain `get` is only
  // logged for non-function values. When the property resolves to a function,
  // legacy emits a `get(function)` row IFF logFunctionGets is enabled, and
  // never a plain `get`. (Accessing `obj.method` without calling it.)
  if (typeof returnValue === "function") {
    if (logSettings.logFunctionGets) {
      logValue(
        identifier,
        returnValue,
        JSOperation.get_function,
        callContext,
        logSettings,
        receiverName,
      );
    }
    return;
  }
  logValue(
    identifier,
    returnValue,
    JSOperation.get,
    callContext,
    logSettings,
    receiverName,
  );
}
/*
 * Add notifications when a property is set
 *
 * @param original: the original getter/setter function
 * @param object:
 * @param args:
 */
function instrumentSetObjectProperty(
  identifier: string,
  original: Invoker,
  newValue: unknown,
  object: Receiver,
  logSettings: LogSettings,
) {
  try {
    const receiverName = selectReceiver(logSettings.receiverInterfaces, object);
    if (receiverName) {
      logValue(
        identifier,
        newValue,
        JSOperation.set,
        getOriginatingScriptContext(Boolean(logSettings.logCallStack)),
        logSettings,
        receiverName,
      );
    }
  } catch {
    // never surface instrumentation failures
  }
  return original(object, [newValue]);
}

/*
 * Creates a getter function
 *
 * @param descriptor: the descriptor of the original function
 * @param funcName: Name of property/function that shall be overwritten
 * @param newValue: in Case the value shall be changed
 */
function generateGetter(
  identifier: string,
  descriptor: PropertyDescriptor,
  propertyName: string,
  newValue: unknown = undefined,
  logSettings: LogSettings,
) {
  const original = pinNative(descriptor.get)!;
  return Object.getOwnPropertyDescriptor(
    {
      get [propertyName]() {
        try {
          return instrumentGetObjectProperty(
            identifier,
            original,
            newValue,
            this,
            logSettings,
          );
        } catch (error) {
          throw toPageError(error);
        }
      },
    },
    propertyName,
  )!.get;
}

/*
 * Creates a setter function
 *
 * @param descriptor: the descriptor of the original function
 * @param funcName: Name of property/function that shall be overwritten
 * @param newValue: in Case the value shall be changed
 */
function generateSetter(
  identifier: string,
  descriptor: PropertyDescriptor,
  propertyName: string,
  logSettings: LogSettings,
) {
  const original = pinNative(descriptor.set)!;
  return Object.getOwnPropertyDescriptor(
    {
      set [propertyName](value: unknown) {
        try {
          instrumentSetObjectProperty(
            identifier,
            original,
            value,
            this,
            logSettings,
          );
        } catch (error) {
          throw toPageError(error);
        }
      },
    },
    propertyName,
  )!.set;
}

function isObject(value: unknown): value is object {
  return Object(value) === value;
}

/*
 * Retrieves an object in a context
 *
 * @param context: the window object that is currently instrumented
 * @param object: the subobject needed
 */
function getPageObjectInContext(
  context: PageGlobals,
  context_object: string,
): object | undefined {
  const value = context[context_object] as
    { prototype?: object } | null | undefined;
  const object = value?.prototype || value;
  // A global may be null or a primitive, such as `origin`.
  return isObject(object) ? object : undefined;
}

/*
 * Entry point to creates (g/s)etter functions,
 * instrument them and inject them to the page
 * context
 */
function instrumentGetterSetter(
  context: PageWindow,
  descriptor: PropertyDescriptor,
  identifier: string,
  pageObject: object,
  propertyName: string,
  newValue: unknown = undefined,
  logSettings: LogSettings,
) {
  // A getter-only property's descriptor still has a `set` key (undefined): only
  // the accessors the native property exposes are replaced, so no synthetic
  // setter appears (native localStorage has none).
  const get =
    typeof descriptor.get === "function"
      ? exportAccessor(
          context,
          generateGetter(
            identifier,
            descriptor,
            propertyName,
            newValue,
            logSettings,
          ),
          "get",
          propertyName,
        )
      : undefined;
  const set =
    typeof descriptor.set === "function"
      ? exportAccessor(
          context,
          generateSetter(identifier, descriptor, propertyName, logSettings),
          "set",
          propertyName,
        )
      : undefined;
  if (get) {
    descriptor.get = get;
  }
  if (set) {
    descriptor.set = set;
  }
  Object.defineProperty(pageObject, propertyName, descriptor);
}

/*
 * Build the replacement function for an instrumented method: it logs each call
 * on a receiver the entry selects and forwards every call to the original with
 * the page's `this` and arguments.
 *
 * Exceptions from the original are page-realm objects (the native runs in the
 * page realm) and propagate untouched: exportFunction hands page-realm
 * exceptions back to the page as the identical object. Logging failures are
 * swallowed so they can never surface to the page.
 */
function functionGenerator(
  identifier: string,
  original: AnyFunction,
  logSettings: LogSettings,
) {
  const invoke = pinNative(original)!;
  /* eslint-disable prefer-rest-params -- the page-visible arity comes from makeArityForwarder; `arguments` forwards the variadic call. */
  function temp(this: Receiver) {
    let callId: number | undefined;
    try {
      const receiverName = selectReceiver(logSettings.receiverInterfaces, this);
      if (receiverName) {
        callId = logCall(
          identifier,
          arguments,
          getOriginatingScriptContext(Boolean(logSettings.logCallStack)),
          Boolean(logSettings.logFunctionsAsStrings),
          receiverName,
          Boolean(logSettings.logCallResults),
        );
      }
    } catch {
      // never surface instrumentation failures
    }
    try {
      const result = invoke(this, arguments);
      if (callId !== undefined) {
        logCallResult(callId, () =>
          serializeObject(result, Boolean(logSettings.logFunctionsAsStrings)),
        );
      }
      return result;
    } catch (error) {
      if (callId !== undefined) {
        logCallResult(callId);
      }
      throw toPageError(error);
    }
  }
  /* eslint-enable prefer-rest-params */
  const arity = getNativeArity(original);
  return makeArityForwarder(temp, arity);
}

/** Throws before touching `f` unless `f` is a constructor. */
function isConstructor(f: unknown): boolean {
  try {
    Reflect.construct(String, [], f as AnyFunction);
    return true;
  } catch {
    return false;
  }
}

/*
 * Read a native function's declared arity (.length) defensively. Returns 0 for
 * anything that is not a function or has no numeric `length`.
 */
function getNativeArity(original: unknown): number {
  try {
    if (typeof original !== "function") {
      return 0;
    }
    const d = Object.getOwnPropertyDescriptor(original, "length");
    return d && typeof d.value === "number" ? d.value : 0;
  } catch {
    return 0;
  }
}

// Bounds the generated parameter list; no native function comes close.
const MAX_FORWARDER_ARITY = 256;

/*
 * A forwarder to `impl` that declares `arity` parameters, so the function
 * exportFunction derives from it has the native `.length`. A method definition,
 * so it is not a constructor.
 */
const arityForwarderCache: Record<
  number,
  (impl: unknown, apply: typeof Reflect.apply) => unknown
> = {};
function makeArityForwarder(impl: unknown, arity: number): unknown {
  if (!Number.isInteger(arity) || arity < 0) {
    arity = 0;
  } else if (arity > MAX_FORWARDER_ARITY) {
    arity = MAX_FORWARDER_ARITY;
  }
  let factory = arityForwarderCache[arity];
  if (!factory) {
    const params = [];
    for (let i = 0; i < arity; i++) {
      params.push("a" + i);
    }
    /* eslint-disable no-new-func -- a fixed template over an integer arity. */
    factory = new Function(
      "__impl",
      "__apply",
      "return ({ f(" +
        params.join(", ") +
        ") { return __apply(__impl, this, arguments); } }).f;",
    ) as (impl: unknown, apply: typeof Reflect.apply) => unknown;
    /* eslint-enable no-new-func */
    arityForwarderCache[arity] = factory;
  }
  return factory(impl, reflectApply);
}

/* Replaces a method with its instrumented forwarder, named after the native. */
function instrumentFunction(
  context: PageWindow,
  descriptor: PropertyDescriptor,
  identifier: string,
  pageObject: object,
  propertyName: string,
  logSettings: LogSettings,
) {
  const original = descriptor.value;
  const tempFunction = functionGenerator(identifier, original, logSettings);
  const exportedFunction = exportCustomFunction(
    tempFunction,
    context,
    original.name,
  );
  descriptor.value = exportedFunction;
  Object.defineProperty(pageObject, propertyName, descriptor);
}

/*
 * Builds a synthetic accessor descriptor for a property that does not yet exist
 * on the target (a non-existing property). A closure variable backs a native-shaped
 * get/set pair; ``instrumentGetterSetter`` then wraps both with
 * ``exportFunction`` so the page sees getters/setters that report
 * ``[native code]`` — indistinguishable from a real accessor of that name. This
 * mirrors legacy ``nonExistingPropertiesToInstrument`` (``undefinedPropDesc`` in
 * ``lib/js-instruments.ts``), letting a study capture access to decoy property
 * names a tracker might probe.
 */
function makeNonExistingPropertyDescriptor(): PropertyDescriptor {
  let backingValue: unknown;
  const descriptor: PropertyDescriptor = {
    get() {
      return backingValue;
    },
    set(value) {
      backingValue = value;
    },
    enumerable: false,
    configurable: true,
  };
  ownAccessors.add(descriptor.get!);
  ownAccessors.add(descriptor.set!);
  return descriptor;
}

/*
 * Helper class to perform all needed functionality
 *
 * @param context: the window object that is currently instrumented
 * @param object: child object that shall be instumented
 */
function instrument(
  context: PageWindow,
  item: SettingsObjects,
  pageObjectAt: PageObjectAt,
  depth: number,
  propertyName: string,
  newValue: unknown = undefined,
): boolean {
  // Replacing a prototype's `constructor` breaks `x.constructor === X`.
  if (propertyName === "constructor") {
    return false;
  }
  try {
    const identifier = item.instrumentedName + "." + propertyName;
    const pageObject = pageObjectAt(depth);
    const ownDescriptor = Object.getOwnPropertyDescriptor(
      pageObject,
      propertyName,
    );
    let descriptor =
      ownDescriptor ?? getPropertyDescriptor(pageObject, propertyName);
    const logSettings: LogSettings = item.logSettings;
    if (descriptor !== undefined && ownDescriptor === undefined) {
      // Installing an inherited property as own would change
      // hasOwnProperty/ownKeys on `pageObject`: a custom entry's `depth` must
      // land on the object that owns it.
      getHost().reportError(
        "refusing to instrument inherited property '" +
          propertyName +
          "' as an own property — the configured `depth` resolved to an " +
          "object that does not natively own it, which would be " +
          "page-detectable. Fix the entry's `depth` to land on the owning " +
          "object.",
      );
      return false;
    }
    if (descriptor === undefined) {
      // The property does not exist on the target. Only instrument it when the
      // study explicitly opted this name in via nonExistingPropertiesToInstrument
      // (a non-existing property); otherwise there is nothing to instrument and adding
      // an accessor would be a gratuitous, page-observable artifact.
      const nonExisting = logSettings.nonExistingPropertiesToInstrument;
      if (!nonExisting.includes(propertyName)) {
        return false;
      }
      descriptor = makeNonExistingPropertyDescriptor();
    }
    if (typeof descriptor.value === "function") {
      if (newValue !== undefined) {
        getHost().reportError(
          "refusing to overwrite method '" +
            identifier +
            "' — overwrittenProperties replaces a property's value on read " +
            "and applies to accessors only.",
        );
        return false;
      }
      if (isConstructor(descriptor.value)) {
        // The forwarder cannot be constructed and has no `prototype`.
        getHost().reportError(
          "refusing to instrument constructor '" +
            identifier +
            "' — the instrumented replacement could not be called with " +
            "`new`, which would break the page. Instrument its prototype's " +
            "members instead.",
        );
        return false;
      }
      instrumentFunction(
        context,
        descriptor,
        identifier,
        pageObject,
        propertyName,
        logSettings,
      );
    } else {
      instrumentGetterSetter(
        context,
        descriptor,
        identifier,
        pageObject,
        propertyName,
        newValue,
        logSettings,
      );
    }
    return true;
  } catch (error) {
    getHost().reportError(
      "could not instrument " + item.instrumentedName + "." + propertyName,
      error,
    );
    return false;
  }
}

/*
 * The entry each instrumented property of each page object is wrapped under. A
 * property is wrapped once even when several settings entries (or repeated
 * frame interception) resolve to the same prototype: the first entry claiming it
 * supplies its label and flags, and every later one adds its receivers. The
 * wrapper reads the claim's own logSettings, so it sees them.
 */
const instrumentedProperties = new WeakMap<
  object,
  Map<string, SettingsObjects>
>();

/** The entry to wrap the property under, or null if it is already wrapped. */
function claimProperty(
  object: object,
  propertyName: string,
  item: SettingsObjects,
): SettingsObjects | null {
  let claims = instrumentedProperties.get(object);
  if (!claims) {
    claims = new Map();
    instrumentedProperties.set(object, claims);
  }
  const claim = claims.get(propertyName);
  if (claim) {
    mergeClaim(claim, item, propertyName);
    return null;
  }
  const own = { ...item, logSettings: { ...item.logSettings } };
  claims.set(propertyName, own);
  return own;
}

function mergeClaim(
  claim: SettingsObjects,
  item: SettingsObjects,
  propertyName: string,
) {
  const kept = claim.logSettings;
  const added = item.logSettings;
  const receivers = kept.receiverInterfaces;
  // Absent means every receiver.
  kept.receiverInterfaces = receivers &&
    added.receiverInterfaces && [
      ...receivers,
      ...added.receiverInterfaces.filter((name) => !receivers.includes(name)),
    ];
  const conflicts = (
    [
      "logCallStack",
      "logFunctionsAsStrings",
      "logFunctionGets",
      "logCallResults",
    ] as const
  ).filter((flag) => Boolean(kept[flag]) !== Boolean(added[flag]));
  if (conflicts.length) {
    getHost().reportError(
      "settings entries '" +
        claim.instrumentedName +
        "' and '" +
        item.instrumentedName +
        "' both list '" +
        propertyName +
        "' of '" +
        item.object +
        "' but differ in " +
        conflicts.join(", ") +
        "; the first entry's values apply.",
    );
  }
}

/** The page object an entry installs on at each depth, resolved once. */
function pageObjectsOf(
  context: PageWindow,
  item: SettingsObjects,
): PageObjectAt {
  const byDepth = new Map<number, object>();
  let root: object | undefined;
  return (depth) => {
    if (!byDepth.has(depth)) {
      root ??= getPageObjectInContext(context.wrappedJSObject, item.object);
      byDepth.set(depth, getPrototypeByDepth(root, depth));
    }
    return byDepth.get(depth)!;
  };
}

/**
 * ``new Worker`` is recorded from the actor's report, not by a wrapper. Returns
 * the entry without that ``constructor``, or null if it asks for nothing else.
 */
function observeWorkerCreation(item: SettingsObjects): SettingsObjects | null {
  if (item.object !== "Worker") {
    return item;
  }
  const { propertiesToInstrument, excludedProperties } = item.logSettings;
  const groups = propertiesToInstrument.map((entry) =>
    typeof entry === "string" ? { depth: 0, propertyNames: [entry] } : entry,
  );
  const isCreation = (depth: number, name: string) =>
    depth === 0 && name === "constructor";
  if (
    !groups.some(({ depth, propertyNames }) =>
      propertyNames.some((name) => isCreation(depth, name)),
    )
  ) {
    return item;
  }
  if (!excludedProperties.includes("constructor")) {
    getHost().onWorker((url, name, nested) => {
      try {
        logCall(
          item.instrumentedName,
          name ? [url, { name }] : [url],
          // A nested worker's caller is on its parent's thread.
          nested
            ? EMPTY_CONTEXT
            : getOriginatingScriptContext(
                Boolean(item.logSettings.logCallStack),
              ),
          false,
          () => null,
          false,
        );
      } catch {
        // never surface instrumentation failures
      }
    });
  }
  const rest = groups
    .map(({ depth, propertyNames }) => ({
      depth,
      propertyNames: propertyNames.filter((name) => !isCreation(depth, name)),
    }))
    .filter(({ propertyNames }) => propertyNames.length);
  const { nonExistingPropertiesToInstrument, overwrittenProperties } =
    item.logSettings;
  if (
    !rest.length &&
    !nonExistingPropertiesToInstrument.length &&
    !overwrittenProperties?.length
  ) {
    return null;
  }
  return {
    ...item,
    logSettings: {
      ...item.logSettings,
      // Not [], which means every member.
      propertiesToInstrument: rest.length
        ? rest
        : [{ depth: 0, propertyNames: [] }],
    },
  };
}

function startInstrument(context: PageWindow) {
  pageGlobal = context.wrappedJSObject;
  realmWindow = context;
  realmGlobal = context.Object;
  for (const entry of resolveInstrumentationSettings()) {
    // Before the interface is resolved, which the page could see.
    const item = observeWorkerCreation(entry);
    if (!item) {
      continue;
    }
    const pageObjectAt = pageObjectsOf(context, item);
    // retrieve Object properties along the chain
    let propertyCollection;
    try {
      // Some interfaces (AudioWorkletNode) exist in secure contexts only.
      if (!context.isSecureContext && context[item.object] === undefined) {
        continue;
      }
      propertyCollection = getObjectProperties(context, item, pageObjectAt);
    } catch (err) {
      getHost().reportError(
        "could not resolve settings entry '" + item.instrumentedName + "'",
        err,
      );
      continue;
    }
    let covered = 0;
    // Instrument each Property per object/prototype
    if (propertyCollection.length > 0) {
      propertyCollection.forEach(({ depth, propertyNames, object }) => {
        propertyNames.forEach((propertyName) => {
          const claim = claimProperty(object, propertyName, item);
          if (
            !claim ||
            instrument(context, claim, pageObjectAt, depth, propertyName)
          ) {
            covered++;
          }
        });
      });
    }
    // Instrument non-existing properties: names that do not yet exist
    // on the target. instrument() synthesizes a native-looking accessor for any
    // name listed here (see makeNonExistingPropertyDescriptor). Mirrors legacy's
    // dedicated nonExistingPropertiesToInstrument loop.
    const nonExisting = item.logSettings.nonExistingPropertiesToInstrument;
    if (nonExisting.length) {
      nonExisting.forEach((propertyName) => {
        if (item.logSettings.excludedProperties.includes(propertyName)) {
          return;
        }
        if (
          instrument(context, item, pageObjectAt, item.depth || 0, propertyName)
        ) {
          covered++;
        }
      });
    }
    // Instrument properties and overwrite their return value
    if (item.logSettings.overwrittenProperties) {
      item.logSettings.overwrittenProperties.forEach(({ key: name, value }) => {
        const root = getPageObjectInContext(context, item.object);
        if (root) {
          let found;
          try {
            found = findPropertyInChain(root, name);
          } catch (error) {
            getHost().reportError(
              "could not overwrite " + item.instrumentedName + "." + name,
              error,
            );
            return;
          }
          if (
            instrument(
              context,
              item,
              pageObjectAt,
              found.depth,
              found.propertyName,
              value,
            )
          ) {
            covered++;
          }
        } else {
          getHost().reportError(
            "could not instrument " +
              item.object +
              ". Encountered undefined object.",
          );
        }
      });
    }
    if (covered === 0) {
      getHost().reportError(
        "settings entry '" +
          item.instrumentedName +
          "' (object '" +
          item.object +
          "', depth " +
          item.depth +
          ") instruments no member; check its object and depth.",
      );
    }
  }
}

export { startInstrument };
