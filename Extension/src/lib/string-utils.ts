export function encode_utf8(s: string) {
  return unescape(encodeURIComponent(s));
}

export const escapeString = function (str: unknown): string {
  // Convert to string if necessary
  const asString = typeof str === "string" ? str : String(str);

  return encode_utf8(escapeLoneSurrogates(asString));
};

/** Writes lone surrogates, which UTF-8 cannot encode, out as `\\uXXXX`. */
export const escapeLoneSurrogates = (str: string): string =>
  str.replace(
    /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g,
    (unit) => "\\u" + unit.charCodeAt(0).toString(16),
  );

export function escapeUrl(url: string, stripDataUrlData?: boolean): string;
export function escapeUrl(
  url: string | undefined,
  stripDataUrlData?: boolean,
): string | undefined;
export function escapeUrl(
  url: string | undefined,
  stripDataUrlData: boolean = true,
) {
  if (url === undefined) {
    return undefined;
  }
  url = escapeString(url);
  // data:[<mediatype>][;base64],<data>
  if (
    url.substr(0, 5) === "data:" &&
    stripDataUrlData &&
    url.indexOf(",") > -1
  ) {
    url = url.substr(0, url.indexOf(",") + 1) + "<data-stripped>";
  }
  return url;
}

// Base64 encoding, found on:
// https://stackoverflow.com/questions/12710001/how-to-convert-uint8-array-to-base64-encoded-string/25644409#25644409
export const Uint8ToBase64 = function (u8Arr: Uint8Array) {
  const CHUNK_SIZE = 0x8000; // arbitrary number
  let index = 0;
  const length = u8Arr.length;
  let result = "";
  let slice: Uint8Array;
  while (index < length) {
    slice = u8Arr.subarray(index, Math.min(index + CHUNK_SIZE, length));
    result += String.fromCharCode(...slice);
    index += CHUNK_SIZE;
  }
  return btoa(result);
};

export const boolToInt = function (bool: boolean) {
  return bool ? 1 : 0;
};
