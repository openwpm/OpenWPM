/* eslint no-eval: "off" */
import { CookieInstrument } from "./background/cookie-instrument";
import { DnsInstrument } from "./background/dns-instrument";
import { allTypes, HttpInstrument } from "./background/http-instrument";
import { JavascriptInstrument } from "./background/javascript-instrument";
import { NavigationInstrument } from "./background/navigation-instrument";
import { WebStorageInstrument } from "./background/web-storage-instrument";

import { OpenRequests } from "./lib/open-requests";
import { trackPages } from "./lib/settling";
import * as loggingDB from "./loggingdb";
import { CallstackInstrument } from "./callstack-instrument";
import { runEchoMode } from "./echo";

async function main() {
  // Read the browser configuration from file
  const filename = "browser_params.json";
  const raw_config = await browser.profileDirIO.readFile(filename);
  let config: any;
  if (raw_config) {
    config = JSON.parse(raw_config);
    console.log("Browser Config:", config);
  } else {
    config = {
      navigation_instrument: true,
      storage_instrument: true,
      js_instrument: true,
      // Stealth is intentionally OFF in this manual-test fallback (used only
      // when browser_params.json is absent). Because it is off,
      // cleaned_stealth_js_instrument_settings is deliberately omitted —
      // resolveInstrumentationSettings() never runs. To manually test stealth,
      // set stealth_js_instrument:true AND js_instrument:false here and add a
      // cleaned_stealth_js_instrument_settings array in the stealth shape.
      stealth_js_instrument: false,
      cleaned_js_instrument_settings: [
        {
          object: `window.CanvasRenderingContext2D.prototype`,
          instrumentedName: "CanvasRenderingContext2D",
          logSettings: {
            propertiesToInstrument: [],
            nonExistingPropertiesToInstrument: [],
            excludedProperties: [],
            logCallStack: false,
            logFunctionsAsStrings: false,
            logFunctionGets: false,
            preventSets: false,
            recursive: false,
            depth: 5,
          },
        },
      ],
      http_instrument: true,
      callstack_instrument: true,
      save_content: false,
      testing: true,
      browser_id: 0,
      custom_params: {},
    };
    console.log(
      "WARNING: config not found. Assuming this is a test run of",
      "the extension. Outputting all queries to console.",
      { config },
    );
  }

  await loggingDB.open(
    config.storage_controller_address,
    config.logger_address,
    config.browser_id,
  );

  // Test-only echo mode: emit synthetic protocol-test payloads instead of
  // running any instrument, then fall through to the startup-success write.
  if (config.echo_mode) {
    try {
      runEchoMode();
    } catch (err) {
      console.error("echo_mode emit failed", err);
    }
    await browser.profileDirIO.writeFile("OPENWPM_STARTUP_SUCCESS.txt", "");
    return;
  }

  if (config.custom_params.pre_instrumentation_code) {
    eval(config.custom_params.pre_instrumentation_code);
  }

  const allRequests = { urls: ["<all_urls>"], types: allTypes };
  trackPages(allRequests, loggingDB.getVisitId);

  if (config.navigation_instrument) {
    loggingDB.logDebug("Navigation instrumentation enabled");
    const navigationInstrument = new NavigationInstrument(loggingDB);
    navigationInstrument.run(config.browser_id);
  }

  if (config.storage_instrument) {
    loggingDB.logDebug("Storage instrumentation enabled");
    const cookieInstrument = new CookieInstrument(loggingDB);
    cookieInstrument.run(config.browser_id);
    const webStorageInstrument = new WebStorageInstrument(loggingDB);
    await webStorageInstrument.run(
      config.browser_id,
      config.storage_value_inline_limit ?? null,
    );
  }

  if (config.stealth_js_instrument) {
    loggingDB.logDebug("Stealth JavaScript Instrumentation enabled");
    const stealthJSInstrument = new JavascriptInstrument(loggingDB, false);
    stealthJSInstrument.run(config.browser_id);
    await stealthJSInstrument.register(
      config.testing,
      config.cleaned_stealth_js_instrument_settings,
    );
  }

  if (config.js_instrument) {
    loggingDB.logDebug("Javascript instrumentation enabled");
    const jsInstrument = new JavascriptInstrument(loggingDB, true);
    jsInstrument.run(config.browser_id);
    loggingDB.onJSInstrumentStatusRequest((visitId) =>
      jsInstrument.writeStatus(visitId),
    );
    await jsInstrument.register(
      config.testing,
      config.cleaned_js_instrument_settings,
    );
  }

  const openRequests = new OpenRequests(loggingDB, allRequests);
  const usesRequests = config.http_instrument || config.dns_instrument;
  if (usesRequests) {
    openRequests.trackStarted();
  }

  if (config.http_instrument) {
    loggingDB.logDebug("HTTP Instrumentation enabled");
    const httpInstrument = new HttpInstrument(loggingDB, openRequests);
    httpInstrument.run(config.browser_id, config.save_content);
  }

  if (config.callstack_instrument) {
    loggingDB.logDebug("Callstack Instrumentation enabled");
    const callstackInstrument = new CallstackInstrument(loggingDB);
    callstackInstrument.run(config.browser_id);
  }

  if (config.dns_instrument) {
    loggingDB.logDebug("DNS instrumentation enabled");
    const dnsInstrument = new DnsInstrument(loggingDB, openRequests);
    dnsInstrument.run(config.browser_id);
  }

  if (usesRequests) {
    openRequests.forgetFinished();
  }

  await browser.profileDirIO.writeFile("OPENWPM_STARTUP_SUCCESS.txt", "");
}

main();
