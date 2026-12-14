# Migration to WatchDoggo 2.0

1. Back up `config/services.json`, `.env` or the service-manager environment
   file, and any existing push-subscription data.
2. Deploy the new application files and reinstall dependencies with
   `pip install -r requirements.txt`. Gunicorn is included for the
   Nginx/Gunicorn architecture; Apache deployments must install a compatible
   system mod_wsgi module separately.
3. Set `SERVICES_CONFIG_PATH` and `SERVICE_LOG_PATH` to absolute paths. Ensure
   the application user can read the configuration and write its log and
   instance/subscription directories. Save environment files as UTF-8.
4. Change Gunicorn's WSGI target from `wsgi:app` to `wsgi:application`.
   Multiple workers are supported on one host when they share the same
   `STATUS_DB_PATH` and `STATUS_POLLER_LOCK_PATH`; SQLite WAL files must remain
   on local storage.
5. Restart or gracefully reload the WSGI service, then verify `/health`,
   `/static/icons/icon-192.png`, `/static/manifest.webmanifest`, and
   `/api/vapid-public-key`.
6. On first browser load, the updated root-scoped service worker replaces the
   old worker and removes WatchDoggo's previous caches. If an old interface
   remains, unregister the site's prior service worker in browser developer
   tools and hard-refresh.

The default SQLite status file is stored in the Flask instance directory. It
contains current snapshots only, not a persistent incident timeline.

VAPID settings are optional; leave them unset to disable Web Push. Existing
browser notification permission is retained by the browser. The application
does not request permission or subscribe automatically; users opt in from the
dashboard. Current service status snapshots are shared through SQLite, but the
application does not provide persistent incident history or an SSE endpoint.

