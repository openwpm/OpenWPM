const defaultConfig = {
  // Global options:
  sourceDir: "./bundled/",
  artifactsDir: "./dist/",
  ignoreFiles: [".DS_Store"],
  // Command options:
  build: {
    overwriteDest: true,
  },
  run: {
    firefox: process.env.FIREFOX_BINARY || "firefoxdeveloperedition",
    browserConsole: true,
    startUrl: ["about:debugging"],
    pref: [
      "extensions.experiments.enabled=true",
      // Needed by the experiment APIs, see openwpm/deploy_browsers/deploy_firefox.py
      "security.allow_unsafe_subscript_loads=true",
    ],
  },
};

module.exports = defaultConfig;
