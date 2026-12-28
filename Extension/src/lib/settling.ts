import { runningHandlers } from "./data-receiver";
import type { OpenRequests } from "./open-requests";

// In ms. Firefox delays webRequest events by up to 250 ms.
const QUIET = 500;
const POLL_INTERVAL = 50;

/**
 * Service worker registrations without a worker -> the visit that was the first to
 * wait for them. Their script may never arrive.
 */
const newRegistrations = new Map<string, number | null>();
let currentVisitId: () => number | null = () => null;
let openRequests: OpenRequests;
let lastActivity = 0;
let lastSetups = 0;

/** That of an earlier visit does not hold up the current one. */
export const noteActivity = (visitId: number | null = null) => {
  if (!visitId || visitId === currentVisitId()) {
    lastActivity = performance.now();
  }
};

export const trackPages = (
  getVisitId: () => number | null,
  requests: OpenRequests,
) => {
  currentVisitId = getVisitId;
  openRequests = requests;
  browser.pageWindows.onChanged.addListener(() => {
    noteActivity();
  });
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
  // Only of this visit: one without an end would hold up every later visit.
  ...openRequests.openTypes(visitId).map((type) => `${type} request`),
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
