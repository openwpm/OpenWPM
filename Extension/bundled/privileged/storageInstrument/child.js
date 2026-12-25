"use strict";

this.storageInstrument = class extends ExtensionAPI {
  getAPI() {
    return {
      storageInstrument: {
        sha256(buffer) {
          const bytes = new Uint8Array(buffer);
          const hash = Cc["@mozilla.org/security/hash;1"].createInstance(
            Ci.nsICryptoHash,
          );
          hash.init(Ci.nsICryptoHash.SHA256);
          hash.update(bytes, bytes.length);
          return Array.from(hash.finish(false), (char) =>
            char.charCodeAt(0).toString(16).padStart(2, "0"),
          ).join("");
        },
      },
    };
  }
};
