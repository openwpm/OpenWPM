const settings = arguments[0];

// Globals the walked page defines itself, which other pages do not have.
const pageGlobals = (function () {
  const frame = document.createElement("iframe");
  document.documentElement.appendChild(frame);
  const native = new Set(Object.getOwnPropertyNames(frame.contentWindow));
  frame.remove();
  return new Set(
    Object.getOwnPropertyNames(window).filter((name) => !native.has(name)),
  );
})();

function getPropertyNames(subject) {
  // Mirror Object.getPropertyNames in lib/js-instruments.ts (~74-86):
  // own property names plus every prototype's own names up the chain.
  let props = Object.getOwnPropertyNames(subject);
  if (subject === window) {
    props = props.filter((name) => !pageGlobals.has(name));
  }
  let proto = Object.getPrototypeOf(subject);
  while (proto !== null) {
    props = props.concat(Object.getOwnPropertyNames(proto));
    proto = Object.getPrototypeOf(proto);
  }
  return props;
}

function isObject(object, propertyName) {
  // Mirror isObject in lib/js-instruments.ts (~418-430).
  let property;
  try {
    property = object[propertyName];
  } catch (e) {
    return false;
  }
  if (property === null) {
    return false;
  }
  return typeof property === "object";
}

function constructorName(obj) {
  try {
    return obj && obj.constructor ? obj.constructor.name : null;
  } catch (e) {
    return null;
  }
}

// The OWN property names of the prototype the stealth instrument resolves and
// hooks for a given constructor name, at depth 0. This MUST mirror the stealth
// resolution path exactly:
//   getContextualPrototypeFromString (Extension/src/stealth/instrument.ts ~477)
//     proto = window[ctor].prototype || Object.getPrototypeOf(window[ctor])
//   getPropertyNamesPerDepth(proto, 0) (instrument.ts ~427-444)
//     → Object.getOwnPropertyNames(proto)   // depth 0: ONLY the proto's OWN names
// Anything legacy's getPropertyNames(instance) covers beyond this set is an
// inherited-chain member the stealth depth-0 entry does NOT cover.
function stealthOwnNames(ctor) {
  if (!ctor) {
    return null;
  }
  let resolved;
  try {
    resolved = window[ctor];
  } catch (e) {
    return null;
  }
  if (!resolved) {
    return null;
  }
  let proto;
  try {
    proto = resolved.prototype ? resolved.prototype : Object.getPrototypeOf(resolved);
  } catch (e) {
    return null;
  }
  if (proto === undefined || proto === null) {
    return null;
  }
  try {
    return Object.getOwnPropertyNames(proto);
  } catch (e) {
    return null;
  }
}

// The universal prototypes every object inherits from. Members defined on these
// are, by default, surfaced as untranslated rather than emitted as a shared-prototype
// entry (instrumenting them would fire on virtually every receiver — site-wide
// flood / noise). This identity list is only a CONSERVATIVE in-realm hint: it
// reliably flags universal prototypes of objects created INSIDE the walker
// (content-script realm), but NOT those of page objects (e.g. ``navigator``),
// whose chain terminates in the PAGE realm's distinct ``Object.prototype`` — a
// different object that ``=== Object.prototype`` here does not match. The
// AUTHORITATIVE universal classification is therefore done by NAME on the Python
// side (``UNIVERSAL_PROTOTYPE_CONSTRUCTORS`` / ``is_universal``); this list only
// keeps content-script-realm universals out of the ``realInterface`` path.
function universalProtos() {
  const out = [];
  try { out.push(Object.prototype); } catch (e) {}
  try { out.push(Function.prototype); } catch (e) {}
  try { out.push(Array.prototype); } catch (e) {}
  return out;
}

// For a REACHED node, resolve where each INHERITED member is defined along the
// object's prototype chain: the owning prototype's interface name, and whether
// that prototype is a REAL global interface prototype (window[name].prototype)
// the stealth instrument can hook ONCE and attribute by receiver interface.
//
// Returns an array of {member, owner, realInterface} for every inherited member:
//   member        - the property name
//   owner         - constructor.name of the prototype object that owns it
//                   (e.g. "EventTarget" for addEventListener), or null
//   realInterface - true iff window[owner] && window[owner].prototype === proto
//                   (a hookable global interface prototype) AND proto is not an
//                   in-realm universal prototype (see universalProtos). NOTE: for
//                   a PAGE object reached through the Xray (e.g. navigator), even
//                   the universal owners (Object/Function/Array) report
//                   realInterface=true, because window[owner].prototype resolves
//                   the PAGE realm and matches the chain, while the content-script
//                   universalProtos identity list does not. Universal owners are
//                   thus disambiguated by NAME on the Python side
//                   (UNIVERSAL_PROTOTYPE_CONSTRUCTORS), not by this flag alone.
// "Inherited" = present in legacy's own+chain set but NOT an own name of the
// leaf interface's prototype (stealthOwnNames) — the exact gap the depth-0
// stealth entry misses.
function inheritedOwners(object, leafOwnSet) {
  const universals = universalProtos();
  // Null-prototype dedup map: a plain {} inherits toString/valueOf/... from
  // Object.prototype, so `name in seen` would spuriously match exactly the
  // Object.prototype members we are trying to record.
  const seen = Object.create(null);
  const out = [];
  let proto;
  try {
    proto = Object.getPrototypeOf(object);
  } catch (e) {
    return out;
  }
  // Skip the leaf interface's own prototype: its members are covered by the
  // depth-0 stealth entry and are not "inherited" for this purpose.
  while (proto !== null) {
    let ownerName = null;
    let ownerProto = proto;
    try {
      ownerName = proto.constructor ? proto.constructor.name : null;
    } catch (e) {
      ownerName = null;
    }
    // Conservative in-realm universal check: matches only when `proto` is the
    // SAME object as the content script's Object/Function/Array.prototype, i.e.
    // for objects created inside the walker. A page object's chain (e.g.
    // navigator) terminates in the PAGE realm's distinct Object.prototype, which
    // does NOT match here — so universal owners of page objects fall through as
    // realInterface=true and are disambiguated by NAME on the Python side
    // (UNIVERSAL_PROTOTYPE_CONSTRUCTORS). This check is not a robustness barrier
    // against page tampering; it is a best-effort filter for the in-realm case.
    let isUniversal = false;
    for (const u of universals) {
      if (u === proto) { isUniversal = true; break; }
    }
    let realInterface = false;
    if (!isUniversal && ownerName) {
      try {
        const g = window[ownerName];
        if (g && g.prototype === ownerProto) {
          realInterface = true;
        }
      } catch (e) {
        realInterface = false;
      }
    }
    let names;
    try {
      names = Object.getOwnPropertyNames(proto);
    } catch (e) {
      names = [];
    }
    for (const name of names) {
      if (leafOwnSet.indexOf(name) !== -1) {
        continue; // covered by the depth-0 stealth entry
      }
      if (name in seen) {
        continue; // first (closest) owner wins
      }
      seen[name] = true;
      // Stealth hooks methods and accessors, not plain values.
      let isFunction = false;
      let isAccessor = false;
      try {
        const d = Object.getOwnPropertyDescriptor(proto, name);
        isFunction = !!(d && typeof d.value === "function");
        isAccessor = !!(d && (d.get || d.set));
      } catch (e) {
        isFunction = false;
      }
      out.push({
        member: name,
        owner: ownerName,
        realInterface: realInterface,
        isFunction: isFunction,
        isAccessor: isAccessor,
      });
    }
    try {
      proto = Object.getPrototypeOf(proto);
    } catch (e) {
      break;
    }
  }
  return out;
}

// Every global interface with a prototype: [name the instrument reads off a
// receiver, prototype].
const interfaces = Object.getOwnPropertyNames(window).flatMap((name) => {
  if (pageGlobals.has(name)) {
    return [];
  }
  try {
    const proto = typeof window[name] === "function" && window[name].prototype;
    return proto ? [[proto.constructor.name, proto]] : [];
  } catch (e) {
    return [];
  }
});

// The interfaces whose objects legacy records a member of ``object`` for. A
// member redefined on a prototype is also reached by the interfaces below it.
function receiversOf(object, ctor) {
  const receivers = new Set([ctor]);
  for (const [name, proto] of interfaces) {
    if (Object.prototype.isPrototypeOf.call(object, proto)) {
      receivers.add(name);
    }
  }
  return [...receivers];
}

// ``object``'s interface, if hooking its prototype also records other interfaces.
function ownReceivers(object, ctor, leafOwn) {
  const proto = leafOwn && window[ctor].prototype;
  return proto && proto !== object && receiversOf(proto, ctor).length > 1
    ? [ctor]
    : null;
}

// Why the stealth instrument cannot hook ``holder``'s own ``name``, or null.
// ``target`` is the object legacy redefines the member on.
function unhookableKind(holder, name, target) {
  const d = Object.getOwnPropertyDescriptor(holder, name);
  if (!d) {
    return null;
  }
  if (name === "constructor") {
    return "constructor";
  }
  if (holder === target && !d.configurable) {
    return "unforgeable";
  }
  if (typeof d.value === "function") {
    return isConstructor(d.value) ? "constructor" : null;
  }
  return "value" in d ? "data" : null;
}

function unhookableMembers(object, ctor, leafOwn, instanceOwn) {
  const out = {};
  const note = (holder, names) => {
    for (const name of names) {
      const kind = unhookableKind(holder, name, object);
      if (kind) {
        out[name] = kind;
      }
    }
  };
  if (leafOwn) {
    note(window[ctor].prototype || window[ctor], leafOwn);
  }
  note(object, instanceOwn);
  return out;
}

// One record per node an entry reaches: entries reaching the same object differ
// in their logSettings.
const reached = {};

// ``settingsName`` is the entry, which for a function names a member of
// ``object`` (``isFunctionEntry``).
function recordNode(
  object,
  instrumentedName,
  propertyNames,
  instanceObjectName,
  settingsName,
  isFunctionEntry,
) {
  const key = JSON.stringify([settingsName, instrumentedName]);
  if (!(key in reached)) {
    const ctor = constructorName(object);
    // Stealth never hooks Object.prototype for a plain object, so its members
    // are inherited ones.
    const leafOwn = ctor === "Object" ? null : stealthOwnNames(ctor);
    // The OWN property names of the reached INSTANCE object itself. For a WebIDL
    // [Global] object (window) the interface and included-mixin members (fetch,
    // atob, setTimeout, name, ...) are installed as OWN properties of the
    // instance, NOT on Window.prototype — so they appear here yet are absent from
    // BOTH stealthOwnNames (window[ctor].prototype's own names) AND inheritedOwners
    // (which walks the prototype chain ABOVE the instance). The Python side uses
    // this set to route such instance-own members to a dedicated instance-resolved
    // entry instead of misclassifying them as absent from the object.
    let instanceOwn;
    try {
      instanceOwn = Object.getOwnPropertyNames(object);
    } catch (e) {
      instanceOwn = [];
    }
    reached[key] = {
      instrumentedName: instrumentedName,
      // The legacy entry whose logSettings apply.
      settingsName: settingsName,
      isFunctionEntry: isFunctionEntry,
      constructorName: ctor,
      receivers: receiversOf(object, ctor),
      ownReceivers: ownReceivers(object, ctor, leafOwn),
      // The names legacy instruments at this node: own + the ENTIRE prototype
      // chain (getPropertyNames), minus excluded — recorded in propertyNames.
      propertyNames: [],
      // The names the emitted stealth entry (object=ctor, depth 0) ACTUALLY
      // covers: the OWN names of window[ctor].prototype. null when the
      // constructor does not resolve to a hookable prototype.
      stealthOwnNames: leafOwn,
      // The OWN names of the instance object (see above).
      instanceOwnNames: instanceOwn,
      // Own members of the prototype or the instance that stealth cannot hook.
      unhookable: unhookableMembers(object, ctor, leafOwn, instanceOwn),
      // A name by which the stealth instrument can resolve this node directly as
      // an INSTANCE (context.wrappedJSObject[name], with NO constructor .prototype
      // redirection), or null. Only set for a top-level node whose legacy object
      // string resolves straight to the instance (e.g. "window"); required to hook
      // a [Global] object's instance-own members.
      instanceObjectName: instanceObjectName || null,
      // Per inherited member: which prototype owns it and whether that prototype
      // is a hookable global interface (→ interface-attributed shared-prototype
      // capture) or a universal prototype (→ untranslated). Keyed off the live chain.
      inheritedOwners: inheritedOwners(object, leafOwn || []),
    };
  }
  const seen = reached[key].propertyNames;
  for (const p of propertyNames) {
    if (seen.indexOf(p) === -1) {
      seen.push(p);
    }
  }
}

// Paths whose members are already requested under another path.
const aliases = [];

// Replay of instrumentObject (lib/js-instruments.ts ~660-732), recording instead
// of instrumenting. The object graph is cyclic, so legacy's path-wise descent is
// exponential in depth. Stealth hooks interfaces, so a second path to an object,
// or a second object of a fully requested interface, adds nothing: each is
// visited once, breadth-first, which gives an object its shortest path and the
// most remaining depth.
function walk(root, rootName, logSettings, rootInstanceName) {
  const requested = logSettings.propertiesToInstrument;
  // A cycle back to a root requested in part reaches all its members.
  const seenObjects = new Map(
    requested !== null && !requested.length ? [[root, rootName]] : [],
  );
  const seenInterfaces = new Map();
  const queue = [
    {
      object: root,
      path: rootName,
      depth: logSettings.recursive ? logSettings.depth : 0,
      requested: requested,
      instanceName: rootInstanceName,
    },
  ];
  for (const { object, path, depth, requested, instanceName } of queue) {
    const isFull = requested !== null && requested.length === 0;
    const isIncluded = (name) =>
      logSettings.excludedProperties.indexOf(name) === -1;
    const names = (isFull ? getPropertyNames(object) : requested || []).filter(
      isIncluded,
    );
    const ctor = constructorName(object);
    // Plain containers are reported one by one, as none is translated.
    const isInterface = ctor && ctor !== "Object" && ctor !== "Array";
    if (isInterface && seenInterfaces.has(ctor)) {
      aliases.push({ path: path, sameAs: seenInterfaces.get(ctor) });
    } else {
      recordNode(
        object,
        path,
        names.concat(nonExistingMembers(logSettings)),
        instanceName,
        rootName,
        false,
      );
      if (isFull && isInterface) {
        seenInterfaces.set(ctor, path);
      }
    }
    if (depth <= 0) {
      continue;
    }
    for (const name of new Set(names)) {
      if (name === "__proto__" || !isObject(object, name)) {
        continue;
      }
      const child = object[name];
      const childPath = path + "." + name;
      if (seenObjects.has(child)) {
        aliases.push({ path: childPath, sameAs: seenObjects.get(child) });
        continue;
      }
      seenObjects.set(child, childPath);
      queue.push({
        object: child,
        path: childPath,
        depth: depth - 1,
        requested: [],
        // The one nested object with own members stealth can hook.
        instanceName: child === window ? "window" : null,
      });
    }
  }
}

function isConstructor(f) {
  try {
    Reflect.construct(String, [], f);
    return true;
  } catch (e) {
    return false;
  }
}

function nonExistingMembers(logSettings) {
  return logSettings.nonExistingPropertiesToInstrument.filter(
    (name) => !logSettings.excludedProperties.includes(name),
  );
}

// Entries naming a function ("window.fetch"), which ask for the function itself:
// it is requested as a member of its parent.
const functions = [];

// The global name by which the stealth instrument resolves ``object`` itself, as
// needed to hook its own members, or null. Mirrors getPageObjectInContext in
// Extension/src/stealth/instrument.ts, which prefers window[name].prototype.
function instanceName(expression, object) {
  if (object === window) {
    return "window"; // whichever alias (self, top, ...) names it
  }
  const name = expression.replace(/^window\./, "");
  try {
    return window[name] === object && !object.prototype ? name : null;
  } catch (e) {
    return null;
  }
}

function recordFunction(f, setting) {
  const { propertiesToInstrument } = setting.logSettings;
  const requested = propertiesToInstrument || [];
  // "parent.member" or "parent['member']"
  const split = /^(.+?)(?:\.([\w$]+)|\[(['"])([\w$]+)\3\])$/.exec(setting.object);
  const parent = split && eval(split[1]);
  // A function object holds statics, or inherits from Function.prototype.
  const isFunctionMember =
    typeof parent === "function" && parent !== window.Function.prototype;
  const isRequested =
    propertiesToInstrument !== null &&
    !requested.length &&
    !isConstructor(f) &&
    !!split &&
    !isFunctionMember;
  functions.push({
    path: setting.instrumentedName,
    name: f.name,
    isConstructor: isConstructor(f),
    isFunctionMember: isFunctionMember,
    isRequested: isRequested,
    members: requested.concat(nonExistingMembers(setting.logSettings)),
  });
  if (isRequested) {
    recordNode(
      parent,
      split[1],
      [split[2] || split[4]],
      instanceName(split[1], parent),
      setting.instrumentedName,
      true,
    );
  }
}

const errors = [];
for (const setting of settings) {
  let object;
  try {
    // Mirror the legacy resolver: instrumentJS evals item.object
    // (lib/js-instruments.ts ~761).
    object = eval(setting.object);
  } catch (e) {
    errors.push({ object: setting.object, error: String(e) });
    continue;
  }
  if (object === undefined || object === null) {
    errors.push({ object: setting.object, error: "resolved to null/undefined" });
    continue;
  }
  if (
    setting.logSettings.propertiesToInstrument === null &&
    !nonExistingMembers(setting.logSettings).length
  ) {
    continue; // requests nothing
  }
  if (typeof object === "function") {
    recordFunction(object, setting);
    continue;
  }
  if (typeof object !== "object") {
    errors.push({
      object: setting.object,
      error:
        `is a ${typeof object}, not an object; ` +
        "request it as a member of its parent",
    });
    continue;
  }
  walk(
    object,
    setting.instrumentedName,
    setting.logSettings,
    instanceName(setting.object, object),
  );
}

return JSON.stringify({
  reached: Object.values(reached),
  aliases: aliases,
  functions: functions,
  errors: errors,
});
