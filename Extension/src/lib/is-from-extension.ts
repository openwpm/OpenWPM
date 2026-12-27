/** The origin URL is the page's whole URL, which can contain any text. */
export const isFromExtension = ({ originUrl }: { originUrl?: string }) =>
  !!originUrl?.startsWith("moz-extension://");
