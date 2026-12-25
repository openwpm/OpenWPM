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
of the returned tuple). Nothing is dropped silently. ``CATEGORIES`` lists every
class of untranslated member; the main ones are:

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
   ``EventTarget.prototype.addEventListener``, ``Document.prototype.cookie``)
   ARE representable — see "interface-attributed shared-prototype capture"
   below. Constants (``Node.ELEMENT_NODE``) are not: they are plain values, so
   there is nothing to hook.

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
(``"window.fetch"``) is translated as a request for that member. Both methods and
accessors are captured this way, since a ``[Global]`` object is a singleton (no
receiver ambiguity).

Interface-attributed shared-prototype capture
---------------------------------------------
Inherited members owned by a REAL global interface prototype (e.g.
``addEventListener`` on ``EventTarget.prototype``, reached via
``navigator.permissions`` / a DOM element / ``XMLHttpRequest`` / …) ARE
representable in the new stealth config: methods and accessors are hooked once,
on the owner's prototype, by an entry carrying ``receiverInterfaces`` — the
interfaces legacy records the member for. Members of one owner with different
receivers get separate entries, see ``_shared_prototype_entries``.
On every call, get or set the stealth instrument reads the receiver's
interface name (its ``constructor.name``, read through the Xray so a hostile page
cannot fool it; see ``Extension/src/stealth/instrument.ts``) and records the
access only when that interface is in ``receiverInterfaces``. The recorded
``symbol`` names the owner (e.g. ``EventTarget.addEventListener``), or keeps the
legacy path of an accessor reached by one instance path only
(``window.document.cookie``); the concrete receiver interface is written to the
dedicated ``receiver`` column of the ``javascript`` table. Attribution is
interface-level: it does not distinguish two instances of the same interface.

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
import re
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple, Union

import jsonschema
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from ..errors import ConfigError
from ..js_instrumentation import (
    STEALTH_UNWRAPPED_MEMBERS,
    clean_js_instrumentation_settings,
    clean_stealth_js_instrumentation_settings,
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
# ``Function`` is not listed: the only function the walk reaches as a node is
# ``Function.prototype``, when named (``recordFunction`` in ``walker.js``).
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

# ``UntranslatedEntry.category``, with what the summary says about it.
CATEGORIES = {
    "unresolved": "names no object in this Firefox",
    "preventSets": "stealth has no counterpart",
    "function": "function objects, whose members stealth cannot address",
    "absent": "missing from the object in this Firefox, so legacy records none either",
    "instance": "own members of an object that is not a global",
    "container": "plain JavaScript objects; reading them is recorded, their members are not",
    "unwrapped": "left unwrapped by design",
    "universal": "inherited by every JavaScript object",
    "constructor": "constructors, which stealth never wraps",
    "data": "constants and other plain values",
    "unforgeable": "not redefinable, so not recorded by legacy either",
    "renamed": "recorded, under another requested name",
}
# Reported for information even when requested by name: nothing is lost.
_LOSSLESS_CATEGORIES = {"absent", "unforgeable", "renamed"}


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
    clean, loaded page. The legacy instrument ran at ``document_start``, when
    ``document.body`` was still null, so the walk finds members of the body that
    legacy never recorded. Privileged parent-process access is requested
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


_FLAGS = ("logCallStack", "logFunctionsAsStrings", "logFunctionGets")
_MEMBER_LISTS = ("propertiesToInstrument", "nonExistingPropertiesToInstrument")


def _stealth_log_settings(log_settings: Dict[str, Any]) -> Dict[str, Any]:
    """Without exclusions: every member is listed, so they are applied here."""
    kept = {k: v for k, v in log_settings.items() if k not in _LEGACY_ONLY_LOG_SETTINGS}
    excluded = kept.get("excludedProperties", [])
    kept["nonExistingPropertiesToInstrument"] = [
        name
        for name in kept.get("nonExistingPropertiesToInstrument", [])
        if name not in excluded
    ]
    kept["excludedProperties"] = []
    return kept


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


class _NodePlan(NamedTuple):
    """What one reached node contributes to the migrated settings."""

    entries: List[Dict[str, Any]]
    # ((owner interface, member), the node inheriting it).
    inherited: List[Tuple[Tuple[str, str], "_Inheritance"]]
    untranslated: List[UntranslatedEntry]


def _untranslatable_node(
    node: Dict[str, Any], cleaned_by_name: Dict[str, Dict[str, Any]]
) -> Optional[UntranslatedEntry]:
    """Why stealth cannot express any of ``node``, or None."""
    name = node["instrumentedName"]
    ctor = node["constructorName"]
    settings_name = (
        node.get("settingsName", name) if node.get("isFunctionEntry", False) else name
    )
    if ctor in JS_BUILTIN_CONSTRUCTORS and settings_name not in cleaned_by_name:
        return UntranslatedEntry(
            path=name,
            category="container",
            reason=(
                f"a {ctor} reached by recursion; stealth can only hook "
                f"{ctor}.prototype, which would record every {ctor} on "
                "the page"
            ),
        )
    if ctor == "Object" and node.get("instanceObjectName"):
        return None
    if not ctor or ctor in UNTRANSLATABLE_CONSTRUCTORS:
        # The whole node has no global interface prototype to hook.
        return UntranslatedEntry(
            path=settings_name,
            category="container",
            reason=(
                f"constructor is {ctor!r} (Object/Array/unknown); no "
                "global interface prototype for stealth to hook, so the "
                "node cannot be expressed as a stealth entry"
            ),
        )
    if node["stealthOwnNames"] is None:
        return UntranslatedEntry(
            path=settings_name,
            category="container",
            reason=(
                f"no global exposes its interface {ctor!r}, so stealth "
                "cannot resolve it"
            ),
        )
    return None


def _inherited_loss(
    path: str, owner: Optional[str], real_interface: bool, is_instance_own: bool
) -> UntranslatedEntry:
    """Why the member ``path``, absent from its interface's prototype, is left out."""
    if real_interface and owner and owner not in UNIVERSAL_PROTOTYPE_CONSTRUCTORS:
        return UntranslatedEntry(
            path=path,
            category="data",
            reason=(
                f"constant of {owner!r}.prototype; there is no method "
                "or accessor for stealth to hook, and its value never "
                "changes"
            ),
        )
    if owner is None and is_instance_own:
        return UntranslatedEntry(
            path=path,
            category="instance",
            reason=(
                "belongs to this one object, not to its interface, and "
                "stealth resolves no object but globals"
            ),
        )
    if owner is None:
        # The member was requested by legacy but could not be located on
        # the object's live prototype chain (no owning prototype found in
        # the walk) and is not an instance-own member of a resolvable
        # global (handled above). It is genuinely absent from the live
        # object — not an inherited member of any prototype — so stealth
        # has nothing to hook for it.
        return UntranslatedEntry(
            path=path,
            category="absent",
            reason=(
                "not present on the live object's prototype chain "
                "(no owning prototype found in the walk); the member "
                "is absent from the object, so stealth has nothing to "
                "instrument"
            ),
        )
    return UntranslatedEntry(
        path=path,
        category="universal",
        reason=(
            f"inherited from {owner!r} (a universal/unknown "
            f"prototype, not a hookable global interface); not "
            "instrumented (instrumenting a universal-prototype "
            "member would fire on virtually every receiver)"
        ),
    )


def _is_hookable(
    owner: str,
    is_function: bool,
    is_accessor: bool,
    capture_universal_prototype_members: bool,
) -> bool:
    if owner in UNIVERSAL_PROTOTYPE_CONSTRUCTORS:
        # ``__proto__`` is the only universal accessor; the opt-in covers
        # methods.
        return is_function and capture_universal_prototype_members
    return is_function or is_accessor


def _plan_inherited_members(
    node: Dict[str, Any],
    non_existing_props: Set[str],
    log_settings: Dict[str, Any],
    capture_universal_prototype_members: bool,
) -> _NodePlan:
    """Plan the members of ``node`` that its interface's prototype lacks."""
    name = node["instrumentedName"]
    unhookable = node.get("unhookable", {})
    entries: List[Dict[str, Any]] = []
    inherited: List[Tuple[Tuple[str, str], _Inheritance]] = []
    untranslated: List[UntranslatedEntry] = []
    # Inherited-chain members: legacy instruments node.propertyNames (own +
    # the ENTIRE prototype chain, getPropertyNames); the emitted leaf stealth
    # entry (depth 0) covers only node.stealthOwnNames (the resolved
    # prototype's OWN names). The DIFFERENCE is the inherited members legacy
    # covers but stealth's leaf entry does not. We split them:
    #   * a METHOD or ACCESSOR owned by a REAL global interface prototype →
    #     hooked on its owner for this node's receivers.
    #   * an INSTANCE-OWN member (owner=None because it is an own property of
    #     the instance, not on the prototype chain — e.g. the WebIDL [Global]
    #     members window.fetch/atob/setTimeout) → captured via a dedicated
    #     instance-resolved entry (object=instance_object_name, depth 0), the
    #     same way the bundled default hooks window.name/localStorage.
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
    receivers = node.get("receivers", [node["constructorName"]])
    for (
        member,
        owner,
        real_interface,
        is_function,
        is_accessor,
    ) in _inherited_members_of_node(node):
        if member in unhookable:
            continue
        if owner is None and member in non_existing_props:
            # Intentionally instrumented as a non-existing property despite
            # being absent from the live chain; the leaf entry captures it.
            continue
        if (
            real_interface
            and owner
            and _is_hookable(
                owner, is_function, is_accessor, capture_universal_prototype_members
            )
        ):
            inherited.append(
                (
                    (owner, member),
                    _Inheritance(name, receivers, log_settings, is_accessor),
                )
            )
        elif owner is None and instance_object_name and member in instance_own_names:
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
        else:
            untranslated.append(
                _inherited_loss(
                    f"{name}.{member}",
                    owner,
                    real_interface,
                    member in instance_own_names,
                )
            )

    # Emit ONE instance-resolved entry covering every instance-own member of
    # this node (e.g. window.fetch/atob/setTimeout), resolved via the instance
    # global rather than the constructor prototype.
    if instance_object_name and instance_captured:
        entries.append(
            _instance_own_entry(
                node,
                instance_object_name,
                instance_captured,
                log_settings,
            )
        )
    return _NodePlan(entries, inherited, untranslated)


def _plan_node(
    node: Dict[str, Any],
    cleaned_by_name: Dict[str, Dict[str, Any]],
    capture_universal_prototype_members: bool,
) -> _NodePlan:
    """Sort the members legacy instruments at ``node`` into stealth entries,
    members to hook on a shared prototype, and losses."""
    loss = _untranslatable_node(node, cleaned_by_name)
    if loss:
        return _NodePlan([], [], [loss])
    untranslated: List[UntranslatedEntry] = []
    name = node["instrumentedName"]
    ctor = node["constructorName"]
    # The legacy entry reaching the node.
    root_name = node.get("settingsName", name)
    is_function_entry = node.get("isFunctionEntry", False)
    if ctor == "Object":
        # A namespace (``window.console``): its own members are hooked on it.
        node = {**node, "stealthOwnNames": []}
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
    log_settings = cleaned_by_name[root_name]["logSettings"]
    if is_function_entry:
        # They belong to the function, not to the object holding it.
        log_settings = {**log_settings, "nonExistingPropertiesToInstrument": []}
    leaf_entry = _stealth_entry_from_node(node, log_settings)
    if ctor == "Object":
        leaf_entry["object"] = node["instanceObjectName"]
    if node.get("ownReceivers"):
        leaf_entry["logSettings"]["receiverInterfaces"] = node["ownReceivers"]
    untranslated.extend(_drop_unwrapped_members(leaf_entry, ctor, name))
    # Read from this node's own leaf entry: a name only another node synthesizes
    # must not hide a member absent here.
    non_existing_props = set(
        leaf_entry["logSettings"].get("nonExistingPropertiesToInstrument", [])
    )
    inherited_plan = _plan_inherited_members(
        node, non_existing_props, log_settings, capture_universal_prototype_members
    )
    return _NodePlan(
        # The leaf may be left with no own member (a narrow request naming only
        # inherited or absent members); _drop_duplicate_members keeps it from
        # widening.
        [leaf_entry, *inherited_plan.entries],
        inherited_plan.inherited,
        untranslated + inherited_plan.untranslated,
    )


def legacy_settings_to_stealth(  # noqa: C901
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
           prototype chain and so did hook these). The universal accessor
           ``__proto__`` stays :class:`UntranslatedEntry` regardless of this flag.

    Returns
    -------
    (stealth_settings, untranslated):
        ``stealth_settings`` is the flat, non-recursive list ready for
        ``browser_params.stealth_js_instrument_settings``. It includes
        interface-attributed shared-prototype entries (see the module docstring):
        inherited members owned by a real global interface prototype (e.g.
        ``EventTarget.prototype.addEventListener``) become entries carrying
        ``receiverInterfaces``. ``untranslated`` is the second element: the legacy
        members NOT representable in the stealth config, each surfaced as an
        :class:`UntranslatedEntry` with a source-grounded reason — so nothing is
        dropped silently (see the module docstring).
    """
    if firefox_binary is None:
        firefox_binary = get_firefox_binary_path()

    # Step A: expand shorthand/collections to full legacy entries
    # {object, instrumentedName, logSettings}.
    cleaned = clean_js_instrumentation_settings(legacy_settings)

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

    # (owner interface, member) -> the nodes inheriting it.
    shared: Dict[Tuple[str, str], List[_Inheritance]] = {}

    for node in result["reached"]:
        plan = _plan_node(node, cleaned_by_name, capture_universal_prototype_members)
        stealth_settings.extend(plan.entries)
        untranslated.extend(plan.untranslated)
        for key, inheritance in plan.inherited:
            shared.setdefault(key, []).append(inheritance)

    stealth_settings.extend(_shared_prototype_entries(shared))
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

    try:
        clean_stealth_js_instrumentation_settings(stealth_settings)
    except ConfigError as err:
        raise RuntimeError(
            f"the migrator produced invalid settings; please report this: {err}"
        ) from err

    # Entries reaching the same object report its members twice.
    untranslated = list({(u.path, u.category): u for u in untranslated}.values())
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
        # A function is reported as "parent.member", however it is written.
        requested.add(re.sub(r"""\[(['"])([\w$]+)\1\]$""", r".\2", name))
        requested.add(name)
        log_settings = entry["logSettings"]
        for member in (log_settings["propertiesToInstrument"] or []) + log_settings[
            "nonExistingPropertiesToInstrument"
        ]:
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
    untranslated = [
        UntranslatedEntry(
            path=f"{path}.{member}",
            category="function",
            reason=(
                f"{path} is a function, and stealth cannot hook the members of "
                f"a function object; {hint}"
            ),
        )
        for member in function["members"]
    ]
    if untranslated or function["isRequested"]:
        return untranslated
    if function["isConstructor"]:
        reason = f"is a constructor, which stealth cannot wrap; {hint}"
    elif function["isFunctionMember"]:
        reason = "is a member of a function object, which stealth cannot hook"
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
    holding a function). Members that are neither that nor an accessor are plain
    values, which stealth cannot hook. Members whose owner could not be located on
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


class _Inheritance(NamedTuple):
    """A reached node inheriting some member of a shared prototype."""

    path: str
    receivers: List[str]
    log_settings: Dict[str, Any]
    is_accessor: bool


def _shared_prototype_entries(
    shared: Dict[Tuple[str, str], List[_Inheritance]],
) -> List[Dict[str, Any]]:
    """Hook each inherited member on its owner, for the receivers legacy records.

    ``receiverInterfaces`` and the flags apply to a whole entry, so only members
    sharing them share an entry. The instrument wraps a member once, under one
    entry: nodes inheriting the same member have their receivers and flags united.

    An accessor that a single instance path reaches keeps that path as its symbol
    (``window.document.cookie``, as in the bundled default); any other member is
    named after its owner, for ``db_utils.legacy_symbol`` to map by receiver.
    """
    groups: Dict[
        Tuple[str, str, Tuple[str, ...], Tuple[bool, ...]],
        List[str],
    ] = {}
    for (owner, member), nodes in shared.items():
        paths = {node.path for node in nodes}
        keeps_path = (
            nodes[0].is_accessor
            and len(paths) == 1
            and nodes[0].path.startswith("window")
        )
        label = nodes[0].path if keeps_path else owner
        receivers = tuple(sorted({r for node in nodes for r in node.receivers}))
        flags = tuple(any(n.log_settings.get(f) for n in nodes) for f in _FLAGS)
        groups.setdefault((owner, label, receivers, flags), []).append(member)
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
                **dict(zip(_FLAGS, flags, strict=True)),
                "receiverInterfaces": list(receivers),
            },
        }
        for (owner, label, receivers, flags), members in groups.items()
    ]


def _drop_duplicate_members(
    stealth_settings: List[Dict[str, Any]], untranslated: List[UntranslatedEntry]
) -> List[Dict[str, Any]]:
    """Keep each (object, depth, member) in the first entry that requests it.

    The stealth instrument wraps a member once, under the first entry that
    claims it, so a member requested again under a second label (two legacy
    paths reaching the same prototype, e.g. ``window.screen`` and ``Screen``)
    is recorded only under the first. Report each such member as untranslated
    instead of emitting an entry that cannot take effect. It gets the flags and
    receivers of every request, in another entry than members that do not.

    An empty ``propertiesToInstrument`` means "instrument every own member", so
    an entry left with no member, here or by an earlier step, is dropped, or
    keeps its non-existing names behind a selector that names no member.
    """
    claimed: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
    split_off: List[Dict[str, Any]] = []
    for entry in stealth_settings:
        log_settings = entry["logSettings"]
        label = entry["instrumentedName"]
        for field in _MEMBER_LISTS:
            members = []
            for member in log_settings[field]:
                key = (entry["object"], entry["depth"], member)
                if key not in claimed:
                    claimed[key] = entry
                    members.append(member)
                    continue
                owner_label = claimed[key]["instrumentedName"]
                claimed[key] = _add_request(
                    claimed[key], member, log_settings, split_off
                )
                if owner_label == label:
                    continue
                untranslated.append(
                    UntranslatedEntry(
                        path=f"{label}.{member}",
                        category="renamed",
                        reason=(
                            f"the same member of {entry['object']!r} is also "
                            f"requested as {owner_label}.{member}; stealth "
                            "instruments a member once, so it is recorded only as "
                            f"{owner_label}.{member}"
                        ),
                    )
                )
            log_settings[field] = members
    kept: List[Dict[str, Any]] = []
    for entry in stealth_settings + split_off:
        log_settings = entry["logSettings"]
        if not log_settings["propertiesToInstrument"]:
            if not log_settings["nonExistingPropertiesToInstrument"]:
                continue
            log_settings["propertiesToInstrument"] = [{"depth": 0, "propertyNames": []}]
        kept.append(entry)
    return kept


def _add_request(
    entry: Dict[str, Any],
    member: str,
    request: Dict[str, Any],
    split_off: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Make ``entry``, which lists ``member``, satisfy another request for it.
    Returns the entry now listing the member."""
    own = entry["logSettings"]
    settings = {k: v for k, v in own.items() if k not in _MEMBER_LISTS}
    united = {**settings, **{f: bool(own[f] or request[f]) for f in _FLAGS}}
    if "receiverInterfaces" in own:
        # Absent means every receiver.
        receivers = {*own["receiverInterfaces"], *request.get("receiverInterfaces", [])}
        united["receiverInterfaces"] = sorted(receivers)
        if "receiverInterfaces" not in request:
            del united["receiverInterfaces"]
    if united == settings:
        return entry
    if sum(len(own[f]) for f in _MEMBER_LISTS) == 1:
        entry["logSettings"] = {**united, **{f: own[f] for f in _MEMBER_LISTS}}
        return entry
    field = next(f for f in _MEMBER_LISTS if member in own[f])
    own[field].remove(member)
    for other in split_off:
        # Compared whole: a subset would match an entry with a receiver filter.
        shared = {
            k: v for k, v in other["logSettings"].items() if k not in _MEMBER_LISTS
        }
        if shared == united and all(
            other[k] == v for k, v in entry.items() if k != "logSettings"
        ):
            break
    else:
        other = {**entry, "logSettings": {**united, **{f: [] for f in _MEMBER_LISTS}}}
        split_off.append(other)
    other["logSettings"][field].append(member)
    return other


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m openwpm.utilities.js_settings_migrator",
        description=(
            "Expand a legacy js_instrument_settings config (including recursive "
            "entries) into an equivalent flat, non-recursive "
            "stealth_js_instrument_settings config."
        ),
        epilog=(
            "Exits 1 if something the settings ask for by name is not translated, "
            "2 if the migration could not run."
        ),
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
    try:
        stealth_settings, untranslated = legacy_settings_to_stealth(
            legacy_settings,
            args.firefox_binary,
            capture_universal_prototype_members=args.capture_universal_members,
        )
    except (OSError, RuntimeError, WebDriverException) as err:
        parser.exit(2, f"{parser.prog}: error: migration failed: {str(err).strip()}\n")

    output = json.dumps(stealth_settings, indent=2)
    if args.output is not None:
        try:
            args.output.write_text(output + "\n")
        except OSError as err:
            parser.error(f"--output: {err}")
        logger.info(
            "wrote %d stealth entries to %s", len(stealth_settings), args.output
        )
    else:
        print(output)  # noqa: T201

    if untranslated and args.verbose:
        logger.info(
            "every untranslated member:\n%s",
            "\n".join(f"  - {u}" for u in sorted(untranslated, key=str)),
        )
    return 1 if any(u.action_required for u in untranslated) else 0


if __name__ == "__main__":
    sys.exit(_main())
