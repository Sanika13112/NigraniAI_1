# C10 Setup API (the Setup wizard's server side)

**Owner:** Member 1 · **Used by:** Member 4 (the wizard) · **Code:** `dashboard/consent_service/setup_api.py`,
routes in `server.py` · **Examples:** [examples/setup-draft.hotel.json](examples/setup-draft.hotel.json)

Every route is for the root user only, and only while the copy has no client yet (setup mode). On a copy that
is already set up they answer `400 {"error": "This system is already set up…"}`; Edit setup (versions and
rollback) comes next. Nothing here writes to the client's database. Connection settings are sent again with
each call that needs them and are never stored (demo copies with `NIGRANI_SETUP_WRITES_ENV=1` are the only
exception, at activation).

Errors are `400 {"error": "<plain sentence>"}`. Passwords and keys never appear in a reply.

## The routes, in wizard order

| Step | Route | Body | Reply |
|---|---|---|---|
| any | `GET /api/setup/state` | | The saved draft, the last scan (names only) and `done` |
| 1 | `GET /api/setup/templates` | | The industry templates |
| 2 | `POST /api/setup/test-db` | connection | `{ok, read_only, problems[], read_only_sql?}` |
| 3 | `POST /api/setup/discover` | connection + `template` | Tables, personal columns, links, people-table candidates, `reference` |
| 5 | `POST /api/setup/paths` | `{table, key, auth_link?}` | **New.** Suggested link paths to that kind of person |
| 8 | `GET /api/setup/log-status` | | Whether log lines are arriving |
| 9 | `GET /api/setup/events` | | **New.** The events detectors watch (see C7) |
| every | `PUT /api/setup/draft` | the draft | `{saved, problems[], baseline: {ok, issues[]}, rules_from}` |
| 10 | `POST /api/setup/dry-run` | connection | **New.** Every page's reads on the real data, and the page plan |
| 11 | `POST /api/setup/activate` | `{}` (demo: `{connection}`) | `{activated, client_dir, …}` |

**Connection:** `{"kind": "supabase", "url": "https://….supabase.co", "key": "…"}`, or
`{"kind": "postgres" | "mysql", "url": "postgresql://user:password@host:5432/db"}`.

## The draft

```json
{ "step": 10,
  "client": { "name": "Hotel Test", "template": "ecommerce", "singular": "Customer", "plural": "Customers", "db_kind": "supabase" },
  "entity_map": { "config_version": 2, "people": [...], "links": [...], "session_tables": [], "activity": [...], "personal_data": [...] },
  "consent": { "notice_version": "privacy_notice_version", "consented_at": "consented_at" },
  "events": { "list_viewed": "ADMIN_LIST_VIEWED" },
  "policy": { "purposes": [] }, "retention": { "rules": [] }, "log_mapping": { "source": "log_service" } }
```

- **`entity_map`** may be version 2 ([C6](C6-entity-map-v2.md): several kinds of people, paths of up to 4 hops,
  a category on each personal column) or version 1 (what today's wizard sends). A version 2 draft is activated as
  a version 2 `entity-map.json`. Either way it is checked as the service will load it, and every table and
  column it names, including each hop's `to`, must exist in the last scan.
- **`consent`**: where the main kind of person's consent is recorded. In version 1 drafts these may still
  come inside `entity_map.erasure`.
- **`events`**: the client's names for the events D5 and D7 watch (C7). An event left out keeps its
  detector off, with the reason shown in the page plan.
- **Rules:** built from the template (or the template's reference setup when the database matches it).
  For now the policy, retention and data map use the **first** kind of person. Consent activities are
  made from its one-hop links only, because two-hop links can't be expressed in the policy yet. Retention
  for every kind of person comes later.

## `POST /api/setup/paths`

```json
{ "table": "profiles", "key": "id" }
```
```json
{ "person": "profiles.id",
  "paths": [
    { "table": "bookings", "label": "Bookings", "hops": 1, "personal": true,
      "path": [ { "table": "bookings", "column": "user_id", "to": "profiles.id" } ] },
    { "table": "booking_guests", "label": "Booking guests", "hops": 2, "personal": true,
      "path": [ { "table": "booking_guests", "column": "booking_id", "to": "bookings.id" },
                { "table": "bookings", "column": "user_id", "to": "profiles.id" } ] } ] }
```

- **Where the paths come from:** every table that reaches the person through the scan's links (declared
  foreign keys, plus links guessed from column names such as `customer_id`). Each table gets its shortest
  path, in C6 form, ready to put in `links[].path`.
- **Order:** shortest paths first, then by table name.
- **Sign-in table:** with `auth_link` (`{"table", "id", "column"}`), paths that end at the person's sign-in
  table count too.
- **Not included:** the person's own table and the sign-in table, and tables only reached by leaving the
  person, such as rooms or room types.
- **In the wizard:** show the paths as suggestions. The admin picks the links, names them, and chooses
  `on_erasure`.

## `POST /api/setup/dry-run`

It takes the saved draft and runs each page's reads once on the real database, on a sample of 20 people
per kind. It keeps only counts.

```json
{ "ready": true, "problems": [],
  "checks": [
    { "id": "database", "page": "all", "ok": true, "text": "11 tables readable" },
    { "id": "people:customer", "page": "consent", "ok": true, "text": "23 customers in profiles" },
    { "id": "links:customer:guests_on_their_bookings", "page": "datamap", "ok": true,
      "text": "Guests on their bookings: 32 rows for 10 of the 20 sampled customers (2 hops)" },
    { "id": "erasure", "page": "retention", "ok": true,
      "text": "Erasure requests aren't recorded in the database: erasure tracking will be off" },
    { "id": "inactivity", "page": "retention", "ok": true, "text": "23 people checked for inactivity, 0 past the deadline" } ],
  "plan": { "...": "the page plan activation would give (C7), trigger \"activate\"" } }
```

- **`problems`:** set when the draft can't be activated yet, as from `PUT /api/setup/draft`. Then `checks`
  is empty and `plan` is `null`.
- **A failing check** (`ok: false`) is a finding, not an error. Its `text` gives the database's answer,
  for example a missing column or a login refused. The other checks still run. `ready` is true only when
  every check passed.
- **Row-level security:** a people table that has rows the login can't see fails with that reason.
- **Check ids:** `database`, `people:<person>`, `links:<person>:<label>`, `session_tables:…`,
  `activity:…`, `consent`, `erasure`, `inactivity`. `page` says which page the check stands for.
