# Contributing to marotte

## Kept copies

- `static-src/legacy-ui/` copies widgets that `@cplieger/ui` dropped after 1.2.0-dev.7, and marotte's interface still runs on them. A change there is a bug fix only, because the move to the package's new widgets deletes the folder in one change.
- `static-src/tabs-drag.ts` twins the tab drag code of `@cplieger/web-terminal-ui`, `src/features/tabs/strip.ts` and `index.ts`, at the version `static-src/package-lock.json` pins. A shared module would add a runtime dependency to every app that embeds the terminal.
- Keep the twin's names and constants equal to its source. Change a marked declaration in web-terminal-ui first, then here with the version bump, since CI compares it with the pinned `strip.ts`. The twin stays until the maintainer retires it.
- A declaration that equals its source carries a `copy-of:` comment naming that source, and CI compares the two. A fix in `static-src/legacy-ui/` that changes such a declaration deletes its comment, or CI fails.
