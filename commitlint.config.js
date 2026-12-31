module.exports = {
  extends: ['@commitlint/config-conventional'],
  rules: {
    // The preset's types, plus `release` for release commits.
    'type-enum': [2, 'always', [
      'build', 'chore', 'ci', 'docs', 'feat', 'fix', 'perf', 'refactor',
      'release', 'revert', 'style', 'test',
    ]],
  },
};
