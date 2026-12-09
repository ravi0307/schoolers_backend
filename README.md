# Schoolers — Microservices Architecture

This is the monolith backend (`schoolers_backend.zip`) rebuilt as 15
independent FastAPI microservices — one per module from `FASTAPI_MODULES.md`
— plus an API gateway and a single shared config package. **The frontend
(`schoolers_frontend.zip`) needs zero changes** — it still talks to one URL
(`http://localhost:8000/api/v1`), which is now the gateway instead of the
monolith.

## The "common config in a local folder" requirement

`common/` is a plain local Python package — no pip publishing, no remote
config service. Every one of the 15 services and the gateway does
`from common.config import settings`. That works regardless of which
service's directory the process is run from, because `common/config.py`
resolves its `.env` file by its own file location, not the caller's cwd:

```python
COMMON_DIR = Path(__file__).resolve().parent
ENV_FILE = COMMON_DIR / ".env"
```

So there is exactly **one** `.env` file, living at `common/.env`, and every
service — no matter where it's launched from — reads the same
`DATABASE_URL`, `JWT_SECRET_KEY`, CORS settings, and service registry from
it. Change a value once, every service picks it up.

`common/` also holds the shared SQLAlchemy models, JWT/security helpers,
auth dependencies, RBAC permission table, and exception types — anything
that would otherwise be copy-pasted across 15 services.

## Layout

```
schoolers/
├── common/                    # the ONE shared package + ONE shared .env
│   ├── .env                    # <- single config source for every service
│   ├── config.py
│   ├── database.py
│   ├── security.py
│   ├── dependencies.py
│   ├── permissions.py
│   ├── exceptions.py
│   ├── enums.py
│   └── models.py                # SQLAlchemy models (shared schema, see note below)
├── gateway/                    # single public entry point, port 8000
│   └── main.py                  # proxies /api/v1/* to the right service by path
├── services/
│   ├── auth_service/            (port 8001)
│   ├── schools_service/         (port 8002)
│   ├── academics_service/       (port 8003)
│   ├── people_service/          (port 8004)
│   ├── attendance_service/      (port 8005)
│   ├── marks_service/           (port 8006)
│   ├── timetable_service/       (port 8007)
│   ├── transport_service/       (port 8008)
│   ├── leave_service/           (port 8009)
│   ├── communication_service/   (port 8010)
│   ├── barter_service/          (port 8011)
│   ├── activities_service/      (port 8012)
│   ├── website_service/         (port 8013)
│   ├── notifications_service/   (port 8014)
│   └── reports_service/         (port 8015)
├── docker-compose.yml          # full stack incl. Postgres, one command
├── run_all.sh                   # local dev: launches everything without Docker
└── FASTAPI_MODULES.md            # original module-by-module design doc
```

Each `services/<name>_service/` is a **complete, independent FastAPI app**:
its own `main.py`, `router.py`, `schemas.py`, and `service.py`/`repository.py`,
its own `requirements.txt`, its own `Dockerfile`. It imports nothing from
any other service — only from `common`.

### Why one shared database, not one-per-service

"True" microservices often get a database each. That's deliberately **not**
done here: `attendance`, `marks`, and `timetable` all have foreign keys into
`students`/`classes`/`teachers` (owned by `people`/`academics`), and
`reports` reads across nearly everything. Splitting the DB would mean
either duplicating that data everywhere or adding synchronous cross-service
calls for every query — a real cost for no benefit at this stage. Each
service still owns its own code, its own process, its own deployment
lifecycle, and could migrate to its own DB later if it ever needs to; they
just currently share one Postgres instance and one schema, which is a very
common and pragmatic middle ground.

## Run it locally (no Docker)

```bash
cd schoolers
./run_all.sh
```

This starts all 15 services + the gateway, each reading `common/.env`.
Check what's up:
```bash
curl http://localhost:8000/health/services
```

## Run backend checks

The repository includes dependency-free contract tests covering all 15
microservices, gateway routing, database migration requirements, timetable
entry fields, broadcast fields, Python compilation, and merge-marker
detection:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
python -m compileall -q common gateway services
```

The GitHub Actions workflow runs both commands on every push and pull
request. A failing test or compilation error makes the check fail and
reports the failing application/file in the build logs.

## Run it with Docker Compose

```bash
cd schoolers
COMPOSE_PARALLEL_LIMIT=1 docker compose up --build
```

Spins up Postgres (seeded from `../schoolers_schema_and_data.sql`), all 15
services, and the gateway on port 8000. *(Note: Docker wasn't available in
the sandbox this was built in, so the compose file and Dockerfiles are
carefully constructed and YAML-validated, but not build-tested end-to-end —
the `run_all.sh` path below is the one that's actually been proven working.)*

`COMPOSE_PARALLEL_LIMIT=1` builds images one at a time, avoiding Docker
Desktop running out of memory while 15 `pip install` processes run
concurrently. The root `.dockerignore` also excludes local virtual
environments and caches from every build context.

### Internal service transport

The gateway forwards `Authorization` headers to internal services, so those
hops must stay inside a deployment-controlled boundary. In Compose, only the
gateway publishes a port; every service (including `people_service`) stays on
the private Compose network. Do not publish service ports in production. If a
gateway-to-service hop leaves that network — a separate host, a shared or VPN
segment, or any externally reachable service URL — enable TLS on that hop and
switch its `SERVICE_HOSTS` entry to `https://...` before forwarding credentials.
This applies to every service that receives a forwarded token, not only
`people_service`.

## What's been verified end-to-end

Using `run_all.sh`'s exact launch pattern, tested live:
- Login through the gateway → routed to `auth_service`, returns a JWT
  (including `linked_person_id`)
- That JWT, issued by `auth_service`, accepted by `people_service` and
  `attendance_service` independently — proving the shared-secret JWT
  verification works with **no inter-service call** needed to validate a
  token
- A parent's own child data correctly fetched cross-service
  (`people_service`)
- RBAC still enforced correctly per-service (a parent's token correctly
  gets `403` from an admin-only endpoint on `schools_service`)
- Gateway returns a clean `503` when a request targets a service that
  isn't running, and a clean `404` for a path with no registered service —
  neither hangs nor crashes the gateway

The 15-service split was also import-tested individually (every
`main.py` boots without error), and generated directly from the monolith's
already-tested module code — the business logic didn't change, only how
it's deployed and run.

## Gateway routing table

The gateway forwards by the first path segment after `/api/v1/`. Most
services own a segment matching their name; a few own multiple, since their
original router had no single path prefix:

| Path segment(s) | Service |
|---|---|
| `auth` | auth_service |
| `schools` | schools_service |
| `classes`, `subjects`, `periods`, `holidays` | academics_service |
| `teachers`, `staff`, `parents`, `students` | people_service |
| `attendance` | attendance_service |
| `marks` | marks_service |
| `timetable` | timetable_service |
| `routes` | transport_service |
| `leave` | leave_service |
| `broadcasts` | communication_service |
| `media` (school photo/video gallery) | media_service |
| `barter` | barter_service |
| `activities` | activities_service |
| `website`, `public` (public site pages) | website_service |
| `notifications` | notifications_service |
| `reports` | reports_service |

## Parent Barter deployment

Run `db-migration-parent-barter.sql` (mirrored at the end of
`db-migrations.sql`) before enabling the parent Barter UI. Listing photos are
stored by `barter_service` under `UPLOAD_LOCAL_PATH`; Compose mounts the named
`barter_media` volume at `/srv/barter-media` so a container rebuild does not
orphan the database's image records. `docker-compose.override.yml` binds the
same target to the local host image directory for development. Any non-Compose
deployment must provide equivalent persistent storage or move uploads to
object storage.

When upgrading an existing deployment, copy each school's
`<school-id>-<school-name-slug>/images/` directory from the previous upload root
into the `barter_media` volume at the same relative path **before** starting the
upgraded `barter_service`. Keep the directory names unchanged: the resolver
builds the path from the school ID and school-name slug. Skipping this step
leaves the migrated `barter_images` rows active but their photo requests return
`Image not found`.

## School uploads and support attachments

School logos, student documents and ticket attachments are stored under
`UPLOAD_LOCAL_PATH`. Compose mounts the named `schools_media` volume at
`/srv/schools-media` for both `schools_service` and `support_service`, so a
ticket's attachment bytes remain readable by the service that serves them.
`docker-compose.override.yml` binds the same target to the local host media
directory for development. A non-Compose deployment must provide equivalent
persistent storage (or object storage) shared by both services.

Set `PUBLIC_API_ORIGINS` to the public origin(s) the API is reached on (for
example `PUBLIC_API_ORIGINS=https://portal.example.com`) and use the same value
for `schools_service` and `support_service`. Without it, an absolute upload link
on a non-local gateway is treated as external: the original upload route stays
public and the support route refuses to rewrite it.

Compose interpolates `PUBLIC_API_ORIGINS` from the shell or from a Compose
`--env-file`, **not** from `common/.env` — an entry left unset there would
reach the containers as an empty string and mask the value pydantic would
otherwise load from `common/.env`. If the origin is configured only in
`common/.env`, pass that file to Compose explicitly:

```sh
docker compose --env-file common/.env -f docker-compose.yml up -d
# add -f docker-compose.override.yml after --env-file when using the override
```

or export `PUBLIC_API_ORIGINS` in the shell before `docker compose up`.

When upgrading an existing deployment, stage the previous uploads into the new
storage **before** replacing the old container, and keep uploads paused (the
app in maintenance, or the services stopped) from the final copy through the
container swap — otherwise files written between the copy and the swap are
lost. Pick the commands for the storage your deployment actually uses:

**Named-volume stack (`docker-compose.yml` only, no override).** Run the copy
through Compose so it lands in the project-scoped volume the services mount
(Docker prefixes a named volume with the Compose project name, so mounting the
bare `schools_media` name by hand writes to a different, empty volume). If the
old deployment kept uploads inside the container's writable layer rather than a
bind mount, export them with `docker cp` first:

```sh
# Only if uploads lived in the container layer, not a bind mount:
docker cp OLD_CONTAINER:/path/to/upload/root ./exported-uploads

docker compose -f docker-compose.yml run --rm --no-deps \
  -v /old/upload/root:/old-uploads:ro \
  -v /path/to/exported-uploads:/exported-uploads:ro \
  --entrypoint sh schools_service \
  -c 'cp -a /old-uploads/. /srv/schools-media/ && cp -an /exported-uploads/. /srv/schools-media/'
```

**Host-bind stack (`docker-compose.override.yml` active).** The override
replaces the named volume with a host directory as `UPLOAD_LOCAL_PATH`, so copy
into that host directory directly (the effective path is the override's
`UPLOAD_LOCAL_PATH` value, not `/srv/schools-media`):

```sh
cp -a /old/upload/root/. /host/media/path/
```

**Legacy flat files.** Preserve both the scoped layout
(`<school-id>-<slug>/documents|images|videos/`) *and* any legacy flat files:
old deployments stored some uploads directly in the upload root and others in
a sibling `images/` directory outside it. Copy the sibling directory's flat
files into the same destination without overwriting what the root copy brought
(`cp -an`). Stored URLs in the database keep pointing at both locations, and
the resolver still reads them; skipping this step leaves logos and ticket
attachments returning `File not found` after the upgrade.

**Verify by comparing, not by listing the destination.** A destination-only
`ls` succeeds even when the copy missed a source. Compare inventories and spot
check a known stored file through its existing URL:

```sh
diff <(cd /old/upload/root && find . | sort) <(cd /host/media/path && find . | sort)
# and fetch a known legacy logo's stored logo_url — it must still return 200
```

## Regenerating a service from the monolith

`generate_services.py` is what produced `services/` from the monolith's
`app/modules/`. If you update the monolith first and want to re-split it,
re-run that script — it rewrites `app.core.*`/`app.shared.*` imports to
`common.*` and flattens each module's internal imports automatically.
(Edit the `MONOLITH_MODULES` path at the top of the script to point at your
own monolith checkout first.)
