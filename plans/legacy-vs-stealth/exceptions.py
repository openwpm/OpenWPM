"""Losses expected from the code, by name. Fixed before N was analysed: what is not named here
and goes missing is a finding. Legacy wraps every member on the whole prototype chain of an
interface; stealth wraps an interface's own members and the audio base classes."""
import json, os
from pathlib import Path

OBJECT = set("toString valueOf hasOwnProperty isPrototypeOf propertyIsEnumerable toLocaleString constructor __defineGetter__ __defineSetter__ "
             "__lookupGetter__ __lookupSetter__".split())
EVENT_TARGET = {"addEventListener", "removeEventListener", "dispatchEvent"}
CANVAS_OWN = set("width height getContext toDataURL toBlob captureStream transferControlToOffscreen mozOpaque mozPrintCallback mozGetAsFile".split())
# Members the release crawl RL-10k-A recorded a call of (surface.py).
_FILE = Path(__file__).with_name("surface.json")
METHODS = set(json.loads(_FILE.read_text())["methods"]) if _FILE.exists() else set()


# Not losses: the maintainer decided that pages overwriting properties are neither recorded nor prevented any more.
# v0.39.0 did it to keep pages from removing its listeners.
ACCEPTED = "accepted change"
# MIGRATED=1: N runs with js_settings_migrator's translation of ["collection_fingerprinting"], which hooks E4 and E5.
MIGRATED = os.environ.get("MIGRATED") == "1"


def exception(sym, op):
    owner, _, member = sym.rpartition(".")
    if sym == "window.navigator.sendBeacon" and op == "call":
        return "E1 sendBeacon calls (derived from requests)"
    if member == "__proto__":
        return "E2 __proto__"
    if member in OBJECT:
        return "E3 members of Object.prototype"
    if member in EVENT_TARGET and not MIGRATED:
        return "E4 not in the default settings: members of EventTarget"
    if owner == "HTMLCanvasElement" and member not in CANVAS_OWN | EVENT_TARGET:
        if member.isupper():
            return "E5b constants of Node read from a canvas"
        if not MIGRATED:
            return "E5 not in the default settings: DOM members a canvas inherits"
    if op in ("set(failed)", "set(prevented)"):
        return f"{ACCEPTED}: E6 a page's set that failed or was prevented"
    if op == "get(failed)":
        return "E6b failed reads"
    if op == "set" and sym in METHODS:
        return f"{ACCEPTED}: E7 a page replacing a method"
    return None
