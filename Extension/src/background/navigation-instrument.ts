import { DataReceiver, trackHandler } from "../lib/data-receiver";
import { incrementedEventOrdinal } from "../lib/extension-session-event-ordinal";
import { extensionSessionUuid } from "../lib/extension-session-uuid";
import { PendingNavigation } from "../lib/pending-navigation";
import { escapeString, escapeUrl } from "../lib/string-utils";
import { getTab, getWindow } from "../lib/tabs";
import { Navigation } from "../schema";
import {
  WebNavigationBaseEventDetails,
  WebNavigationOnBeforeNavigateEventDetails,
  WebNavigationOnCommittedEventDetails,
} from "../types/browser-web-navigation-event-details";

export const transformWebNavigationBaseEventDetailsToOpenWPMSchema = async (
  crawlID: number,
  details: WebNavigationBaseEventDetails,
): Promise<Navigation> => {
  const tab = await getTab(details.tabId);
  const window = await getWindow(tab.windowId);
  const navigation: Navigation = {
    browser_id: crawlID,
    incognito: tab.incognito,
    extension_session_uuid: extensionSessionUuid,
    process_id: details.processId,
    window_id: tab.windowId,
    tab_id: details.tabId,
    tab_opener_tab_id: tab.openerTabId,
    frame_id: details.frameId,
    window_width: window.width,
    window_height: window.height,
    window_type: window.type,
    tab_width: tab.width,
    tab_height: tab.height,
    tab_cookie_store_id: tab.cookieStoreId && escapeString(tab.cookieStoreId),
    uuid: crypto.randomUUID(),
    url: escapeUrl(details.url),
  };
  return navigation;
};

export class NavigationInstrument {
  public static navigationId(tabId: number, frameId: number): string {
    return `${tabId}-${frameId}`;
  }
  private readonly dataReceiver: DataReceiver;
  private pendingNavigations: {
    [navigationId: string]: PendingNavigation;
  } = {};

  constructor(dataReceiver: DataReceiver) {
    this.dataReceiver = dataReceiver;
  }

  public run(crawlID: number) {
    const onBeforeNavigate = async (
      details: WebNavigationOnBeforeNavigateEventDetails,
    ) => {
      const navigationId = NavigationInstrument.navigationId(
        details.tabId,
        details.frameId,
      );
      const pendingNavigation = this.instantiatePendingNavigation(navigationId);
      const eventOrdinal = incrementedEventOrdinal();
      const navigation: Navigation =
        await transformWebNavigationBaseEventDetailsToOpenWPMSchema(
          crawlID,
          details,
        );
      navigation.before_navigate_event_ordinal = eventOrdinal;
      navigation.before_navigate_time_stamp = new Date(
        details.timeStamp,
      ).toISOString();
      pendingNavigation.resolveOnBeforeNavigateEventNavigation(navigation);
    };
    browser.webNavigation.onBeforeNavigate.addListener((details) =>
      trackHandler(
        this.dataReceiver,
        "onBeforeNavigate",
        onBeforeNavigate(details),
      ),
    );
    const onCommitted = async (
      details: WebNavigationOnCommittedEventDetails,
    ) => {
      const visitId = this.dataReceiver.getVisitId();
      const navigationId = NavigationInstrument.navigationId(
        details.tabId,
        details.frameId,
      );
      // Before the first await, after which it may be the next navigation's.
      const pendingNavigation = this.getPendingNavigation(navigationId);
      delete this.pendingNavigations[navigationId];
      const eventOrdinal = incrementedEventOrdinal();
      const navigation: Navigation =
        await transformWebNavigationBaseEventDetailsToOpenWPMSchema(
          crawlID,
          details,
        );
      navigation.transition_qualifiers = escapeString(
        JSON.stringify(details.transitionQualifiers),
      );
      navigation.transition_type = escapeString(details.transitionType);
      navigation.parent_frame_id = details.parentFrameId;
      navigation.committed_event_ordinal = eventOrdinal;
      navigation.committed_time_stamp = new Date(
        details.timeStamp,
      ).toISOString();

      // include attributes from the corresponding onBeforeNavigation event
      if (pendingNavigation) {
        pendingNavigation.resolveOnCommittedEventNavigation(navigation);
        const resolved = await pendingNavigation.resolvedWithinTimeout(1000);
        if (resolved) {
          const onBeforeNavigateEventNavigation =
            await pendingNavigation.onBeforeNavigateEventNavigation;
          navigation.before_navigate_event_ordinal =
            onBeforeNavigateEventNavigation.before_navigate_event_ordinal;
          navigation.before_navigate_time_stamp =
            onBeforeNavigateEventNavigation.before_navigate_time_stamp;
        }
      }

      this.dataReceiver.saveRecord("navigations", navigation, visitId);
    };
    browser.webNavigation.onCommitted.addListener((details) =>
      trackHandler(this.dataReceiver, "onCommitted", onCommitted(details)),
    );
  }

  private instantiatePendingNavigation(
    navigationId: string,
  ): PendingNavigation {
    const pendingNavigation = new PendingNavigation();
    this.pendingNavigations[navigationId] = pendingNavigation;
    return pendingNavigation;
  }

  private getPendingNavigation(
    navigationId: string,
  ): PendingNavigation | undefined {
    return this.pendingNavigations[navigationId];
  }
}
