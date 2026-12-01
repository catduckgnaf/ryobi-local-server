# Fixtures

## `tti.tiwiconnect.com/`

A saved copy of the Ryobi (TTI) cloud web app at `tti.tiwiconnect.com`,
captured on 2024-03-22. It was kept in the separate
`catduckgnaf/Ryobi-local-http` repository, which is now archived; it lives
here so all of the local server's reference material is in one place.

The AngularJS sources (`modules/tc.webapp/js/services.js`,
`controllers.js` and `modules/tc.admin/js/`) show how the cloud app calls
the REST and WebSocket APIs, which is useful when mapping new attributes
or commands. Nothing in the server or the add-on loads these files, and no
test reads them yet.
