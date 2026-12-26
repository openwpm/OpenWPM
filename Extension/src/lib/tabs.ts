import { boolToInt } from "./string-utils";
import Tab = browser.tabs.Tab;
import Window = browser.windows.Window;

type TabDetails = Partial<Omit<Tab, "incognito"> & { incognito: number }>;

/**
 * Without the size and opener, which can change while the tab is open. So can
 * windowId, if the tab is moved: it is the window at the last lookup.
 */
const lastSeen = new Map<number, TabDetails>();

/** If the tab has closed since the event, what `lastSeen` has of it, if any. */
export const getTab = async (tabId: number): Promise<TabDetails> => {
  if (tabId < 0) {
    return { incognito: 0 };
  }
  try {
    const tab = await browser.tabs.get(tabId);
    const incognito = boolToInt(tab.incognito);
    const { windowId, cookieStoreId } = tab;
    lastSeen.set(tabId, { incognito, windowId, cookieStoreId });
    return { ...tab, incognito };
  } catch {
    return lastSeen.get(tabId) ?? {};
  }
};

/** Empty if the window has closed since the event. */
export const getWindow = async (
  windowId: number | undefined,
): Promise<Partial<Window>> => {
  if (windowId === undefined) {
    return {};
  }
  try {
    return await browser.windows.get(windowId);
  } catch {
    return {};
  }
};
