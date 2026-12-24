"""Translate a legacy ``js_instrument_settings`` config into an equivalent flat,
non-recursive ``stealth_js_instrument_settings`` config.

The stealth JavaScript instrument (``Extension/src/stealth``) never recurses:
recursion requires mutating the page's in-page object graph, which is
page-observable (see ``docs/developers/Stealth-Instrumentation.rst``), so its
settings have no ``recursive`` field.

Given a researcher's legacy settings list — including ``recursive`` entries —
this module launches a lightweight Firefox, replays the legacy descent
(``instrumentObject`` in ``Extension/src/lib/js-instruments.ts``) over the live
object graph, and emits a flat list of stealth entries that cover the same API
surface without recursion.

Each reached node becomes one stealth entry ``{object, instrumentedName, depth,
logSettings}`` where ``object`` is the node's ``constructor.name`` (the bare
global name stealth resolves against the page scope) and ``instrumentedName`` is
the legacy symbol path.

Coverage: what is representable, and what is surfaced as untranslatable
-----------------------------------------------------------------------
Every legacy member is accounted for: a member is EITHER represented in the new
stealth config OR surfaced as an :class:`UntranslatedEntry` (the second element
of the returned tuple). Nothing is dropped silently. Members fall into four
classes:

1. **Untranslatable node** — a node whose ``constructor.name`` is ``Object``/
   ``Array``/falsy has no global interface prototype to hook, so the whole node
   cannot be expressed as a stealth entry (e.g. ``navigator.languages``, a plain
   ``Array``). Surfaced as an :class:`UntranslatedEntry`. An entry naming a
   namespace object of the window (``window.console``) is translated: stealth
   hooks its own members on the object itself.

2. **Universal-prototype inherited members** — legacy's
   ``Object.getPropertyNames(instance)`` instruments the instance's own names
   PLUS the entire prototype chain to ``null``. The leaf stealth entry uses
   ``depth: 0``, so ``getPropertyNamesPerDepth(proto, 0)`` (stealth
   ``instrument.ts``) covers only the LEAF interface prototype's OWN names.
   Inherited members owned by a UNIVERSAL prototype (``Object.prototype``,
   ``Function.prototype``, ``Array.prototype`` — e.g. ``toString``, ``valueOf``,
   ``hasOwnProperty``) are deliberately left uninstrumented: hooking such a member
   would fire on virtually every receiver on the page, flooding the log with
   noise. Each is surfaced as an :class:`UntranslatedEntry` with an explanatory
   reason.

   Inherited members owned by a REAL global interface prototype (e.g.
   ``EventTarget.prototype.addEventListener``) ARE representable — see
   "interface-attributed shared-prototype capture" below. That filter covers
   methods only: accessors (``document.cookie``, ``AudioContext.sampleRate``) are
   hooked on their owner for every receiver, and those every element inherits
   (``PAGE_WIDE_ACCESSOR_OWNERS``) are surfaced as :class:`UntranslatedEntry`.

3. **Resolution failures** — a legacy ``object`` string that does not ``eval``
   to a live node (``undefined``/``null``/throws) is surfaced as an
   :class:`UntranslatedEntry` too.

4. **Unwrapped by design** — members the stealth default deliberately leaves
   unwrapped (``Navigator.sendBeacon``, ``STEALTH_UNWRAPPED_MEMBERS``) are left
   out of the translated entry and surfaced with the reason.

Instance-own members of a global object
----------------------------------------
A WebIDL ``[Global]`` object (``window``) installs its interface and included-
mixin members (``fetch``, ``atob``, ``setTimeout``, ``name``, ...) as OWN
properties of the INSTANCE, not on ``Window.prototype``. The constructor-prototype
leaf entry (``object: constructor.name``, depth 0) resolves to ``Window.prototype``
and so misses them, and the walker's prototype-chain descent never sees them (they
live ON the instance, below the chain). These are NOT absent: the sweep emits a
dedicated entry that resolves the INSTANCE directly (``object`` = the instance
global name, e.g. ``window``, which the stealth instrument resolves via
``context.wrappedJSObject[object]`` with no ``.prototype`` redirection) and hooks
the members at depth 0 — the same convention the bundled ``settings.ts`` default
uses for ``window.name``/``localStorage``. An entry naming a function
(``"window.fetch"``) is translated as a request for that member. Both methods and accessors are captured
this way, since a ``[Global]`` object is a singleton (no receiver ambiguity).

Interface-attributed shared-prototype capture
---------------------------------------------
Inherited members owned by a REAL global interface prototype (e.g.
``addEventListener`` on ``EventTarget.prototype``, reached via
``navigator.permissions`` / a DOM element / ``XMLHttpRequest`` / …) ARE
representable in the new stealth config. For each owner interface the sweep emits a SINGLE
shared-prototype stealth entry whose ``propertiesToInstrument`` lists every
inherited method of that owner (e.g. ``EventTarget`` →
``["addEventListener", "removeEventListener", "dispatchEvent", …]``), hooked once
each on the owner's prototype, carrying ``receiverInterfaces`` — the set of LEAF
interface names that reached it. One entry per owner (not per member), see
``_shared_prototype_entries``.
At call time the stealth instrument reads the receiver's
interface name (its ``constructor.name``, read through the Xray so a hostile page
cannot fool it; see ``Extension/src/stealth/instrument.ts``) and records the call
only when that interface is in ``receiverInterfaces``. The recorded ``symbol``
stays the static shared-prototype method (e.g. ``EventTarget.addEventListener``);
the concrete receiver interface is written to the dedicated ``receiver`` column
of the ``javascript`` table. This is a instrument-side filter — calls on
other interfaces are dropped before any record is emitted — and attribution is
interface-level (it does not distinguish two instances of the same interface),
which is exactly the granularity researchers filter by in post-processing.

Conversely, the swept (flat) stealth config is a strict
**superset** of the legacy recursive surface for object-VALUED properties:
legacy suppresses the plain ``get`` of an object-valued property while it
recurses into it, but the flat stealth entry — having no recursion to suppress —
logs that ``get``. See ``docs/developers/Stealth-Instrumentation.rst``.

CLI::

    python -m openwpm.utilities.js_settings_migrator LEGACY_CONFIG.json \\
        [--output STEALTH_CONFIG.json]

``LEGACY_CONFIG.json`` is a JSON file containing the legacy settings list exactly
as it would be assigned to ``browser_params.js_instrument_settings`` (the same
shorthand/collection forms ``clean_js_instrumentation_settings`` accepts). The
generated stealth list is printed to stdout (or written to ``--output``) and is
ready to assign to ``browser_params.stealth_js_instrument_settings``. The CLI
exits 1 only if something the legacy settings ask for by name is not translated
(``UntranslatedEntry.action_required``), and 2 if they are invalid.
"""

import argparse
import copy
import importlib.resources
import json
import logging
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import jsonschema
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from ..errors import ConfigError
from ..js_instrumentation import (
    STEALTH_UNWRAPPED_MEMBERS,
    clean_js_instrumentation_settings,
)
from .platform_utils import get_firefox_binary_path

logger = logging.getLogger("openwpm")

# ``constructor.name`` values that do NOT correspond to a global interface whose
# prototype the stealth instrument can hook. A node reaching one of these is a
# plain container the page built, not a DOM/Web interface, so there is no
# ``window[<name>].prototype`` carrying native accessors to redefine. These nodes
# are surfaced as untranslatable entries. (Legacy can still instrument them
# because it walks the live instance in the page compartment; stealth cannot,
# which is exactly the documented recursive ceiling.)
#
# ``Function`` is not listed: the walk never reaches a function as a node
# (``recordFunction`` in ``walker.js``).
UNTRANSLATABLE_CONSTRUCTORS = {"Object", "Array"}

# Builtins are just as page-wide when legacy recurses into an instance
# (``document.fonts.ready`` is a Promise). An entry naming the builtin itself is
# still translated.
JS_BUILTIN_CONSTRUCTORS = {
    "ArrayBuffer",
    "BigInt64Array",
    "BigUint64Array",
    "DataView",
    "Date",
    "Error",
    "Float16Array",
    "Float32Array",
    "Float64Array",
    "Int16Array",
    "Int32Array",
    "Int8Array",
    "Iterator",
    "Map",
    "Promise",
    "RegExp",
    "Set",
    "Uint16Array",
    "Uint32Array",
    "Uint8Array",
    "Uint8ClampedArray",
    "WeakMap",
    "WeakRef",
    "WeakSet",
}

# ``constructor.name`` values of the UNIVERSAL prototypes every object inherits
# from (``Object``/``Function``/``Array``.prototype). Members owned by these
# (``toString``, ``valueOf``, ``hasOwnProperty``, ``call``, ``bind``, …) are, by
# default, surfaced as :class:`UntranslatedEntry` rather than instrumented:
# hooking such a member fires on virtually every receiver page-wide for zero
# tracking signal. The opt-in ``capture_universal_prototype_members`` flag routes
# the METHOD members here into the interface-attributed shared-prototype path
# instead. These owners are matched by
# NAME, not object identity: the sweep walk straddles the sandbox/page
# Xray boundary, where the two realms' ``Object.prototype`` objects are distinct,
# so an identity check is unreliable (whereas ``window[owner].prototype`` — the
# real-interface test — resolves the page realm and so correctly identifies them).
#
# ``Function`` is listed: every function inherits call/apply/bind
# (``test_function_prototype_members_untranslated_by_default``).
UNIVERSAL_PROTOTYPE_CONSTRUCTORS = {"Object", "Function", "Array"}

# Owners whose accessors every DOM node or element inherits. Stealth cannot
# filter an accessor by receiver, so hooking ``Element.id`` for one interface
# would record it for every element of the page.
PAGE_WIDE_ACCESSOR_OWNERS = {"EventTarget", "Node", "Element", "HTMLElement"}


# ``UntranslatedEntry.category``, with what the summary says about it.
CATEGORIES = {
    "unresolved": "names no object in this Firefox",
    "preventSets": "stealth has no counterpart",
    "function": "function objects, whose members stealth cannot address",
    "absent": "missing from the object in this Firefox, so legacy records none either",
    "instance": "own members of an object that is not a global",
    "container": "plain JavaScript objects; reading them is recorded, their members are not",
    "unwrapped": "left unwrapped by design",
    "page-wide": (
        "accessors every node or element inherits, which stealth cannot record for "
        "one interface only; the bundled stealth default omits them too"
    ),
    "universal": "inherited by every JavaScript object",
    "constructor": "constructors, which stealth never wraps",
    "data": "constants and other plain values",
    "unforgeable": "not redefinable, so not recorded by legacy either",
    "renamed": "recorded, under another requested name",
    "over-capture": "recorded, for more interfaces than requested",
}
# Reported for information even when requested by name: nothing is lost.
_LOSSLESS_CATEGORIES = {"absent", "unforgeable", "renamed", "over-capture"}


@dataclass(frozen=True)
class UntranslatedEntry:
    """One legacy symbol path the swept stealth config does NOT cover.

    ``path`` is the legacy ``instrumentedName`` symbol path (e.g.
    ``window.navigator.languages`` for an untranslatable node, or
    ``window.navigator.permissions.toString`` for an inherited-chain member).
    ``reason`` explains, in source-grounded terms, why stealth cannot cover it.

    These are the second element of ``legacy_settings_to_stealth``'s return
    tuple. Every legacy member not representable in the swept stealth config is
    surfaced here — nothing is dropped silently.

    ``action_required`` is set when the legacy config asks for ``path`` by name
    and stealth will not record it, as opposed to a member legacy only reached
    by instrumenting a whole object.
    """

    path: str
    reason: str
    # A key of CATEGORIES.
    category: str = ""
    action_required: bool = False

    def __str__(self) -> str:
        return f"{self.path} — {self.reason}"


# The walker is a self-contained JavaScript program executed in a clean page via
# ``execute_script``. It mirrors the LEGACY descent in
# ``Extension/src/lib/js-instruments.ts``:
#
#   * ``getPropertyNames`` (lib/js-instruments.ts ~74-86): own + ENTIRE
#     prototype-chain property names. Used when ``propertiesToInstrument`` is
#     empty, matching ``instrumentObject`` (~668-674).
#   * ``isObject`` (lib/js-instruments.ts ~418-430): ``typeof object[prop] ===
#     "object"`` and not null, guarded against throwing getters.
#   * The recursion gate (lib/js-instruments.ts ~681-696), except that each
#     object is visited once (see ``walk``):
#     ``recursive && depth > 0 && isObject(object, prop) && prop !== "__proto__"``
#     recurses into ``object[prop]`` with ``depth - 1``, ``propertiesToInstrument
#     = []`` (→ all names), and ``instrumentedName = `${name}.${prop}` ``.
#   * The ``object`` STRING is resolved with ``eval`` (lib/js-instruments.ts
#     ~761), exactly as the legacy instrument does, so e.g. ``"window.navigator"``
#     and ``"window['CanvasRenderingContext2D'].prototype"`` resolve identically.
#
# For each REACHED node it records the symbol path (``instrumentedName``), the
# node's ``constructor && constructor.name`` (→ the stealth ``object``), and the
# instrumented property names at that node. A node is "reached" both at the top
# level (the resolved ``object``) and at every recursion step.
# Loaded from ``walker.js`` (shipped as package data) so the program is a real,
# lintable/highlightable JavaScript file rather than an inline Python string.
_WALKER_JS = (
    importlib.resources.files("openwpm.utilities")
    .joinpath("walker.js")
    .read_text(encoding="utf-8")
)


def _launch_browser(firefox_binary: Union[str, Path]) -> webdriver.Firefox:
    """Launch a lightweight headless Firefox for the walk.

    No extension is loaded — the walk only inspects the native object graph of a
    clean page, which is exactly the surface the legacy instrument descends at
    ``document_start``. Privileged parent-process access is requested
    the same way ``deploy_browsers`` does it: via geckodriver's
    ``--allow-system-access`` command-line flag. It must not be passed as
    Firefox's ``-remote-allow-system-access`` argument, because geckodriver
    0.37.1+ rejects that when it arrives through capabilities (a remote client
    granting itself system access would be a privilege escalation).

    Resolves geckodriver explicitly, the same way ``deploy_firefox`` does, so the
    two stay in sync (single source of truth).
    """
    options = Options()
    options.binary_location = str(firefox_binary)
    options.add_argument("--headless")
    # shutil.which returns None when geckodriver is absent, so the explicit guard
    # below fires with actionable guidance. subprocess.check_output("which …")
    # would instead raise an opaque CalledProcessError before the guard is reached.
    geckodriver_path = shutil.which("geckodriver")
    if not geckodriver_path:
        raise RuntimeError(
            "geckodriver not found on PATH; cannot launch Firefox for the walk"
        )
    return webdriver.Firefox(
        options=options,
        service=Service(
            executable_path=geckodriver_path,
            service_args=["--allow-system-access"],
        ),
    )


# Visited for the walk. It must be a secure context: ``about:blank`` is not, so
# members exposed only there (``navigator.mediaDevices``, ``storage``, ...) would
# be missing from the migrated settings.
_WALK_URL = "https://example.com/"

# Legacy logSettings fields the stealth schema does not have.
_LEGACY_ONLY_LOG_SETTINGS = ("preventSets", "recursive", "depth")


def _stealth_log_settings(log_settings: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in log_settings.items() if k not in _LEGACY_ONLY_LOG_SETTINGS}


# Why a member the walk marks ``unhookable`` (``walker.js``) is left out.
_UNHOOKABLE_REASONS = {
    "constructor": (
        "a constructor, which stealth never wraps: the page could no longer use it "
        "with `new` or compare it. To record what its objects do, request the "
        "interface by its bare name"
    ),
    "data": "a plain value; there is no method or accessor for stealth to hook",
    "unforgeable": (
        "not redefinable (non-configurable), so legacy could not record it either"
    ),
}


def _stealth_entry_from_node(
    node: Dict[str, Any], log_settings: Dict[str, Any]
) -> Dict[str, Any]:
    """Build one stealth entry from a reached legacy node.

    ``object`` is the node's ``constructor.name`` — the bare global name stealth
    resolves via ``context.wrappedJSObject[object]`` then ``.prototype`` (see
    ``getContextualPrototypeFromString`` in ``Extension/src/stealth/instrument.ts``
    and the "object naming convention" section in
    ``docs/developers/Stealth-Instrumentation.rst``). For a constructor that
    resolution lands directly on its ``.prototype`` (where the native accessors
    live), so the top-level ``depth`` is 0.

    ``logSettings`` is the legacy node's settings without the legacy-only fields
    and with ``propertiesToInstrument`` set to the explicit list of REQUESTED own
    names — the names legacy instruments at this node
    (``node["propertyNames"]``) intersected with the resolved prototype's own
    names (``node["stealthOwnNames"]``). Under stealth an empty
    ``propertiesToInstrument`` means "instrument EVERY own member of the resolved
    prototype", so a narrow legacy request (e.g. ``{"window.navigator":
    ["userAgent"]}``) must NOT be emitted as ``[]`` — that would silently widen
    it to all ~35 ``Navigator.prototype`` members. Emitting the explicit
    intersection keeps narrow requests narrow while preserving the
    instrument-everything case: when legacy reached this node via the "instrument
    every name" path, ``node["propertyNames"]`` is the full ``getPropertyNames``
    chain, so the intersection equals the ENTIRE leaf own set — every own member
    is still listed, just explicitly instead of via ``[]``.

    ``depth`` is kept at 0 deliberately. At depth 0 the stealth instrument covers
    only the resolved prototype's OWN names
    (``getPropertyNamesPerDepth(proto, 0)`` →
    ``Object.getOwnPropertyNames(proto)``), whereas legacy covers the entire
    prototype chain. Raising ``depth`` to cover the inherited members would
    instrument shared prototypes (``Object.prototype``, ``EventTarget.prototype``)
    under this one recursive path, mis-attributing methods that belong to every
    interface. Instead the inherited members are handled separately: those owned
    by a real global interface prototype become interface-attributed
    shared-prototype entries (``_shared_prototype_entries``), and those owned by a
    universal prototype are surfaced as untranslated (``_inherited_members_of_node``
    + the main loop).
    """
    flat_log_settings = _stealth_log_settings(log_settings)
    # Emit the EXPLICIT set of requested own names rather than [] (which stealth
    # reads as "instrument every own member of the resolved prototype"). The
    # requested own names are the names legacy instruments at this node
    # (node["propertyNames"]) intersected with the resolved prototype's own names
    # (node["stealthOwnNames"]) — narrow legacy requests stay narrow, while an
    # "instrument everything" node (whose propertyNames is the full chain) still
    # yields every own name. stealthOwnNames is None only when the constructor did
    # not resolve to a hookable prototype; such nodes are surfaced as
    # untranslatable by the caller and never reach here, but guard defensively.
    own_names = set(node.get("stealthOwnNames") or []) - set(node.get("unhookable", {}))
    requested_own = sorted(own_names.intersection(node.get("propertyNames", [])))
    flat_log_settings["propertiesToInstrument"] = requested_own
    flat_log_settings.setdefault("overwrittenProperties", [])
    return {
        "object": node["constructorName"],
        "instrumentedName": node["instrumentedName"],
        "depth": 0,
        "logSettings": flat_log_settings,
    }


def _drop_unwrapped_members(
    entry: Dict[str, Any], interface: str, path: str
) -> List[UntranslatedEntry]:
    """Remove the members stealth leaves unwrapped from ``entry`` and report
    them, so the translated config matches the stealth default."""
    requested = entry["logSettings"]["propertiesToInstrument"]
    dropped = []
    for (owner, member), reason in STEALTH_UNWRAPPED_MEMBERS.items():
        if owner == interface and member in requested:
            requested.remove(member)
            dropped.append(
                UntranslatedEntry(
                    path=f"{path}.{member}",
                    category="unwrapped",
                    reason=(
                        f"left unwrapped under stealth: {reason}; to wrap it "
                        "anyway, list it in a custom "
                        "stealth_js_instrument_settings surface and accept the "
                        "loss"
                    ),
                )
            )
    return dropped


def _instance_own_entry(
    node: Dict[str, Any],
    object_name: str,
    members: List[str],
    log_settings: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a stealth entry that hooks INSTANCE-OWN members of a global object.

    A WebIDL ``[Global]`` object (``window``) carries its interface and included-
    mixin members (``fetch``, ``atob``, ``setTimeout``, ``name``, ...) as OWN
    properties of the INSTANCE, not on ``Window.prototype``. The constructor-
    prototype leaf entry (``object: constructor.name``, depth 0) resolves to
    ``Window.prototype`` and so misses them, and the prototype-chain walk in the
    walker never sees them (they live ON the instance, below the chain). This entry
    instead resolves the INSTANCE directly: ``object`` is the instance global name
    (``window``), which the stealth instrument resolves via
    ``context.wrappedJSObject[object]`` with NO ``.prototype`` redirection (see
    ``getPageObjectInContext`` in ``Extension/src/stealth/instrument.ts``), and it
    instruments the members as own properties of that instance at depth 0. This is
    exactly the convention the bundled default uses for its ``{object: "window",
    depth: 0}`` ``name``/``localStorage``/``sessionStorage`` entry (see
    ``Extension/src/stealth/settings.ts``).

    Both methods AND accessors are captured here — unlike inherited members on a
    SHARED prototype, a ``[Global]`` object is a singleton, so hooking the
    instance's own accessor needs no receiver-interface filtering.
    """
    ls = _stealth_log_settings(log_settings)
    ls["propertiesToInstrument"] = sorted(members)
    # nonExistingPropertiesToInstrument belongs to the constructor-prototype leaf
    # entry (which synthesizes those decoy accessors on the prototype); do not
    # re-synthesize them on the instance object here.
    ls["nonExistingPropertiesToInstrument"] = []
    ls.setdefault("overwrittenProperties", [])
    return {
        "object": object_name,
        "instrumentedName": node["instrumentedName"],
        "depth": 0,
        "logSettings": ls,
    }


def legacy_settings_to_stealth(
    legacy_settings: List[Any],
    firefox_binary: Optional[Union[str, Path]] = None,
    capture_universal_prototype_members: bool = False,
) -> Tuple[List[Dict[str, Any]], List[UntranslatedEntry]]:
    """Expand a legacy ``js_instrument_settings`` list into a flat stealth list.

    Parameters
    ----------
    legacy_settings:
        The legacy settings list, in any of the shorthand/collection forms
        ``clean_js_instrumentation_settings`` accepts (strings, collections,
        ``{object: {...logSettings...}}`` dicts, including ``recursive: true``).
    firefox_binary:
        Path to the Firefox binary to drive the walk. Defaults to
        ``get_firefox_binary_path()`` (``FIREFOX_BINARY`` env var or the bundled
        ``firefox-bin``).
    capture_universal_prototype_members:
        Opt-in flag, **OFF by default**. When ``False`` (the default), inherited
        METHODS owned by a universal prototype (``Object.prototype``,
        ``Function.prototype``, ``Array.prototype`` — ``toString``, ``valueOf``,
        ``hasOwnProperty``, …) are surfaced as :class:`UntranslatedEntry` and NOT
        instrumented. When ``True``, those universal methods are instead captured
        via the same interface-attributed shared-prototype mechanism used for real
        interfaces: a single ``{object: "Object"/"Function"/"Array", …}`` entry is
        emitted carrying ``receiverInterfaces`` covering every leaf interface that
        reached the member.

        .. warning::
           This instruments BASE-PROTOTYPE methods such as
           ``Object.prototype.toString``. Because virtually every object on a page
           inherits from these prototypes, the wrapper fires on EVERY object's
           ``toString()`` / ``valueOf()`` / … call across the whole page — you are
           wrapping every ``toString``. That is a very high-overhead, very-high-
           volume capture for essentially zero tracking signal, and it is rarely
           what you want. Enable it ONLY when you specifically need strict parity
           with legacy ``recursive`` instrumentation (which walked the full
           prototype chain and so did hook these). Non-method universal members
           (accessors) stay :class:`UntranslatedEntry` regardless of this flag,
           because the receiver-interface filter only applies to methods at call
           time.

    Returns
    -------
    (stealth_settings, untranslated):
        ``stealth_settings`` is the flat, non-recursive list ready for
        ``browser_params.stealth_js_instrument_settings``. It includes
        interface-attributed shared-prototype entries (see the module docstring):
        inherited members owned by a real global interface prototype (e.g.
        ``EventTarget.prototype.addEventListener``) become a single entry carrying
        ``receiverInterfaces``. ``untranslated`` is the second element: the legacy
        members NOT representable in the stealth config, each surfaced as an
        :class:`UntranslatedEntry` with a source-grounded reason — so nothing is
        dropped silently. The four untranslatable classes (see the module
        docstring) are:

        * **untranslatable node** — ``constructor.name`` is ``Object``/``Array``/
          falsy, so the whole node has no global interface prototype to hook;
        * **universal-prototype inherited member** — an inherited member owned by
          ``Object``/``Function``/``Array`` ``.prototype`` (``toString``,
          ``valueOf``, …); by default left uninstrumented because hooking it would
          fire on virtually every receiver. Pass
          ``capture_universal_prototype_members=True`` to instead capture the
          METHOD members here via a shared-prototype entry (accessors stay
          untranslated) — see that parameter's warning;
        * **resolution failure** — the legacy ``object`` string did not ``eval``
          to a live node;
        * **unwrapped by design** — a member stealth leaves unwrapped
          (``STEALTH_UNWRAPPED_MEMBERS``).
    """
    if firefox_binary is None:
        firefox_binary = get_firefox_binary_path()

    # Step A: expand shorthand/collections to full legacy entries
    # {object, instrumentedName, logSettings}.
    cleaned = clean_js_instrumentation_settings(legacy_settings)

    # Map instrumentedName -> the legacy logSettings of the TOP-LEVEL entry that
    # reached it, so non-recursively-reached children inherit their parent's flags
    # (logCallStack, logFunctionsAsStrings, ...). The walker keys nodes by
    # instrumentedName; a child's path is prefixed by its root's instrumentedName.
    cleaned_by_name = {entry["instrumentedName"]: entry for entry in cleaned}

    # Step B/C: drive a clean Firefox and replay the legacy descent.
    driver = _launch_browser(firefox_binary)
    try:
        driver.get(_WALK_URL)
        raw = driver.execute_script(_WALKER_JS, cleaned)
    finally:
        driver.quit()

    result = json.loads(raw)

    # Step D/E: assemble stealth entries; collect untranslated members.
    stealth_settings: List[Dict[str, Any]] = []
    untranslated: List[UntranslatedEntry] = []

    # Resolution failures: a legacy object string that did not eval to a live
    # node.
    for err in result["errors"]:
        untranslated.append(
            UntranslatedEntry(
                path=err["object"],
                category="unresolved",
                reason=(
                    "could not be resolved (eval of the legacy object string "
                    f"failed: {err['error']}); not instrumented under stealth. "
                    "Remove the entry if this Firefox lacks the interface; an "
                    'object or function of the window is written "window.<name>"'
                ),
            )
        )

    # ``preventSets`` never protects a stealth wrapper: a page reaches a native
    # only through the forwarder, so replacing a member hides no call.
    for entry in cleaned:
        if entry["logSettings"].get("preventSets"):
            untranslated.append(
                UntranslatedEntry(
                    path=f"{entry['instrumentedName']} (preventSets)",
                    category="preventSets",
                    reason=(
                        "dropped: under stealth it would only discard the page's "
                        "own sets, which the page can observe. Remove it from the "
                        "legacy settings to accept that sets take effect"
                    ),
                )
            )

    for function in result.get("functions", []):
        untranslated.extend(_untranslated_function(function))

    # Interface-attributed shared-prototype capture (B′). An inherited member
    # reached from a REAL-interface shared prototype (e.g.
    # ``EventTarget.prototype.addEventListener``) is instrumented ONCE on that
    # shared prototype, recording the call only when its receiver interface is one
    # of the leaf interfaces that reached it. Aggregate, across all reached nodes,
    # per (owner interface, member): the set of leaf interfaces whose receivers
    # should be recorded. ``shared[(owner, member)]`` → set of leaf interface
    # names → becomes ``receiverInterfaces`` on the emitted shared-prototype
    # entry.
    shared: Dict[Tuple[str, str], "set[str]"] = {}
    # Preserve a stable order of (owner, member) first-seen for deterministic
    # output independent of dict iteration.
    shared_order: List[Tuple[str, str]] = []
    # (owner, member) -> (legacy path, legacy logSettings) of each node
    # inheriting the accessor.
    accessors: Dict[Tuple[str, str], List[Tuple[str, Dict[str, Any]]]] = {}

    for node in result["reached"]:
        name = node["instrumentedName"]
        ctor = node["constructorName"]
        if name not in cleaned_by_name and ctor in JS_BUILTIN_CONSTRUCTORS:
            untranslated.append(
                UntranslatedEntry(
                    path=name,
                    category="container",
                    reason=(
                        f"a {ctor} reached by recursion; stealth can only hook "
                        f"{ctor}.prototype, which would record every {ctor} on "
                        "the page"
                    ),
                )
            )
            continue
        if ctor == "Object" and node.get("instanceObjectName"):
            # A namespace (``window.console``): its own members are hooked on it.
            node = {**node, "stealthOwnNames": []}
        elif not ctor or ctor in UNTRANSLATABLE_CONSTRUCTORS:
            # The whole node has no global interface prototype to hook.
            untranslated.append(
                UntranslatedEntry(
                    path=name,
                    category="container",
                    reason=(
                        f"constructor is {ctor!r} (Object/Array/unknown); no "
                        "global interface prototype for stealth to hook, so the "
                        "node cannot be expressed as a stealth entry"
                    ),
                )
            )
            continue
        if node["stealthOwnNames"] is None:
            untranslated.append(
                UntranslatedEntry(
                    path=name,
                    category="container",
                    reason=(
                        f"no global exposes its interface {ctor!r}, so stealth "
                        "cannot resolve it"
                    ),
                )
            )
            continue
        unhookable = node.get("unhookable", {})
        for member in node["propertyNames"]:
            if member in unhookable:
                untranslated.append(
                    UntranslatedEntry(
                        path=f"{name}.{member}",
                        category=unhookable[member],
                        reason=_UNHOOKABLE_REASONS[unhookable[member]],
                    )
                )
        # Inherit the logSettings of the root entry whose path is the prefix of
        # this node's path (the longest matching root). The walker prefixes child
        # paths with the root's instrumentedName.
        root = cleaned_by_name.get(node.get("settingsName", name))
        if root is None:
            root = _root_for(name, cleaned_by_name)
        log_settings = root["logSettings"] if root else {}
        leaf_entry = _stealth_entry_from_node(node, log_settings)
        if ctor == "Object":
            leaf_entry["object"] = node["instanceObjectName"]
        untranslated.extend(_drop_unwrapped_members(leaf_entry, ctor, name))
        # May be left with no own member (a narrow request naming only inherited
        # or absent members); _drop_duplicate_members keeps it from widening.
        stealth_settings.append(leaf_entry)

        # Inherited-chain members: legacy instruments node.propertyNames (own +
        # the ENTIRE prototype chain, getPropertyNames); the emitted leaf stealth
        # entry (depth 0) covers only node.stealthOwnNames (the resolved
        # prototype's OWN names). The DIFFERENCE is the inherited members legacy
        # covers but stealth's leaf entry does not. We split them:
        #   * a METHOD owned by a REAL global interface prototype →
        #     interface-attributed shared-prototype capture: aggregate
        #     (owner, member) → leaf ctor, emitted as a shared-prototype entry
        #     with receiverInterfaces (filtered+attributed at call time).
        #   * an INSTANCE-OWN member (owner=None because it is an own property of
        #     the instance, not on the prototype chain — e.g. the WebIDL [Global]
        #     members window.fetch/atob/setTimeout) → captured via a dedicated
        #     instance-resolved entry (object=instance_object_name, depth 0), the
        #     same way the bundled default hooks window.name/localStorage.
        #   * an ACCESSOR owned by a real interface prototype → hooked on its owner
        #     for every receiver, except on PAGE_WIDE_ACCESSOR_OWNERS.
        #   * everything else (members owned by a UNIVERSAL prototype, constants,
        #     members genuinely absent from the object) → surfaced as untranslated.
        #
        # Non-existing properties (nonExistingPropertiesToInstrument) are absent
        # from the live prototype chain BY DESIGN, so the walk reports owner=None
        # for them. But they are NOT a coverage gap: the emitted leaf entry carries
        # the same nonExistingPropertiesToInstrument, and the stealth instrument
        # synthesizes a native-looking accessor for each (proven by
        # test_non_existing_property_captured_and_native). Surfacing them as
        # untranslated would double-classify a captured member as uncovered and so
        # lie in the honesty report — exclude them from the absent-member branch.
        #
        # Scope the suppression to the non-existing set THIS node's own leaf entry
        # will synthesize (leaf_entry's nonExistingPropertiesToInstrument), NOT a
        # raw root-level set. Both currently coincide, but reading the per-node leaf
        # entry keeps the suppression node-local: a genuinely-absent inherited
        # member of one node can never be silently swallowed by a non-existing name
        # that belongs only to a different (e.g. parent/sibling) node's entry.
        non_existing_props = set(
            leaf_entry["logSettings"].get("nonExistingPropertiesToInstrument", [])
        )
        # Instance-own members: OWN properties of the reached INSTANCE object that
        # are absent from the resolved interface prototype (the canonical case is a
        # WebIDL [Global] member like window.fetch). They are collected here and
        # emitted as a single instance-resolved entry after the loop, rather than
        # being misclassified as absent. ``instance_object_name`` is the global name
        # the stealth instrument resolves the instance by (set only for a top-level
        # node whose legacy object string resolves straight to the instance); when
        # it is None the members fall through to the honest absent-member branch.
        instance_own_names = set(node.get("instanceOwnNames") or [])
        instance_object_name = node.get("instanceObjectName")
        instance_captured: List[str] = []
        receivers = node.get("receivers", [ctor])
        for (
            member,
            owner,
            real_interface,
            is_function,
            is_accessor,
        ) in _inherited_members_of_node(node):
            if member in unhookable:
                continue
            is_universal = owner in UNIVERSAL_PROTOTYPE_CONSTRUCTORS
            if owner is None and member in non_existing_props:
                # Intentionally instrumented as a non-existing property despite
                # being absent from the live chain; the leaf entry captures it.
                continue
            if is_function and real_interface and owner and not is_universal:
                # Real global-interface method (e.g. EventTarget.addEventListener)
                # → interface-attributed shared-prototype capture, in BOTH flag
                # states. A method owned by a UNIVERSAL prototype
                # (Object/Function/Array.prototype) is excluded here by ``not
                # is_universal`` — all three universal constructors fall through to
                # the flag-gated branch below, so Function.prototype methods
                # (``call``/``apply``/``bind``) are governed by
                # capture_universal_prototype_members exactly like Object/Array
                # rather than being silently captured regardless of the flag.
                key = (owner, member)
                if key not in shared:
                    shared[key] = set()
                    shared_order.append(key)
                shared[key].update(receivers)
            elif (
                capture_universal_prototype_members
                and is_universal
                and is_function
                and real_interface
                and owner
            ):
                # Opt-in (OFF by default): route a METHOD owned by a universal
                # prototype (Object/Function/Array.prototype — toString, valueOf,
                # hasOwnProperty, …) into the SAME interface-attributed
                # shared-prototype capture path used for real interfaces. The
                # member is hooked ONCE on the universal prototype (object=owner,
                # which the stealth instrument resolves via
                # ``wrappedJSObject["Object"|"Function"|"Array"].prototype``) and,
                # at call time, the receiver-interface filter records only the leaf
                # interfaces that reached it. This restores strict legacy-recursive
                # parity for universal methods at the cost of wrapping a base
                # prototype method that fires on virtually every receiver page-wide
                # (see the warning on ``capture_universal_prototype_members``).
                # ``real_interface`` is required so we only attempt this for a
                # universal owner whose prototype the stealth instrument can
                # actually resolve (``window[owner].prototype`` matched in the
                # walk); for a universal owner the bare global name IS the hookable
                # prototype, so all three (Object/Function/Array) route here.
                # Non-method universal members (accessors) cannot be filtered by
                # receiver at call time and stay untranslated regardless of the
                # flag.
                key = (owner, member)
                if key not in shared:
                    shared[key] = set()
                    shared_order.append(key)
                shared[key].update(receivers)
            elif real_interface and owner and not is_universal:
                if not is_accessor:
                    category = "data"
                    reason = (
                        f"constant of {owner!r}.prototype; there is no method or "
                        "accessor for stealth to hook, and its value never changes"
                    )
                elif owner in PAGE_WIDE_ACCESSOR_OWNERS:
                    category = "page-wide"
                    reason = (
                        f"inherited (non-method) member of {owner!r}.prototype, "
                        "shared by every element or node; stealth filters by "
                        "receiver at call time, so methods only, and would record "
                        f"{member!r} for all of them. To accept that, add an entry "
                        f"with object {owner!r} and propertiesToInstrument "
                        f"[{member!r}] to the stealth settings and filter the "
                        f"receiver column by {ctor!r}"
                    )
                else:
                    accessors.setdefault((owner, member), []).append(
                        (name, log_settings)
                    )
                    continue
                untranslated.append(
                    UntranslatedEntry(
                        path=f"{name}.{member}",
                        category=category,
                        reason=reason,
                    )
                )
            elif (
                owner is None and instance_object_name and member in instance_own_names
            ):
                # Instance-own member: an OWN property of the reached INSTANCE
                # object (owner is None because it is not on the prototype chain
                # the walk inspects) that the resolved constructor-prototype leaf
                # entry misses. The canonical case is a WebIDL [Global] member —
                # window.fetch / atob / setTimeout / ... — which Firefox installs
                # as an own property of the window INSTANCE, not on
                # Window.prototype. It is NOT absent: the stealth instrument can
                # hook it directly by resolving the instance global
                # (object=instance_object_name, depth 0), exactly as the bundled
                # default does for window.name/localStorage. Collect it for a
                # single instance-resolved entry emitted after the loop.
                instance_captured.append(member)
            elif owner is None and member in instance_own_names:
                untranslated.append(
                    UntranslatedEntry(
                        path=f"{name}.{member}",
                        category="instance",
                        reason=(
                            "belongs to this one object, not to its interface, and "
                            "stealth resolves no object but globals"
                        ),
                    )
                )
            elif owner is None:
                # The member was requested by legacy but could not be located on
                # the object's live prototype chain (no owning prototype found in
                # the walk) and is not an instance-own member of a resolvable
                # global (handled above). It is genuinely absent from the live
                # object — not an inherited member of any prototype — so stealth
                # has nothing to hook for it.
                untranslated.append(
                    UntranslatedEntry(
                        path=f"{name}.{member}",
                        category="absent",
                        reason=(
                            "not present on the live object's prototype chain "
                            "(no owning prototype found in the walk); the member "
                            "is absent from the object, so stealth has nothing to "
                            "instrument"
                        ),
                    )
                )
            else:
                untranslated.append(
                    UntranslatedEntry(
                        path=f"{name}.{member}",
                        category="universal",
                        reason=(
                            f"inherited from {owner!r} (a universal/unknown "
                            f"prototype, not a hookable global interface); not "
                            "instrumented (instrumenting a universal-prototype "
                            "member would fire on virtually every receiver)"
                        ),
                    )
                )

        # Emit ONE instance-resolved entry covering every instance-own member of
        # this node (e.g. window.fetch/atob/setTimeout), resolved via the instance
        # global rather than the constructor prototype. instance_captured is only
        # non-empty when instance_object_name is set.
        if instance_captured:
            stealth_settings.append(
                _instance_own_entry(
                    node,
                    instance_object_name,
                    instance_captured,
                    log_settings,
                )
            )

    # Emit one shared-prototype entry per (owner interface, member), instrumenting
    # the member once on the owner's prototype and filtering+attributing by
    # receiver interface at call time. receiverInterfaces is the sorted set of leaf
    # interfaces that reached this member, so the instrument's filter records a
    # call only when invoked on one of them, under the static symbol
    # "<owner>.<member>" with the receiver interface in the dedicated receiver
    # column.
    stealth_settings.extend(
        _shared_prototype_entries(
            shared, shared_order, cleaned_by_name, result, untranslated
        )
    )
    stealth_settings.extend(_inherited_accessor_entries(accessors))
    stealth_settings = _drop_duplicate_members(stealth_settings, untranslated)
    for alias in result.get("aliases", []):
        untranslated.append(
            UntranslatedEntry(
                path=alias["path"],
                category="renamed",
                reason=(
                    f"the same object as {alias['sameAs']}, or another of the same "
                    "interface; stealth hooks an interface once, so it is recorded "
                    f"as {alias['sameAs']}"
                ),
            )
        )

    untranslated = _mark_action_required(untranslated, cleaned)
    if untranslated:
        logger.log(
            (
                logging.WARNING
                if any(u.action_required for u in untranslated)
                else logging.INFO
            ),
            "%s",
            summarize_untranslated(untranslated),
        )

    return stealth_settings, untranslated


def _mark_action_required(
    untranslated: List[UntranslatedEntry], cleaned: List[Dict[str, Any]]
) -> List[UntranslatedEntry]:
    requested = set()
    for entry in cleaned:
        name = entry["instrumentedName"]
        requested.add(name)
        for member in entry["logSettings"]["propertiesToInstrument"] or []:
            requested.add(f"{name}.{member}")
    return [
        replace(
            u,
            action_required=u.category in ("unresolved", "preventSets")
            or (u.path in requested and u.category not in _LOSSLESS_CATEGORIES),
        )
        for u in untranslated
    ]


def summarize_untranslated(untranslated: List[UntranslatedEntry]) -> str:
    """What needs action in full, everything else counted by category."""
    lines = []
    required = [u for u in untranslated if u.action_required]
    if required:
        lines.append(
            f"{len(required)} item(s) the legacy settings ask for are NOT in the "
            "stealth settings:"
        )
        by_reason: Dict[str, List[str]] = {}
        for u in required:
            by_reason.setdefault(u.reason, []).append(u.path)
        lines += [
            f"  - {', '.join(paths)} — {reason}" for reason, paths in by_reason.items()
        ]
    by_category: Dict[str, List[str]] = {}
    for u in untranslated:
        if not u.action_required:
            by_category.setdefault(u.category, []).append(u.path)
    if by_category:
        lines.append(
            "Differences that need no action, in members reached by instrumenting "
            "whole objects or recorded another way:"
        )
        for category, paths in sorted(by_category.items(), key=lambda c: -len(c[1])):
            # Only names the settings spell out can be absent: show any typo.
            names = ", ".join(paths) if category == "absent" else f"e.g. {paths[0]}"
            lines.append(
                f"  - {len(paths)} {category}: {CATEGORIES[category]} ({names})"
            )
    return "\n".join(lines)


def _untranslated_function(function: Dict[str, Any]) -> List[UntranslatedEntry]:
    """What a legacy entry naming a function loses.

    Legacy instruments the members of the function object (``call``, ``name``,
    statics); stealth resolves only a constructor's prototype, never a function.
    """
    path = function["path"]
    if function["isConstructor"]:
        hint = f"to record what its objects do, request {function['name']!r}"
    else:
        hint = "to record calls of the function itself, request it without members"
    if function["requested"]:
        return [
            UntranslatedEntry(
                path=f"{path}.{member}",
                category="function",
                reason=(
                    f"{path} is a function, and stealth cannot hook the members of "
                    f"a function object; {hint}"
                ),
            )
            for member in function["requested"]
        ]
    if function["isRequested"]:
        return []
    if function["isConstructor"]:
        reason = f"is a constructor, which stealth cannot wrap; {hint}"
    else:
        reason = "is a function that stealth cannot address as a member of an object"
    return [UntranslatedEntry(path=path, reason=reason, category="function")]


def _inherited_members_of_node(
    node: Dict[str, Any],
) -> List[Tuple[str, Optional[str], bool, bool, bool]]:
    """The inherited-chain members legacy instruments at a translatable node.

    Legacy covers ``node["propertyNames"]`` (own + entire prototype chain, via
    ``getPropertyNames``). The emitted leaf stealth entry (``depth: 0``) covers
    only ``node["stealthOwnNames"]`` (``Object.getOwnPropertyNames`` of the leaf
    interface's ``.prototype``). Every legacy-covered name NOT in that own set is
    an inherited member the leaf entry misses.

    For each such member, return ``(member, owner, real_interface, is_function,
    is_accessor)`` where ``owner`` is the ``constructor.name`` of the prototype that owns it
    (from the walker's live ``inheritedOwners`` map), ``real_interface`` is
    ``True`` iff that prototype is a hookable global interface prototype
    (``EventTarget`` etc., resolved via ``window[owner].prototype``), and
    ``is_function`` is ``True`` iff the member is a plain method (data property
    holding a function) — only methods are interface-attributable, since the
    receiver filter runs at call time. Members whose owner could not be located on
    the live chain are returned with ``(member, None, False, False, False)`` so the
    caller surfaces them as untranslated.

    Whether an owner is a UNIVERSAL prototype (``Object``/``Function``/``Array``
    ``.prototype``) is decided by the caller from ``owner`` against
    ``UNIVERSAL_PROTOTYPE_CONSTRUCTORS`` — not by object identity in the walk: the
    walk runs across the sandbox/page Xray boundary, where the page's
    ``Object.prototype`` and the content script's ``Object.prototype`` are
    DISTINCT objects, so an identity check is unreliable. ``window[owner].prototype
    === proto`` (the ``real_interface`` test) DOES hold for the universal owners
    because ``window`` resolves the page realm, which is exactly why
    ``{object: "Object"}`` resolves to the right prototype at instrument time.
    """
    own = node.get("stealthOwnNames")
    if own is None:
        # The constructor did not resolve to a hookable prototype in the walk
        # environment; the node-level untranslatable entry (handled by the
        # caller) already records that the whole node is uncovered.
        return []
    own_set = set(own)
    # owner/real_interface/is_function per inherited member, from the live walk.
    owners_by_member: Dict[str, Tuple[Optional[str], bool, bool, bool]] = {
        o["member"]: (
            o.get("owner"),
            bool(o.get("realInterface")),
            bool(o.get("isFunction")),
            bool(o.get("isAccessor")),
        )
        for o in node.get("inheritedOwners", [])
    }
    out: List[Tuple[str, Optional[str], bool, bool, bool]] = []
    for prop in node["propertyNames"]:
        if prop in own_set:
            continue
        owned_by = owners_by_member.get(prop, (None, False, False, False))
        out.append((prop, *owned_by))
    return out


def _inherited_accessor_entries(
    accessors: Dict[Tuple[str, str], List[Tuple[str, Dict[str, Any]]]],
) -> List[Dict[str, Any]]:
    """Hook each inherited accessor on its owner, for every receiver.

    One that a single instance path reaches keeps that path as its symbol
    (``window.document.cookie``, as in the bundled default); any other is named
    after its owner, for ``db_utils.legacy_symbol`` to map by receiver.
    """
    flag_names = ("logCallStack", "logFunctionsAsStrings", "logFunctionGets")
    groups: Dict[Tuple[str, str, Tuple[bool, ...]], List[str]] = {}
    for (owner, member), uses in accessors.items():
        paths = {path for path, _ in uses}
        is_instance_path = len(paths) == 1 and uses[0][0].startswith("window")
        label = uses[0][0] if is_instance_path else owner
        flags = tuple(any(ls.get(f) for _, ls in uses) for f in flag_names)
        groups.setdefault((owner, label, flags), []).append(member)
    return [
        {
            "object": owner,
            "instrumentedName": label,
            "depth": 0,
            "logSettings": {
                "propertiesToInstrument": sorted(members),
                "nonExistingPropertiesToInstrument": [],
                "excludedProperties": [],
                "overwrittenProperties": [],
                **dict(zip(flag_names, flags)),
            },
        }
        for (owner, label, flags), members in groups.items()
    ]


def _shared_prototype_entries(
    shared: Dict[Tuple[str, str], "set[str]"],
    shared_order: List[Tuple[str, str]],
    cleaned_by_name: Dict[str, Dict[str, Any]],
    walk_result: Dict[str, Any],
    untranslated: List[UntranslatedEntry],
) -> List[Dict[str, Any]]:
    """Build the interface-attributed shared-prototype stealth entries.

    ``shared`` maps ``(owner_interface, member)`` to the set of LEAF interface
    names whose receivers should be recorded for that member. All members owned by
    one prototype are emitted as a SINGLE entry per owner:

        {object: owner, instrumentedName: owner, depth: 0,
         logSettings: {propertiesToInstrument: [member1, member2, ...],
                       receiverInterfaces: [sorted leaf interfaces], ...}}

    The stealth instrument wraps each member of a prototype once, under the first
    entry that lists it (``claimProperty`` in
    ``Extension/src/stealth/instrument.ts``), so per-member entries would also
    work; one entry per owner keeps the generated config compact.

    The stealth instrument hooks each ``owner.prototype.member`` once and, at call
    time, records the call only when the receiver's interface is in
    ``receiverInterfaces``, under the static symbol ``<owner>.<member>`` with the
    concrete receiver interface in the dedicated ``receiver`` column (see
    ``Extension/src/stealth/instrument.ts``). Attribution is interface-level, not
    instance-level, by design.

    ``receiverInterfaces`` is carried at the ENTRY (owner) level, so it applies to
    every member of that owner. When a config requests the FULL inherited set of a
    prototype (the ``propertiesToInstrument: []`` / recursive case), prototype
    inheritance is all-or-nothing — any leaf inheriting ``owner.prototype``
    inherits ALL its members — so every member is reached by the same leaf set and
    the per-owner ``receiverInterfaces`` is exact.

    A NARROW legacy config, however, records only the members it explicitly
    requested (``_inherited_members_of_node`` iterates the requested
    ``propertyNames``, not the owner's full member set). Two leaves that share one
    prototype can therefore request DISJOINT members — e.g.
    ``[{"window.document": ["addEventListener"]}, {"window.document.body":
    ["dispatchEvent"]}]`` yields ``(EventTarget, addEventListener) -> {HTMLDocument}``
    and ``(EventTarget, dispatchEvent) -> {HTMLBodyElement}``. The members'
    leaf-sets legitimately differ, so a single per-owner entry cannot filter each
    member by its own reaching interface (the stealth instrument applies
    ``receiverInterfaces`` to the whole entry). The consolidation therefore
    UNIONS the members' leaf-sets into one
    ``receiverInterfaces`` so nothing requested is dropped, and — when the per-member
    sets differ — records an honest UntranslatedEntry note for the resulting
    interface-level OVER-capture (e.g. ``addEventListener`` will now also be recorded on
    ``HTMLBodyElement``). This is the same superset-not-subset direction the module
    already takes for object-valued gets, and keeps the contract "nothing is
    dropped silently" intact instead of crashing a legitimate narrow config.

    ``logSettings`` flags (logCallStack, logFunctionsAsStrings, …) are inherited
    from the legacy root entry that reached the member, so per-study flags carry
    over. When several roots reach the same shared member their flags are OR-ed
    conservatively (a member is recorded with a stack if ANY reaching root asked
    for one).
    """
    # Map each leaf interface back to a reaching root's logSettings so the shared
    # entry inherits sensible flags. Build leaf-interface → list of roots.
    leaf_to_roots: Dict[str, List[Dict[str, Any]]] = {}
    for node in walk_result["reached"]:
        ctor = node.get("constructorName")
        if not ctor:
            continue
        name = node["instrumentedName"]
        root = cleaned_by_name.get(node.get("settingsName", name)) or _root_for(
            name, cleaned_by_name
        )
        if root is None:
            continue
        leaf_to_roots.setdefault(ctor, []).append(root)

    # Group members by owner, preserving first-seen order for both owners and the
    # members within each owner, so the consolidated output is deterministic.
    owner_order: List[str] = []
    members_by_owner: Dict[str, List[str]] = {}
    for owner, member in shared_order:
        if owner not in members_by_owner:
            members_by_owner[owner] = []
            owner_order.append(owner)
        members_by_owner[owner].append(member)

    entries: List[Dict[str, Any]] = []
    for owner in owner_order:
        members = members_by_owner[owner]

        # receiverInterfaces is carried once per ENTRY (owner). For a full-chain
        # request every member shares one leaf-set (prototype inheritance is
        # all-or-nothing). A NARROW request can give members DISJOINT leaf-sets,
        # which a single per-owner entry cannot filter per-member — so union the
        # sets (capture everything requested, never crash) and, when they differ,
        # record an honest UntranslatedEntry note for the interface-level over-capture.
        leaf_sets = {member: shared[(owner, member)] for member in members}
        distinct = {frozenset(s) for s in leaf_sets.values()}
        union: "set[str]" = set()
        for s in leaf_sets.values():
            union |= s
        leaves = sorted(union)
        if len(distinct) != 1:
            detail = ", ".join(f"{m}->{sorted(leaf_sets[m])}" for m in members)
            untranslated.append(
                UntranslatedEntry(
                    path=f"{owner}.<shared-prototype>",
                    category="over-capture",
                    reason=(
                        "Your legacy config asked to instrument different members "
                        f"on objects that share the {owner} prototype ({detail}). "
                        "The stealth instrument can't instrument them separately, "
                        f"so it instruments all of them together ({leaves}). Every "
                        "member you asked for is still captured — but some calls "
                        "may also be recorded under an interface that only another "
                        "member needed (over-capture). To recover exactly the "
                        "members you requested, filter the results by (symbol, "
                        "receiver) in post-processing."
                    ),
                )
            )
        # OR the boolean flags across every root that reached any of these leaves.
        log_call_stack = False
        log_functions_as_strings = False
        for leaf in leaves:
            for root in leaf_to_roots.get(leaf, []):
                ls = root.get("logSettings", {})
                log_call_stack = log_call_stack or bool(ls.get("logCallStack"))
                log_functions_as_strings = log_functions_as_strings or bool(
                    ls.get("logFunctionsAsStrings")
                )
        entries.append(
            {
                "object": owner,
                "instrumentedName": owner,
                "depth": 0,
                "logSettings": {
                    "propertiesToInstrument": list(members),
                    "nonExistingPropertiesToInstrument": [],
                    "excludedProperties": [],
                    "overwrittenProperties": [],
                    "logCallStack": log_call_stack,
                    "logFunctionsAsStrings": log_functions_as_strings,
                    "logFunctionGets": False,
                    "receiverInterfaces": leaves,
                },
            }
        )
    return entries


def _root_for(
    name: str, cleaned_by_name: Dict[str, Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Find the root legacy entry whose instrumentedName prefixes ``name``.

    A child reached by recursion has path ``<root>.<prop>[.<prop>...]``; the
    longest matching root supplies the inherited logSettings.
    """
    best: Optional[Dict[str, Any]] = None
    best_len = -1
    for root_name, entry in cleaned_by_name.items():
        if (name == root_name or name.startswith(root_name + ".")) and len(
            root_name
        ) > best_len:
            best = entry
            best_len = len(root_name)
    return best


def _drop_duplicate_members(
    stealth_settings: List[Dict[str, Any]], untranslated: List[UntranslatedEntry]
) -> List[Dict[str, Any]]:
    """Keep each (object, depth, member) in the first entry that requests it.

    The stealth instrument wraps a member once, under the first entry that
    claims it, so a member requested again under a second label (two legacy
    paths reaching the same prototype, e.g. ``window.screen`` and ``Screen``)
    is recorded only under the first. Report each such member as untranslated
    instead of emitting an entry that cannot take effect.

    An empty ``propertiesToInstrument`` means "instrument every own member", so
    an entry left with no member, here or by an earlier step, is dropped, or
    keeps its non-existing names behind a selector that names no member.
    """
    claimed: Dict[Tuple[str, int, str], str] = {}
    kept: List[Dict[str, Any]] = []
    for entry in stealth_settings:
        log_settings = entry["logSettings"]
        label = entry["instrumentedName"]
        members = []
        for member in log_settings.get("propertiesToInstrument", []):
            key = (entry["object"], entry.get("depth", 0), member)
            if key not in claimed:
                claimed[key] = label
                members.append(member)
                continue
            owner_label = claimed[key]
            if owner_label == label:
                continue
            untranslated.append(
                UntranslatedEntry(
                    path=f"{label}.{member}",
                    category="renamed",
                    reason=(
                        f"the same member of {entry['object']!r} is also "
                        f"requested as {owner_label}.{member}; stealth instruments "
                        f"a member once, so it is recorded only as "
                        f"{owner_label}.{member}"
                    ),
                )
            )
        if not members:
            if not log_settings.get("nonExistingPropertiesToInstrument"):
                continue
            members = [{"depth": 0, "propertyNames": []}]
        log_settings["propertiesToInstrument"] = members
        kept.append(entry)
    return kept


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m openwpm.utilities.js_settings_migrator",
        description=(
            "Expand a legacy js_instrument_settings config (including recursive "
            "entries) into an equivalent flat, non-recursive "
            "stealth_js_instrument_settings config."
        ),
        epilog="Exits 1 if something the settings ask for by name is not translated.",
    )
    parser.add_argument(
        "config",
        type=Path,
        help=(
            "Path to a JSON file holding the legacy settings list (the same value "
            "you would assign to browser_params.js_instrument_settings)."
        ),
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Write the generated stealth settings here instead of stdout.",
    )
    parser.add_argument(
        "--firefox-binary",
        type=Path,
        default=None,
        help=(
            "Firefox binary to drive the sweep. Defaults to the FIREFOX_BINARY "
            "env var or the bundled firefox-bin."
        ),
    )
    parser.add_argument(
        "--capture-universal-members",
        action="store_true",
        help=(
            "OFF by default. Also capture inherited METHODS owned by a universal "
            "base prototype (Object/Function/Array.prototype — toString, valueOf, "
            "hasOwnProperty, ...) as interface-attributed shared-prototype entries, "
            "instead of surfacing them as untranslated. WARNING: this wraps base-"
            "prototype methods that fire on EVERY object on the page (you are "
            "wrapping every toString) — very high overhead and volume for "
            "essentially zero tracking signal. Enable ONLY for strict parity with "
            "legacy 'recursive' instrumentation. Universal accessors stay "
            "untranslated regardless."
        ),
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="List every untranslated member with its reason.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    try:
        legacy_settings = json.loads(args.config.read_text())
        # On a copy: it extends the caller's lists.
        clean_js_instrumentation_settings(copy.deepcopy(legacy_settings))
    except jsonschema.ValidationError as err:
        parser.error(f"{args.config}: {err.json_path}: {err.message}")
    except (OSError, TypeError, ValueError, RuntimeError, ConfigError) as err:
        parser.error(f"{args.config}: {' '.join(str(err).split())}")
    stealth_settings, untranslated = legacy_settings_to_stealth(
        legacy_settings,
        args.firefox_binary,
        capture_universal_prototype_members=args.capture_universal_members,
    )

    output = json.dumps(stealth_settings, indent=2)
    if args.output is not None:
        args.output.write_text(output + "\n")
        logger.info(
            "wrote %d stealth entries to %s", len(stealth_settings), args.output
        )
    else:
        print(output)

    if untranslated and args.verbose:
        logger.info(
            "every untranslated member:\n%s",
            "\n".join(f"  - {u}" for u in sorted(untranslated, key=str)),
        )
    return 1 if any(u.action_required for u in untranslated) else 0


if __name__ == "__main__":
    sys.exit(_main())
