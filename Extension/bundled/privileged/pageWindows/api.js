"use strict";

// A block, because the API scripts of an extension share one lexical scope.
{
  /** Window global -> whether it was opened as the top of its tab. */
  const liveWindows = new Map();
  /** The ids of the content processes that pages have run in. */
  let pageProcesses = new Set();

  const ACTIVATING = Ci.nsIServiceWorkerInfo.STATE_ACTIVATING;

  // In ms. Firefox waits 1 s, but a busy host is slower.
  const MAX_UPDATE_DELAY = 2000;
  /** The documents of pages that have just closed: `{ principal, url, time }`. */
  let recentDocuments = [];

  function getRegistrations() {
    const registrations = Cc["@mozilla.org/serviceworkers/manager;1"]
      .getService(Ci.nsIServiceWorkerManager)
      .getAllRegistrations();
    return Array.from({ length: registrations.length }, (_, i) =>
      registrations.queryElementAt(i, Ci.nsIServiceWorkerRegistrationInfo),
    );
  }

  /**
   * How many closed documents may still cause an update check of their service
   * worker. Firefox requests its script 1 s after the navigation, and again 1 s
   * after the load. Nothing shows the timer.
   */
  function countUpdateChecks(all) {
    const oldest = Date.now() - MAX_UPDATE_DELAY;
    recentDocuments = recentDocuments.filter(({ time }) => time > oldest);
    return recentDocuments.filter(({ principal, url }) =>
      all.some(
        ({ activeWorker, scope, principal: owner }) =>
          activeWorker && url.startsWith(scope) && owner.equals(principal),
      ),
    ).length;
  }

  /**
   * How many processes of closed pages Firefox could still give to another page,
   * which a script that does not end would keep from loading.
   */
  function countProcesses(endUnused) {
    if (endUnused) {
      // Firefox keeps them for a while (dom.ipc.processReuse.unusedGraceMs).
      Services.ppmm.releaseCachedProcesses();
    }
    const inUse = new Set(
      [...liveWindows.keys()].map(({ domProcess }) => domProcess?.childID),
    );
    const alive = ChromeUtils.getAllDOMProcesses().map(
      ({ childID }) => childID,
    );
    pageProcesses = new Set(alive.filter((id) => pageProcesses.has(id)));
    return [...pageProcesses].filter((id) => !inUse.has(id)).length;
  }

  function isPage(windowGlobal) {
    const principal = windowGlobal.documentPrincipal;
    if (
      principal.isSystemPrincipal ||
      principal.addonPolicy ||
      // Firefox preloads its own pages, such as about:newtab, and keeps them.
      principal.schemeIs("about")
    ) {
      return false;
    }
    // The tab that waits for the next visit. The about:blank of a page has the
    // principal of its opener or, if that is opaque, one with a precursor.
    const isEmptyTab =
      principal.isNullPrincipal &&
      !principal.precursorPrincipal &&
      liveWindows.get(windowGlobal) &&
      windowGlobal.documentURI?.spec === "about:blank";
    return !isEmptyTab;
  }

  this.pageWindows = class extends ExtensionAPI {
    getAPI(context) {
      return {
        pageWindows: {
          async count(endUnusedProcesses) {
            const registrations = getRegistrations();
            const windows = [...liveWindows.keys()].filter(isPage).length;
            return {
              windows,
              processes: windows ? 0 : countProcesses(endUnusedProcesses),
              updateChecks: countUpdateChecks(registrations),
              // Between the request for its script and its first event, a new
              // worker shows no other sign of life.
              workerSetups: registrations.filter(
                ({ evaluatingWorker, installingWorker, activeWorker }) =>
                  evaluatingWorker ||
                  installingWorker ||
                  activeWorker?.state === ACTIVATING,
              ).length,
              // Firefox creates the worker once it has stored the script.
              newRegistrations: registrations
                .filter(
                  (registration) =>
                    !registration.evaluatingWorker &&
                    !registration.installingWorker &&
                    !registration.waitingWorker &&
                    !registration.activeWorker,
                )
                .map(({ principal, scope }) => `${principal.origin} ${scope}`),
            };
          },

          onChanged: new ExtensionCommon.EventManager({
            context,
            name: "pageWindows.onChanged",
            register: (fire) => {
              const onCreated = (windowGlobal) => {
                const isTop = !windowGlobal.browsingContext?.parent;
                liveWindows.set(windowGlobal, isTop);
                if (isPage(windowGlobal)) {
                  pageProcesses.add(windowGlobal.domProcess?.childID);
                  fire.async();
                }
              };
              const onDestroyed = (windowGlobal) => {
                if (isPage(windowGlobal)) {
                  const now = Date.now();
                  recentDocuments = recentDocuments.filter(
                    ({ time }) => time > now - MAX_UPDATE_DELAY,
                  );
                  recentDocuments.push({
                    principal: windowGlobal.documentStoragePrincipal,
                    url: windowGlobal.documentURI?.spec ?? "",
                    time: now,
                  });
                  fire.async();
                }
                liveWindows.delete(windowGlobal);
              };
              Services.obs.addObserver(onCreated, "window-global-created");
              Services.obs.addObserver(onDestroyed, "window-global-destroyed");
              return () => {
                Services.obs.removeObserver(onCreated, "window-global-created");
                Services.obs.removeObserver(
                  onDestroyed,
                  "window-global-destroyed",
                );
                liveWindows.clear();
                recentDocuments = [];
                pageProcesses.clear();
              };
            },
          }).api(),
        },
      };
    }
  };
}
