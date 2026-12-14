# Production deployment

WatchDoggo is a Flask WSGI application. The supported entry point is
`wsgi:application`; set `SERVICES_CONFIG_PATH` and `SERVICE_LOG_PATH` to
absolute paths that are readable or writable by the application account.
Copy `.env.dist` to `.env` or configure the same values through the service
manager. Files containing secrets should be readable only by the service user.
The application loads `.env` as UTF-8 and does not override variables already
provided by the process manager. Production startup requires a non-empty
`SECRET_KEY`; it has no insecure built-in default.

Use Python 3.10 or later, install `requirements.txt`, and run from the project
directory. `config/services.json` is validated at startup; a missing or
unreadable file stops startup with the resolved path in the error message.
The Flask instance directory holds the default log, SQLite status snapshot,
poller lock, and Web Push subscriptions. Ensure the WSGI user can write there
or set `SERVICE_LOG_PATH`, `STATUS_DB_PATH`, `STATUS_POLLER_LOCK_PATH`, and
`SUBSCRIPTIONS_FILE` to writable locations.

## Apache with mod_wsgi

Install Apache's mod_wsgi module for the same Python version as the virtual
environment. Enable the module and configure a daemon process in the virtual
host; replace the example paths and host name for the installation.

```apache
WSGIDaemonProcess watch-doggo \
    python-home=/opt/leadconduit-monitor/venv \
    python-path=/opt/leadconduit-monitor \
    processes=1 threads=8 \
    lang=en_US.UTF-8 locale=en_US.UTF-8
WSGIProcessGroup watch-doggo
WSGIApplicationGroup %{GLOBAL}
WSGIRestrictEmbedded On
WSGIScriptAlias / /opt/leadconduit-monitor/wsgi.py

<Directory /opt/leadconduit-monitor>
    <Files wsgi.py>
        Require all granted
    </Files>
</Directory>

Alias /static/ /opt/leadconduit-monitor/app/static/
<Directory /opt/leadconduit-monitor/app/static>
    Require all granted
</Directory>
```

Use a threaded MPM and enough daemon threads for concurrent dashboard and API
requests. The SQLite database and lock file coordinate status snapshots and a
single poller across local WSGI processes. All processes must share the same
local instance directory and lock/database paths; SQLite WAL is not supported
on network filesystems. `WSGIRestrictEmbedded On` prevents accidental
initialization in Apache's embedded process. For UTF-8 environment values, use
a UTF-8 locale available on the host and keep `.env` encoded as UTF-8.

Static assets can be served by Apache's `Alias` as above or by Flask's static
route. Ensure `/static/` maps to the repository's `app/static/` directory.
The root `/service-worker.js` endpoint is served by Flask and must not be
rewritten to a stale copy.

After changing WSGI configuration, run `apachectl configtest` and gracefully
reload Apache. The application registers shutdown cleanup for its poller when
the WSGI process exits.

## Nginx with Gunicorn

Install the requirements in a virtual environment and use the checked-in
systemd unit as a starting point. Configure `/etc/watch-doggo.env` with
deployment-specific values, for example:

```dotenv
FLASK_ENV=production
SECRET_KEY=replace-with-a-random-secret
SERVICES_CONFIG_PATH=/opt/leadconduit-monitor/config/services.json
SERVICE_LOG_PATH=/var/log/watch-doggo/service.log
VAPID_PUBLIC_KEY=
VAPID_PRIVATE_KEY=
VAPID_CLAIM_SUB=
```

Keep that file owned by root and readable by the service account only as
needed. Create the log directory and grant the service account write access.
The unit binds Gunicorn to loopback and uses one worker with eight request
threads. Additional workers are supported when they share the same host-local
SQLite database and poller lock paths; choose worker/thread counts based on
available resources and request load.

The Nginx sample proxies dynamic requests to Gunicorn and serves `/static/`
from `app/static/`. It disables proxy buffering and compression on proxied
responses, which is safe for streaming responses if introduced later. This
WatchDoggo version uses REST polling and does not currently expose an SSE
stream.

Validate changes with `nginx -t`, then restart the systemd service and reload
Nginx. Check `/health` after startup.

## Logging and rotation

WatchDoggo uses `WatchedFileHandler`, which cooperates with external log
rotation across WSGI processes. Do not use Python's per-process rotating file
handler. Configure logrotate to rename the active log and create a replacement file
owned by the service account with mode `0600`; `WatchedFileHandler` detects the
inode replacement. Avoid truncating a shared log while the process is writing.

## Troubleshooting

- **HTTP 500 at startup:** inspect `journalctl -u leadconduit-monitor` or the
  Apache error log. Check that the venv contains `requirements.txt`, the WSGI
  target is `wsgi:application`, and the config/log paths are accessible.
- **UTF-8 or `.env` startup errors:** save `.env` as UTF-8, configure a UTF-8
  locale for mod_wsgi, and check that path and environment values are not
  encoded with the system's legacy locale.
- **Missing static assets or icons:** request
  `/static/icons/icon-192.png` and `/static/manifest.webmanifest` directly.
  Confirm Apache's `Alias` or Nginx's `alias` points to `app/static/`; check
  path permissions and the browser network panel.
- **Old dashboard after upgrade:** hard-refresh after deployment. The app
  versions its template asset URLs, sends no-store headers for the dashboard
  and worker, unregisters the old `/static/` worker, and activates the root
  worker to remove previous `watchdoggo-*` caches. If a browser still shows
  stale content, remove the site's old service-worker registration and reload.
- **Database permission errors:** ensure the instance directory or configured
  `STATUS_DB_PATH` parent is writable by the WSGI user. Keep SQLite WAL files
  on a local filesystem and verify all workers use the same path.
- **No live update/SSE stream:** the current dashboard refreshes over
  `/api/status`; there is no SSE endpoint in this version. Check that proxy
  timeouts and routing allow ordinary API requests.
- **Web Push unavailable:** Web Push is optional. Configure a valid VAPID
  public/private key pair and claim when needed. Missing keys disable push
  subscription without affecting monitoring; users must explicitly enable
  notifications in the dashboard. Never expose the private key in diagnostics.

