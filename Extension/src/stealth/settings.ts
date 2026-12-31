// Derived from WPMhide by Benjamin Krumnow, Hugo Jonker and Stefan Karsch (MPL-2.0):
// https://github.com/bkrumnow/OpenWPM/tree/stealth_extension/Extension/firefox/stealth.js

import { StealthJSInstrumentSettings } from "../types/stealth_js_instrument_settings";

// Frequent members, left out as legacy does.
const CONTEXT_2D_EXCLUDED = [
  "transform",
  "globalAlpha",
  "clearRect",
  "closePath",
  "canvas",
  "quadraticCurveTo",
  "lineTo",
  "moveTo",
  "setTransform",
  "drawImage",
  "beginPath",
  "translate",
];

export const jsInstrumentationSettings: StealthJSInstrumentSettings = [
  {
    object: "ScriptProcessorNode", // Deprecated. Replaced by AudioWorkletNode
    instrumentedName: "ScriptProcessorNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "AudioWorkletNode",
    instrumentedName: "AudioWorkletNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // AudioWorklet inherits it from Worklet. Records where an uninstrumented
  // worklet's code is loaded from; a blob: address says nothing about it.
  {
    object: "Worklet",
    instrumentedName: "Worklet",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["addModule"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "GainNode",
    instrumentedName: "GainNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "AnalyserNode",
    instrumentedName: "AnalyserNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "OscillatorNode",
    instrumentedName: "OscillatorNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // start/stop/onended, shared with AudioBufferSourceNode and
  // ConstantSourceNode.
  {
    object: "AudioScheduledSourceNode",
    instrumentedName: "AudioScheduledSourceNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // Members shared by every audio node (connect, disconnect, ...) live on
  // AudioNode.prototype and are recorded once under that interface's name.
  {
    object: "AudioNode",
    instrumentedName: "AudioNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // The readback of rendered audio.
  {
    object: "AudioBuffer",
    instrumentedName: "AudioBuffer",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["getChannelData", "copyFromChannel"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // Read by audio fingerprinting, next to the rendered samples.
  {
    object: "DynamicsCompressorNode",
    instrumentedName: "DynamicsCompressorNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "BiquadFilterNode",
    instrumentedName: "BiquadFilterNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["getFrequencyResponse"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "AudioDestinationNode",
    instrumentedName: "AudioDestinationNode",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["maxChannelCount"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "OfflineAudioContext",
    instrumentedName: "OfflineAudioContext",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "AudioContext",
    instrumentedName: "AudioContext",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // Add shared prototype by AudioContext/OfflineAudioContext
  {
    object: "AudioContext",
    instrumentedName: "[AudioContext|OfflineAudioContext]",
    depth: 1,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "RTCPeerConnection",
    instrumentedName: "RTCPeerConnection",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "HTMLCanvasElement",
    instrumentedName: "HTMLCanvasElement",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // Listeners on the objects legacy records them on, and on the successors.
  // The canvas is for the criteria of Englehardt & Narayanan (CCS 2016, 6.1).
  {
    object: "EventTarget",
    instrumentedName: "EventTarget",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["addEventListener"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
      receiverInterfaces: [
        "AnalyserNode",
        "AudioContext",
        "AudioWorkletNode",
        "GainNode",
        "HTMLCanvasElement",
        "OffscreenCanvas",
        "OfflineAudioContext",
        "OscillatorNode",
        "RTCPeerConnection",
        "ScriptProcessorNode",
      ],
    },
  },

  // Font probing without measuring text. A probe by constructor shows as
  // FontFace.load; only a read of family names the font.
  {
    object: "FontFaceSet",
    instrumentedName: "FontFaceSet",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["check", "load"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "FontFace",
    instrumentedName: "FontFace",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["load", "family"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "Storage",
    instrumentedName: "Storage",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "Navigator",
    instrumentedName: "window.navigator",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      // Called from pagehide, where a wrapper loses the call when the
      // document's process shuts down; http_instrument records beacons.
      excludedProperties: ["sendBeacon"],
      overwrittenProperties: [{ key: "webdriver", value: false }],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // Dedicated worker creation. `constructor` is not wrapped: the actor sees
  // new workers from outside the page.
  {
    object: "Worker",
    instrumentedName: "Worker",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["constructor"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // Records which script becomes a service worker, not what it does there.
  {
    object: "ServiceWorkerContainer",
    instrumentedName: "ServiceWorkerContainer",
    depth: 0,
    logSettings: {
      propertiesToInstrument: ["register"],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "CanvasRenderingContext2D",
    instrumentedName: "CanvasRenderingContext2D",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: CONTEXT_2D_EXCLUDED,
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "OffscreenCanvas",
    instrumentedName: "OffscreenCanvas",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "OffscreenCanvasRenderingContext2D",
    instrumentedName: "OffscreenCanvasRenderingContext2D",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: CONTEXT_2D_EXCLUDED,
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // What identifies the GPU or the rendered scene. The other members (draw
  // calls, state, buffers) run many times per frame and add nothing to that.
  {
    object: "WebGLRenderingContext",
    instrumentedName: "WebGLRenderingContext",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [
        "getParameter",
        "getExtension",
        "getSupportedExtensions",
        "getContextAttributes",
        "getShaderPrecisionFormat",
        "readPixels",
        "shaderSource",
      ],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "WebGL2RenderingContext",
    instrumentedName: "WebGL2RenderingContext",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [
        "getParameter",
        "getExtension",
        "getSupportedExtensions",
        "getContextAttributes",
        "getShaderPrecisionFormat",
        "readPixels",
        "shaderSource",
      ],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    object: "Screen",
    instrumentedName: "window.screen",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [],
      // in OpenWPM is only this one used:
      // {"depth":0, "propertyNames":["colorDepth","pixelDepth"
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  {
    // Not `document`: an ImageDocument has one more prototype.
    object: "Document",
    instrumentedName: "window.document",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [
        { depth: 0, propertyNames: ["cookie", "referrer"] },
      ],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: true,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },

  // These three are own accessors of the window instance (depth 0), not of
  // Window.prototype. Layout properties (innerWidth, ...) are left out: they
  // fire constantly and carry no tracking signal.
  {
    object: "window",
    instrumentedName: "window",
    depth: 0,
    logSettings: {
      propertiesToInstrument: [
        { depth: 0, propertyNames: ["name", "localStorage", "sessionStorage"] },
      ],
      nonExistingPropertiesToInstrument: [],
      excludedProperties: [],
      overwrittenProperties: [],
      logCallStack: false,
      logFunctionsAsStrings: false,
      logFunctionGets: false,
    },
  },
];
