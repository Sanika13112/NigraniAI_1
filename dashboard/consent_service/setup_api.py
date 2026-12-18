"""The Setup wizard's backend (/api/setup/*, Shared contracts C5). Root user only; server.py routes here.

A client's admin connects their database, confirms what NigraniAI found and activates. Nothing here
writes to the client's database (connectors are read-only), and database secrets are never stored:
they arrive with test-db and discover only, and activation prints the .env lines to paste instead.

    GET  /api/setup/state       the saved draft: {step, client, entity_map, policy, retention, log_mapping, done}
    POST /api/setup/test-db     {kind, url | supabase_url + service_key} -> the connector's test() result
    POST /api/setup/discover    same body -> {tables, personal_columns, foreign_keys, principal_candidates}
    GET  /api/setup/templates   the industry templates
    PUT  /api/setup/draft       {step?, client, entity_map, policy, retention, log_mapping} -> {saved, baseline}
    POST /api/setup/activate    writes clients/<id>/ (client, entity map, log mapping, starting rule sets)
    GET  /api/setup/log-status  {source, last_line_at, lines_24h}

The draft lives in data/setup/draft.json (no secrets), the last discovery in data/setup/discover.json
(table and column names only, never values). Standard library only; drivers load inside connectors/.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import client_config
import dpdp_baseline
import pii_engine

DASHBOARD = Path(__file__).resolve().parent.parent
if str(DASHBOARD) not in sys.path:
    sys.path.insert(0, str(DASHBOARD))          # the connectors package lives in dashboard/connectors

SECRET_KEYS = re.compile(r"(url|key|password|secret|token|db_fields)", re.I)
NAME = client_config.NAME
KIND_LABEL = {  # pii_engine kinds -> the words the wizard shows
    "person_name": "name", "birth_date": "birth_date", "aadhaar": "government_id", "pan": "government_id",
    "passport": "government_id", "voter_id": "government_id", "city_state": "address", "free_text": "free_text",
}


class SetupError(ValueError):
    """A request the wizard should show to the admin (400)."""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- connecting (secrets only in memory)
def connector_settings(body: dict) -> dict:
    """The request's connection fields -> connectors.from_settings() keys. Accepts the plan's names
    (kind, url / supabase_url, service_key) and the wizard's form names (DB_URL, SUPABASE_URL, ...)."""
    if not isinstance(body, dict):
        raise SetupError("send the connection settings as a JSON object")
    low = {str(k).lower(): v for k, v in body.items()}
    kind = str(low.get("kind") or low.get("db_kind") or "").strip().lower()
    if kind not in client_config.DB_KINDS:
        raise SetupError("kind must be supabase, postgres or mysql")
    if kind == "supabase":
        url = str(low.get("supabase_url") or low.get("url") or "").strip()
        key = str(low.get("supabase_service_key") or low.get("service_key") or low.get("key") or "").strip()
        if not url.startswith("https://") or not key:
            raise SetupError("Supabase needs its https URL and a key")
        return {"DB_KIND": kind, "SUPABASE_URL": url, "SUPABASE_SERVICE_KEY": key}
    url = str(low.get("db_url") or low.get("url") or "").strip()
    scheme = "postgres" if kind == "postgres" else "mysql"
    if not url.startswith((scheme, "postgresql://") if kind == "postgres" else ("mysql://", "mysql+pymysql://")):
        raise SetupError(f"{kind} needs a connection URL like {'postgresql' if kind == 'postgres' else 'mysql'}://user:password@host:port/database")
    return {"DB_KIND": kind, "DB_URL": url}


def _connect(body):
    try:
        import connectors
    except ImportError as e:                                # pragma: no cover - the package ships with the dashboard
        raise SetupError(f"the connectors package is missing: {e}")
    settings = connector_settings(body)
    try:
        return connectors.from_settings(settings)
    except connectors.ConnectorError as e:
        raise SetupError(_scrub(str(e), settings))


def _scrub(text, settings):
    """Error messages from drivers can echo the URL; never send a password or key back."""
    for k, v in settings.items():
        if k != "DB_KIND" and v:
            text = text.replace(v, "<hidden>")
    return re.sub(r"://([^:/@\s]+):[^@\s]+@", r"://\1:<hidden>@", text)


READ_ONLY_SQL = {
    "postgres": ("CREATE ROLE nigrani_reader LOGIN PASSWORD '<choose a password>';\n"
                 "GRANT CONNECT ON DATABASE <database> TO nigrani_reader;\n"
                 "GRANT USAGE ON SCHEMA public TO nigrani_reader;\n"
                 "GRANT SELECT ON ALL TABLES IN SCHEMA public TO nigrani_reader;\n"
                 "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO nigrani_reader;"),
    "mysql": ("CREATE USER 'nigrani_reader'@'%' IDENTIFIED BY '<choose a password>';\n"
              "GRANT SELECT ON <database>.* TO 'nigrani_reader'@'%';"),
    "supabase": ("-- In the Supabase SQL editor: a SELECT-only database role, then connect as PostgreSQL with its URL\n"
                 "CREATE ROLE nigrani_reader LOGIN PASSWORD '<choose a password>';\n"
                 "GRANT USAGE ON SCHEMA public TO nigrani_reader;\n"
                 "GRANT SELECT ON ALL TABLES IN SCHEMA public TO nigrani_reader;"),
}


def test_db(body):
    settings = connector_settings(body)
    c = _connect(body)
    try:
        r = c.test()
    finally:
        c.close()
    r["problems"] = [_scrub(p, settings) for p in r.get("problems") or []]
    if r.get("read_only") is not True:
        r["read_only_sql"] = READ_ONLY_SQL[settings["DB_KIND"]]
    return r


# ---------------------------------------------------------------- discovery (names only, never values)
def discover(body, data_dir: Path, templates_root: Path | None = None):
    """body: the connection settings, plus "template" (the chosen template id) to check its reference setup."""
    c = _connect(body)
    try:
        schema = c.schema()
        fks = c.foreign_keys()
    finally:
        c.close()
    out = describe_schema(schema, fks)
    tid = str((body or {}).get("template") or "")
    if templates_root and client_config.CLIENT_ID.match(tid) and (templates_root / tid / "template.json").is_file():
        ref = load_reference(templates_root / tid)
        if ref:
            missing = reference_missing(ref, out)
            out["reference"] = {"name": ref["name"], "match": not missing, "missing": missing[:10],
                                **({"entity_map": ref["entity_map"], "consent": ref["consent"], "log_mapping": ref["log_mapping"]} if not missing else {})}
    d = data_dir / "setup"
    d.mkdir(parents=True, exist_ok=True)
    (d / "discover.json").write_text(json.dumps({"at": now_iso(), **out}, indent=1), encoding="utf-8")
    return out


def infer_links(schema: dict, fks: list) -> list:
    """Links a database didn't declare as foreign keys, from column names: customer_id -> customers.id,
    auth_user_id -> auth_users.id. Many real databases (ShopSmart's among them) declare few or none."""
    known = {(f["table"], f["column"]) for f in fks}
    out = []
    for t in sorted(schema):
        for col in (c["name"] for c in schema[t]):
            if not col.endswith("_id") or col == "id" or (t, col) in known:
                continue
            base = col[:-3]
            for cand in (base + "s", base + "es", base[:-1] + "ies" if base.endswith("y") else None, base):
                if cand and cand != t and cand in schema and any(c["name"] == "id" for c in schema[cand]):
                    out.append({"table": t, "column": col, "ref_table": cand, "ref_column": "id", "inferred": True})
                    break
    return out


def describe_schema(schema: dict, fks: list) -> dict:
    """Tables, personal columns (by column name, pii_engine's hints), links (declared foreign keys plus
    links inferred from column names) and the likely data-principal tables: the personal tables that most
    other tables point at."""
    fks = list(fks) + infer_links(schema, fks)
    personal, tables = [], []
    consent_rx = re.compile(r"consent|opt_?in|notice_version|terms", re.I)
    erasure_rx = re.compile(r"deletion_requested|erase|deleted_at|anonymi", re.I)
    for t in sorted(schema):
        cols = [{"name": c["name"], "type": c.get("type") or ""} for c in schema[t]]
        found = []
        for col in cols:
            kind = pii_engine.name_kind(col["name"])
            if kind and kind not in ("person_link", "token", "password_hash", "payment_ref"):
                found.append({"table": t, "column": col["name"], "kind": KIND_LABEL.get(kind, kind), "confidence": 90})
            elif consent_rx.search(col["name"]):
                found.append({"table": t, "column": col["name"], "kind": "consent", "confidence": 80})
            elif erasure_rx.search(col["name"]):
                found.append({"table": t, "column": col["name"], "kind": "erasure", "confidence": 80})
        personal += found
        tables.append({"name": t, "columns": cols})
    personal_tables = {p["table"] for p in personal if p["kind"] not in ("consent", "erasure")}
    links = {}
    for fk in fks:
        links.setdefault(fk["ref_table"], set()).add(fk["table"])
    for t in tables:
        t["personal"] = t["name"] in personal_tables
    for fk in fks:                      # a table pointing at a personal table holds data about that person too
        if fk["ref_table"] in personal_tables:
            next(x for x in tables if x["name"] == fk["table"])["personal"] = True
    cands = []
    for t in personal_tables:
        n_links = len(links.get(t, set()))
        kinds = sorted({p["kind"] for p in personal if p["table"] == t and p["kind"] not in ("consent", "erasure")})
        score = n_links * 3 + len(kinds)
        cands.append((score, t, f"Has personal columns ({', '.join(kinds)}) and is referenced by "
                                f"{n_links} other table{'s' if n_links != 1 else ''}"))
    cands.sort(key=lambda x: (-x[0], x[1]))
    return {"tables": tables, "personal_columns": personal, "foreign_keys": fks,
            "principal_candidates": [{"table": t, "reason": why} for _, t, why in cands[:5]]}


# ---------------------------------------------------------------- a template's reference setup
# A template may carry the full setup of its reference database (templates/<id>/template.json "reference":
# its entity map, plus the template's default_*.json rule sets). The e-commerce template's reference is the
# ShopSmart demo shop. When a client's database has every table and column that setup uses, the wizard
# offers it, and if the admin keeps it, activation writes exactly those rule sets.
def load_reference(tdir: Path) -> dict | None:
    tpl = json.loads((tdir / "template.json").read_text(encoding="utf-8"))
    ref = tpl.get("reference")
    files = {k: tdir / f"default_{k}.json" for k in ("policy", "retention", "breach", "datamap")}
    if not ref or not all(f.is_file() for f in files.values()) or not (tdir / ref["entity_map"]).is_file():
        return None
    em = json.loads((tdir / ref["entity_map"]).read_text(encoding="utf-8"))
    docs = {k: json.loads(f.read_text(encoding="utf-8")) for k, f in files.items()}
    fm = docs["policy"].get("field_map") or {}
    lm = json.loads((tdir / ref["log_mapping"]).read_text(encoding="utf-8")) if ref.get("log_mapping") and (tdir / ref["log_mapping"]).is_file() else None
    return {"name": ref.get("name") or tpl["name"], "client_name": ref.get("client_name") or "", "entity_map": em, "log_mapping": lm,
            "consent": {k: fm[k] for k in ("notice_version", "consented_at") if fm.get(k)}, "docs": docs}


def reference_needs(ref: dict) -> set:
    """Every (table, column) the reference setup reads in the client's database."""
    em, pol, ret = ref["entity_map"], ref["docs"]["policy"], ref["docs"]["retention"]
    p = em["principal"]
    need = {(p["table"], p.get(k)) for k in ("id", "name", "email", "phone", "created_at")}
    if p.get("auth_link"):
        al = p["auth_link"]
        need |= {(p["table"], al["column"]), (al["table"], al["id"])}
    need |= {(p["table"], v) for v in (em.get("erasure") or {}).values() if v and v != (em.get("erasure") or {}).get("anonymised_name")}
    for x in list(em.get("linked") or []) + [em.get("sessions")] + list(em.get("activity_signals") or []):
        if x:
            need |= {(x["table"], x.get(k)) for k in ("via", "via_auth", "time", "revoked", "expires_at", "created_at")}
    need |= {(pol["principal"]["table"], pol["principal"]["id_column"])} | {(p["table"], v) for v in (pol.get("field_map") or {}).values()}
    for a in pol.get("activities") or []:
        need |= {(a["table"], a.get(k)) for k in ("principal_column", "time_column", "type_column")}
        pv = a.get("principal_via") or {}
        if pv:
            need |= {(a["table"], pv.get("column")), (pv.get("table"), pv.get("key")), (pv.get("table"), pv.get("principal_column"))}
    for r in ret.get("rules") or []:
        if r.get("source", "shop") == "shop" and r.get("table"):
            need |= {(r["table"], r.get("clock_column")), (r["table"], r.get("filter_column"))}
    need |= {(p["table"], ret.get("marketing_column"))}
    return {(t, c) for t, c in need if t}


def reference_missing(ref: dict, discovered: dict) -> list[str]:
    cols = {t["name"]: {c["name"] for c in t["columns"]} for t in discovered.get("tables", [])}
    out = []
    for t, c in sorted(reference_needs(ref), key=lambda x: (x[0], x[1] or "")):
        if t not in cols:
            out.append(f"table {t}")
        elif c and c not in cols[t]:
            out.append(f"column {t}.{c}")
    return list(dict.fromkeys(out))


def _same_entity_map(a: dict, b: dict) -> bool:
    def norm(em):
        em = copy.deepcopy(em or {})
        em.pop("config_version", None)
        er = em.get("erasure") or {}
        if er.get("anonymised_name"):
            er["anonymised_name"] = er["anonymised_name"].strip().lower()
        em["erasure"] = {k: v for k, v in er.items() if v}
        p = {k: v for k, v in (em.get("principal") or {}).items() if v}
        if p.get("auth_link"):
            p["auth_link"] = {k: v for k, v in p["auth_link"].items() if v}
        em["principal"] = p
        em["linked"] = sorted(({k: v for k, v in x.items() if v} for x in em.get("linked") or []), key=lambda x: x["table"])
        em["sessions"] = {k: v for k, v in (em.get("sessions") or {}).items() if v} or None
        em["activity_signals"] = sorted(({k: v for k, v in x.items() if v} for x in em.get("activity_signals") or []), key=lambda x: x["table"])
        return em
    return norm(a) == norm(b)


def _same_rules(draft_list, template_list, keys) -> bool:
    if not draft_list:
        return True
    pick = lambda xs: [{k: x.get(k) for k in keys} for x in xs]
    return pick(draft_list) == pick(template_list)


def starting_rules(draft: dict, template: dict, tdir: Path, discovered: dict | None, core: dict):
    """(rule sets, "reference" | "template"). The reference setup's rule sets when the database matches it
    and the admin kept its answers and the template's purposes and retention; otherwise built from the template."""
    ref = load_reference(tdir) if tdir else None
    if ref and discovered and not reference_missing(ref, discovered) \
            and _same_entity_map(draft["entity_map"], ref["entity_map"]) \
            and all((draft.get("consent") or {}).get(k) == v for k, v in ref["consent"].items()) \
            and _same_rules((draft.get("policy") or {}).get("purposes"), template["purposes"], ("id", "name", "legal_basis", "consent_type")) \
            and _same_rules((draft.get("retention") or {}).get("rules"), template["retention"], ("id", "type", "keep", "action")):
        docs = copy.deepcopy(ref["docs"])
        old, new = ref["client_name"], draft["client"]["name"]
        if old and new and old != new:            # the reference shop's name -> this client's, in titles only
            for doc in docs.values():
                for k in ("name", "organisation"):
                    if isinstance(doc.get(k), str):
                        doc[k] = doc[k].replace(old, new)
        name_events(docs.get("breach") or {}, draft.get("events"), keep_unnamed=True)
        return docs, "reference"
    return build_rule_sets(draft, template, discovered, core), "template"


# ---------------------------------------------------------------- the draft
def _drop_secrets(x):
    if isinstance(x, dict):
        return {k: _drop_secrets(v) for k, v in x.items() if not (SECRET_KEYS.search(str(k)) and k not in ("env_prefix",))}
    if isinstance(x, list):
        return [_drop_secrets(v) for v in x]
    return x


def normalise_draft(body: dict) -> dict:
    """The wizard's draft -> Shared contracts shapes (C2 client, C3 entity map, C5 log mapping), with the
    wizard's own field names accepted too. Connection secrets are removed."""
    if not isinstance(body, dict):
        raise SetupError("the draft must be a JSON object")
    body = copy.deepcopy(body)
    # Connection settings only ever arrive with the client (db_fields, url, key ...) or at the top level;
    # log field names such as "url.path" are data, not secrets.
    body = {k: v for k, v in body.items() if not SECRET_KEYS.search(str(k))}
    body["client"] = _drop_secrets(body.get("client") or {})
    c = body["client"]
    label = c.get("principal_label") or {"singular": c.get("singular"), "plural": c.get("plural")}
    name = str(c.get("name") or "").strip()
    client = {
        "name": name,
        "client_id": c.get("client_id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:63],
        "industry": c.get("industry") or c.get("template") or "",
        "template": c.get("template") or "",
        "description": c.get("description") or "",
        "principal_label": {"singular": (label or {}).get("singular") or "", "plural": (label or {}).get("plural") or ""},
        "database": {"kind": (c.get("database") or {}).get("kind") or c.get("db_kind") or "",
                     "env_prefix": (c.get("database") or {}).get("env_prefix") or "SHOP_"},
        "logs": {"source": (c.get("logs") or {}).get("source") or (body.get("log_mapping") or {}).get("source") or "guardrail_tables"},
    }
    em = copy.deepcopy(body.get("entity_map") or {})
    er = em.get("erasure") or {}
    consent = {k: er.pop(k) for k in ("notice_version", "consented_at") if k in er}   # consent facts go to the policy
    em["erasure"] = {
        "requested_at": er.get("requested_at") or er.get("deletion_requested_at"),
        "erased_at": er.get("erased_at"),
        "anonymised_name": er.get("anonymised_name"),
        "marketing_column": er.get("marketing_column") or er.get("marketing_opt_in"),
    }
    em["erasure"] = {k: v for k, v in em["erasure"].items() if v}
    lm = copy.deepcopy(body.get("log_mapping") or {})
    lm.pop("source", None)
    extra = {k: v for k, v in lm.items() if k in ("_about", "value_map", "timezone")}   # understood by the log service
    events = body.get("events") if isinstance(body.get("events"), dict) else {}
    return {"step": body.get("step") if isinstance(body.get("step"), int) else 0,
            "client": client, "entity_map": em,
            "events": {str(k): str(v or "").strip() for k, v in events.items()}, "consent": {**consent, **(body.get("consent") or {})},
            "policy": body.get("policy") or {}, "retention": body.get("retention") or {},
            "log_mapping": {**({"_about": extra.pop("_about")} if "_about" in extra else {}),
                            "fields": lm.get("fields") or {}, "defaults": lm.get("defaults") or {},
                            "level_map": lm.get("level_map") or {}, **extra}}


def _files(draft: dict) -> dict:
    return {"client.json": {"config_version": 1, **draft["client"]},
            "entity-map.json": {"config_version": 1, **draft["entity_map"]},
            "log-mapping.json": {"config_version": 1, **draft["log_mapping"]}}


def check_draft(draft: dict, templates: list[dict], discovered: dict | None) -> list[str]:
    """Problems that would stop activation: the client folder rules, the template, and table and column
    names that don't exist in the discovered database."""
    problems = []
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / (draft["client"]["client_id"] or "client")
        d.mkdir()
        for name, doc in _files(draft).items():
            (d / name).write_text(json.dumps(doc), encoding="utf-8")
        try:
            client_config.load_client(d)
        except client_config.ConfigError as e:
            problems.append(str(e).split(": ", 1)[-1])
    if draft["client"]["template"] and draft["client"]["template"] not in {t["id"] for t in templates}:
        problems.append(f"template {draft['client']['template']!r} does not exist")
    if discovered:
        cols = {t["name"]: {c["name"] for c in t["columns"]} for t in discovered.get("tables", [])}
        em = draft["entity_map"]
        p = em.get("principal") or {}
        refs = [(p.get("table"), p.get(k)) for k in ("id", "name", "email", "phone", "created_at")]
        refs += [(p.get("table"), (em.get("erasure") or {}).get(k)) for k in ("requested_at", "erased_at", "marketing_column")]
        refs += [(p.get("table"), v) for v in (draft.get("consent") or {}).values()]
        for ln in em.get("linked") or []:
            refs.append((ln.get("table"), ln.get("via") or ln.get("via_auth")))
        for s in [em.get("sessions")] + list(em.get("activity_signals") or []):
            if s:
                refs += [(s.get("table"), s.get(k)) for k in ("via", "via_auth", "time", "revoked", "expires_at", "created_at")]
        for table, col in refs:
            if not table or not col:
                continue
            if table not in cols:
                problems.append(f"table {table!r} was not found in the database")
            elif col not in cols[table]:
                problems.append(f"column {table}.{col} was not found in the database")
    return list(dict.fromkeys(problems))


# ---------------------------------------------------------------- building the starting rule sets
EVENT_NAME = re.compile(r"^[A-Za-z0-9:.+\-_ ]{1,64}$")     # the server's SAFE_VAL: what a detector condition accepts


def event_problems(events: dict, known: dict) -> list[str]:
    """The draft's event names ({event id: the name in the client's logs}) against the events the detectors
    watch ({event id: {"text": ...}}). An empty name is allowed: that detector stays off until it is named."""
    out = []
    for k, v in (events or {}).items():
        if k not in known:
            out.append(f"events: {k!r} is not an event any detector watches ({', '.join(known) or 'none'})")
        elif v and not EVENT_NAME.match(v):
            out.append(f"events: the name for {k!r} may only hold letters, digits, spaces and : . + - _ (at most 64)")
    return out


def name_events(breach: dict, events: dict, keep_unnamed: bool) -> dict:
    """Put the client's event names into the detectors that watch them. An event the draft doesn't name is
    left empty (the detector waits for a name), except with keep_unnamed (the reference setup's own names)."""
    for d in breach.get("detectors") or []:
        if not d.get("event"):
            continue
        name = (events or {}).get(d["event"]) or ""
        for m in d.get("match") or []:
            if m.get("field") == "event" and m.get("op") == "eq" and (name or not keep_unnamed):
                m["value"] = name
    return breach


def _tables_matching(pattern, discovered):
    rx = re.compile(pattern, re.I)
    return [t["name"] for t in (discovered or {}).get("tables", []) if rx.search(t["name"])]


def _has_col(discovered, table, col):
    return any(t["name"] == table and any(c["name"] == col for c in t["columns"]) for t in (discovered or {}).get("tables", []))


def build_rule_sets(draft: dict, template: dict, discovered: dict | None, core: dict) -> dict:
    """Version 1 of the policy, retention schedule, breach settings and data map for a new client, from its
    template, the draft and the discovered tables. `core` holds the rule parts every client gets (consent
    rules R1-R8, breach detectors D1-D7, clocks, anomaly), taken from the baseline that ships today."""
    c, em = draft["client"], draft["entity_map"]
    p = em["principal"]
    who = c["principal_label"]["singular"].lower()
    consent = draft.get("consent") or {}
    er = em.get("erasure") or {}

    # purposes: the draft's edits of the template's (ids made from names when the admin added one)
    purposes = []
    for i, pu in enumerate((draft.get("policy") or {}).get("purposes") or template["purposes"]):
        pid = pu.get("id") or re.sub(r"[^a-z0-9]+", "_", str(pu.get("name") or f"purpose {i + 1}").lower()).strip("_")
        purposes.append({"id": pid, "name": pu.get("name") or pid, "description": pu.get("description") or "",
                         "legal_basis": pu.get("legal_basis") or "consent", "consent_type": pu.get("consent_type") or "notice",
                         "consent_field": "marketing" if pu.get("consent_type") == "opt_in" and er.get("marketing_column") else "",
                         "data_categories": list(pu.get("data_categories") or [])})
    pids = [x["id"] for x in purposes]

    def purpose_for(table):
        for h in template["table_hints"]:
            if re.search(h["pattern"], table, re.I) and h["purpose"] in pids:
                return h["purpose"]
        return pids[0]

    activities = []
    for ln in em.get("linked") or []:
        if not discovered or _has_col(discovered, ln["table"], "created_at"):
            activities.append({"id": re.sub(r"[^a-z0-9]+", "_", ln["label"].lower()).strip("_"), "name": ln["label"],
                               "table": ln["table"], "principal_column": ln.get("via") or ln.get("via_auth"),
                               "time_column": "created_at", "type_column": "", "purpose": purpose_for(ln["table"]),
                               "type_map": {}, "principal_via": None})
    field_map = {k: v for k, v in {
        "notice_version": consent.get("notice_version"), "consented_at": consent.get("consented_at"),
        "marketing": er.get("marketing_column"), "deletion_requested_at": er.get("requested_at"),
        "erased_at": er.get("erased_at")}.items() if v}
    notices = [{"id": "privacy_notice", "name": "Privacy notice", "field": "notice_version",
                "current_version": consent.get("current_version") or "v1", "required": True}] if consent.get("notice_version") else []
    rules = []
    for r in core["policy"]["rules"]:                     # R1-R8: the same consent checks for every client
        r = copy.deepcopy(r)
        params = r.setdefault("params", {})
        if "notice" in params:
            if notices:
                params["notice"] = "privacy_notice"
            else:
                params.pop("notice")
        if "tables" in params:
            params["tables"] = [p["table"]]
        rules.append(r)
    inventory = {p["table"]: [col["name"] for t in (discovered or {}).get("tables", []) if t["name"] == p["table"] for col in t["columns"]]}
    policy = {"name": f"{c['name']} consent & purpose policy", "source": f"Setup wizard, {template['name']} template, {now_iso()[:10]}",
              "purposes": purposes, "activities": activities, "principal": {"table": p["table"], "id_column": p["id"]},
              "field_map": field_map, "notices": notices, "inventory": inventory, "rules": rules}

    # retention: the template's rules on the tables they match; legal minimums are locked by the baseline
    ret_rules = []
    for tr in (draft.get("retention") or {}).get("rules") or template["retention"]:
        base = {"id": tr["id"], "type": tr["type"], "enabled": True, "name": tr["name"], "keep": dict(tr["keep"]),
                "basis": tr.get("basis", ""), **({"ref": tr["ref"]} if tr.get("ref") else {})}
        if tr.get("needs_legal_review"):
            base["basis"] = (base["basis"] + " Needs legal review before relying on it.").strip()
        if tr["type"] == "erasure":
            steps = ([("anonymise_profile")] if p.get("name") and er.get("anonymised_name") else []) + \
                    (["replace_email"] if p.get("email") else []) + (["remove_phone"] if p.get("phone") else []) + \
                    (["marketing_off"] if er.get("marketing_column") else []) + \
                    [f"delete_{re.sub(r'[^a-z0-9]+', '_', ln['label'].lower()).strip('_')}" for ln in em.get("linked") or [] if ln["on_erasure"] == "delete"] + \
                    (["revoke_sessions"] if em.get("sessions") else [])
            ret_rules.append({**base, "steps": steps})
        elif tr["type"] == "inactivity":
            ret_rules.append({**base, "notice_hours": max(48, int(tr.get("notice_hours") or 48))})
        else:
            source = "guardrail" if tr.get("table_pattern", "").startswith("^activity_logs") else "shop"
            tables = ["activity_logs"] if source == "guardrail" else _tables_matching(tr.get("table_pattern") or "^$", discovered)
            for i, table in enumerate(tables):
                clock = "logged_at" if source == "guardrail" else next(
                    (col for col in ("created_at", "paid_at", "slot_at", "updated_at") if _has_col(discovered, table, col)), None)
                if not clock:
                    continue
                rid = tr["id"] if i == 0 else f"{tr['id']}{chr(ord('a') + i)}"
                rule = {**base, "id": rid, "source": source, "table": table, "clock_column": clock,
                        "clock_label": "the record was created" if clock != "logged_at" else "they were logged"}
                if tr["type"] == "age":
                    rule["action"] = tr.get("action") or "review"
                ret_rules.append(rule)
    retention = {"name": f"{c['name']} retention schedule", "source": f"Setup wizard, {template['name']} template, {now_iso()[:10]}",
                 "marketing_column": er.get("marketing_column") or "", "due_soon_days": 30, "rules": ret_rules}

    breach = copy.deepcopy(core["breach"])
    breach.update(name=f"{c['name']} breach response", organisation=c["name"],
                  contact={"name": "", "role": "Data Protection Officer", "email": "", "phone": ""})
    name_events(breach, draft.get("events"), keep_unnamed=False)
    datamap = {"_about": core["datamap"].get("_about", ""), "services": {}, "processors": [], "ignore_tables": [],
               "tables": {t: {"purposes": [purpose_for(t)]} for t in [ln["table"] for ln in em.get("linked") or []] + [p["table"]]}}
    return {"policy": policy, "retention": retention, "breach": breach, "datamap": datamap}


def baseline_problems(rule_sets: dict, floor: dict) -> list[str]:
    """Where the draft's rule sets are weaker than the template's legal floor (dpdp_baseline)."""
    out = []
    for kind in ("policy", "retention", "breach"):
        _, issues = dpdp_baseline.check(kind, rule_sets[kind], floor[kind])
        out += issues
    return out


def write_client(root: Path, draft: dict, rule_sets: dict) -> Path:
    """Write clients/<id>/ (refusing to replace an existing client folder)."""
    cid = draft["client"]["client_id"]
    if not client_config.CLIENT_ID.match(cid or ""):
        raise SetupError("the company name must give a client id of letters and digits")
    target = root / cid
    if target.exists():
        raise SetupError(f"clients/{cid} already exists; remove it first or pick another company name")
    tmp = root / f".{cid}.tmp"
    if tmp.exists():
        for f in tmp.iterdir():
            f.unlink()
    tmp.mkdir(parents=True, exist_ok=True)
    for name, doc in _files(draft).items():
        (tmp / name).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    for kind, doc in rule_sets.items():
        (tmp / f"default_{kind}.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    client_config.load_client(tmp)                       # the folder must load before it becomes real
    tmp.rename(target)
    return target


def env_lines(draft: dict, target: Path, dashboard: Path) -> list[str]:
    pre, kind = draft["client"]["database"]["env_prefix"], draft["client"]["database"]["kind"]
    try:
        rel = Path(__import__("os").path.relpath(target, dashboard))
    except ValueError:
        rel = target
    lines = [f"NIGRANI_CLIENT_DIR={rel.as_posix()}", f"{pre}DB_KIND={kind}"]
    lines += [f"{pre}SUPABASE_URL=<the project URL>", f"{pre}SUPABASE_SERVICE_KEY=<the read-only key>"] if kind == "supabase" \
        else [f"{pre}DB_URL=<the read-only connection URL you tested>"]
    return lines


# ---------------------------------------------------------------- demo copies: activation writes the .env
def env_updates(draft: dict, target: Path, dashboard: Path, settings: dict) -> dict:
    """The .env settings for the activated client, from connector settings (connector_settings())."""
    import os
    pre = draft["client"]["database"]["env_prefix"]
    out = {"NIGRANI_CLIENT_DIR": Path(os.path.relpath(target, dashboard)).as_posix(), f"{pre}DB_KIND": settings["DB_KIND"]}
    if settings["DB_KIND"] == "supabase":
        out.update({f"{pre}SUPABASE_URL": settings["SUPABASE_URL"], f"{pre}SUPABASE_SERVICE_KEY": settings["SUPABASE_SERVICE_KEY"]})
    else:
        out[f"{pre}DB_URL"] = settings["DB_URL"]
    return out


def write_env(env_file: Path, updates: dict) -> None:
    """Set keys in a .env file: existing keys are replaced in place, new ones appended; other lines kept.
    Only for demo copies (NIGRANI_SETUP_WRITES_ENV=1): real installs never store secrets this way."""
    lines = env_file.read_text(encoding="utf-8-sig").splitlines() if env_file.exists() else []
    todo = dict(updates)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in todo:
            out.append(f"{key}={todo.pop(key)}")
        else:
            out.append(line)
    if todo:
        out += ["", f"# ---- Written by the Setup wizard on {now_iso()[:10]}"] + [f"{k}={v}" for k, v in todo.items()]
    tmp = env_file.with_name(env_file.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(env_file)
