import { runningHandlers } from "./data-receiver";
import { isFromExtension } from "./is-from-extension";
import { goesToServiceWorker } from "./open-requests";

// In ms. Firefox delays webRequest events by up to 250 ms.
const QUIET = 500;
const POLL_INTERVAL = 50;

/** Request id -> its type and first visit, until the request ends. */
const openRequests = new Map<
  string,
  { type: string; visitId: number | null; isOpen: boolean }
>();
/**
 * Service worker registrations without a worker -> the visit that was the first to
 * wait for them. Their script may never arrive.
 */
const newRegistrations = new Map<string, number | null>();
let currentVisitId: () => number | null = () => null;
let lastActivity = 0;
let lastSetups = 0;

/** That of an earlier visit does not hold up the current one. */
export const noteActivity = (visitId: number | null = null) => {
  if (!visitId || visitId === currentVisitId()) {
    lastActivity = performance.now();
  }
};

export const trackPages = (
  filter: browser.webRequest.RequestFilter,
  getVisitId: () => number | null,
) => {
  currentVisitId = getVisitId;
  browser.pageWindows.onChanged.addListener(() => {
    noteActivity();
  });

  const { onBeforeRequest, onBeforeRedirect, onCompleted, onErrorOccurred } =
    browser.webRequest;
  onBeforeRequest.addListener((details) => {
    if (isFromExtension(details)) {
      return;
    }
    // The next hop of a redirect can come during a later visit.
    const { visitId } = openRequests.get(details.requestId) ?? {
      visitId: getVisitId(),
    };
    openRequests.set(details.requestId, {
      type: details.type,
      visitId,
      isOpen: true,
    });
    noteActivity(visitId);
  }, filter);
  const close = ({ requestId }: { requestId: string }) => {
    const request = openRequests.get(requestId);
    if (request) {
      noteActivity(request.visitId);
      openRequests.delete(requestId);
    }
  };
  onBeforeRedirect.addListener((details) => {
    const request = openRequests.get(details.requestId);
    if (goesToServiceWorker(details)) {
      close(details);
    } else if (request) {
      noteActivity(request.visitId);
      request.isOpen = false; // Nothing more comes if it leads to e.g. mailto:
    }
  }, filter);
  onCompleted.addListener(close, filter);
  onErrorOccurred.addListener(close, filter);
};

const forgetEndedRedirects = (visitId: number | null) => {
  for (const [requestId, request] of openRequests) {
    if (!request.isOpen && request.visitId !== visitId) {
      openRequests.delete(requestId);
    }
  }
};

/** Notes when a worker has been set up: it can go on without a sign at first. */
const noteSetups = (count: number) => {
  if (count < lastSetups) {
    noteActivity();
  }
  lastSetups = count;
};

const updateNewRegistrations = (present: string[]) => {
  for (const registration of newRegistrations.keys()) {
    if (!present.includes(registration)) {
      newRegistrations.delete(registration);
    }
  }
  for (const registration of present) {
    if (!newRegistrations.has(registration)) {
      newRegistrations.set(registration, currentVisitId());
    }
  }
};

const stillOpen = (
  counts: Awaited<ReturnType<typeof browser.pageWindows.count>>,
  visitId: number | null,
) => [
  ...Array<string>(counts.windows).fill("window"),
  ...Array<string>(counts.updateChecks).fill("service worker update check"),
  ...Array<string>(counts.workerSetups).fill("service worker setup"),
  ...[...newRegistrations.values()]
    .filter((firstVisitId) => firstVisitId === visitId)
    .map(() => "service worker registration"),
  ...[...openRequests.values()]
    // One without an end would hold up every later visit.
    .filter((request) => request.isOpen && request.visitId === visitId)
    .map(({ type }) => `${type} request`),
  ...runningHandlers().map((event) => `${event} handler`),
];

const hasBeenQuiet = (open: string[] = []) =>
  !open.length && performance.now() >= lastActivity + QUIET;

/**
 * Waits until the closed pages of a visit have no window, process, request or
 * event handler left and nothing has happened for a while, at most `timeout` ms.
 *
 * @returns what is still open, by kind
 */
export const settled = async (visitId: number | null, timeout: number) => {
  const deadline = performance.now() + timeout;
  forgetEndedRedirects(visitId);
  noteActivity(); // Events of the closing may still be on their way.
  let isQuiet = false;
  for (;;) {
    // Else a new request could lose its response with its process.
    isQuiet &&= hasBeenQuiet();
    // Answered after all events and records that Firefox has already sent here,
    // however late this page is in handling them.
    const counts = await browser.pageWindows.count(isQuiet);
    updateNewRegistrations(counts.newRegistrations);
    noteSetups(counts.newRegistrations.length + counts.workerSetups);
    const open = stillOpen(counts, visitId);
    const now = performance.now();
    const quietAt = lastActivity + QUIET;
    const wasQuiet = isQuiet;
    isQuiet = hasBeenQuiet(open);
    if (isQuiet && wasQuiet && !counts.processes) {
      return open;
    }
    if (now >= deadline) {
      open.push(...Array<string>(counts.processes).fill("content process"));
      return open.length ? open : ["recent activity"];
    }
    const next = open.length || isQuiet ? now + POLL_INTERVAL : quietAt;
    await new Promise((resolve) => {
      setTimeout(resolve, Math.min(next, deadline) - now);
    });
  }
};
