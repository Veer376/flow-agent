# Repository guardrails

- Keep one canonical implementation file per component. Do not create version-suffixed source files such as `background-v132.js` to force browser/service-worker reloads or bypass caches.
- Fix cache, service-worker, extension reload, or migration behavior explicitly in configuration/lifecycle code instead of changing source filenames.
- Temporary compatibility shims are allowed only for a concrete external compatibility requirement, must delegate to the canonical implementation, and should be removed once the migration is complete.
