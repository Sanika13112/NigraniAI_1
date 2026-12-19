"""A separate demo copy of NigraniAI that starts with no client, so the Setup wizard opens first.

    python dashboard/tools/demo_copy.py create --env dashboard/.env      make it (default ~/nigrani-demo)
    python dashboard/tools/demo_copy.py reset                            back to "no client yet"
    python dashboard/tools/demo_copy.py start                            print the two commands to run it

The copy has its own clients/ folder, its own data/ and its own .env, on other ports (service 8093, pages
8092), so the working copy and its data are never touched. Its .env takes the NigraniAI sign-in settings
from --env but no client or shop-database settings: those come from the wizard. NIGRANI_SETUP_WRITES_ENV=1
lets Activate store the tested connection in the demo's .env and restart as the new client.
Standard library only; macOS, Linux and Windows.
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DASH = REPO / "dashboard"
KEEP = re.compile(r"^(SUPABASE_URL|SUPABASE_SERVICE_KEY|GUARDRAIL_ANON_KEY|SUPABASE_DB_SCHEMA|ROOT_EMAIL|GROK_\w+|"
                  r"RAZORPAY_KEY_ID|RAZORPAY_KEY_SECRET|LOG_STORE|CLICKHOUSE_\w+)$")
SKIP = shutil.ignore_patterns("data", ".pii-venv", "__pycache__", "*.pyc", ".DS_Store")


def read_env(p: Path) -> dict:
    out = {}
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def create(a):
    if not (REPO / "templates").is_dir():
        sys.exit(f"Run this from the team repo (NigraniAI): {REPO / 'templates'} not found")
    to = Path(a.to).expanduser().resolve()
    src_env = Path(a.env).expanduser()
    if not src_env.is_file():
        sys.exit(f"--env {src_env}: not found (use a working dashboard .env for the sign-in settings)")
    if to.exists() and any(to.iterdir()):
        sys.exit(f"{to} is not empty; use 'reset', or remove it first")
    d = to / "dashboard"
    for part in ("consent_service", "frontend", "connectors"):
        shutil.copytree(DASH / part, d / part, ignore=SKIP)
    shutil.copy2(DASH / "requirements.txt", d / "requirements.txt")
    shutil.copytree(REPO / "templates", to / "templates", ignore=SKIP)
    (to / "clients").mkdir()

    env = {k: v for k, v in read_env(src_env).items() if KEEP.match(k)}
    missing = [k for k in ("SUPABASE_URL", "GUARDRAIL_ANON_KEY", "ROOT_EMAIL") if not env.get(k)]
    if missing:
        sys.exit(f"--env is missing {', '.join(missing)}")
    lines = ["# NigraniAI demo copy (made by dashboard/tools/demo_copy.py). No client yet: the Setup wizard opens first.",
             *(f"{k}={v}" for k, v in env.items()),
             f"CONSENT_PORT={a.api_port}",
             f"CONSENT_ALLOWED_ORIGINS=http://localhost:{a.web_port}",
             "NIGRANI_CLIENT_DIR=../clients/shopsmart",
             "# Activate stores the tested database connection here and restarts as the new client (demo copies only)",
             "NIGRANI_SETUP_WRITES_ENV=1", ""]
    (d / ".env").write_text("\n".join(lines), encoding="utf-8")
    shutil.copy2(d / ".env", d / ".env.demo-start")
    for f in (d / ".env", d / ".env.demo-start"):
        try:
            f.chmod(0o600)
        except OSError:
            pass

    cfg = d / "frontend" / "config.js"
    text = cfg.read_text(encoding="utf-8")
    text = re.sub(r"CONSENT_API:.*", f'CONSENT_API: "http://localhost:{a.api_port}"', text)
    cfg.write_text(text, encoding="utf-8")
    print(f"Demo copy made in {to}")
    start(a)


def reset(a):
    to = Path(a.to).expanduser().resolve()
    d = to / "dashboard"
    if not (d / ".env.demo-start").is_file():
        sys.exit(f"{to} is not a demo copy (no dashboard/.env.demo-start)")
    for p in (to / "clients").iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    shutil.rmtree(d / "consent_service" / "data", ignore_errors=True)
    shutil.copy2(d / ".env.demo-start", d / ".env")
    print(f"Reset: no client, empty data, starting .env. Restart the service ({to}).")


def start(a):
    to = Path(a.to).expanduser().resolve()
    py = "py" if sys.platform == "win32" else "python3"
    print(f"""
Run, each in its own terminal:
  cd "{to / 'dashboard' / 'consent_service'}" && {py} server.py
  cd "{to / 'dashboard' / 'frontend'}" && {py} -m http.server {a.web_port} --bind 127.0.0.1
Then open http://localhost:{a.web_port}, sign in as the root user and follow Setup.""")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["create", "reset", "start"])
    ap.add_argument("--to", default="~/nigrani-demo", help="the demo folder (default ~/nigrani-demo)")
    ap.add_argument("--env", default=str(DASH / ".env"), help="a working dashboard .env (sign-in settings are taken from it)")
    ap.add_argument("--api-port", type=int, default=8093)
    ap.add_argument("--web-port", type=int, default=8092)
    a = ap.parse_args()
    {"create": create, "reset": reset, "start": start}[a.command](a)


if __name__ == "__main__":
    main()
