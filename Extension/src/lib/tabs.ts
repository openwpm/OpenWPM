import { boolToInt } from "./string-utils";
import Tab = browser.tabs.Tab;
import Window = browser.windows.Window;

type TabDetails = Partial<Omit<Tab, "incognito"> & { incognito: number }>;

/** Empty if the tab has closed since the event. */
export const getTab = async (tabId: number): Promise<TabDetails> => {
  if (tabId < 0) {
    return { incognito: 0 };
  }
  try {
    const tab = await browser.tabs.get(tabId);
    return { ...tab, incognito: boolToInt(tab.incognito) };
  } catch {
    return {};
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
