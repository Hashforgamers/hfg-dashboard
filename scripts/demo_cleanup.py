"""Standalone runner for the demo cleanup (used by the nightly GitHub Actions job).

    DATABASE_URI=... DEMO_CLEANUP_ENABLED=true python scripts/demo_cleanup.py --apply

It opens its own database session instead of create_app(), so no socket bridge
or background worker starts. Without --apply, or without
DEMO_CLEANUP_ENABLED=true, it only prints the counts.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.services.demo_cleanup import cleanup_enabled, run_cleanup  # noqa: E402


def main(argv):
    apply = "--apply" in argv
    if apply and not cleanup_enabled():
        print("DEMO_CLEANUP_ENABLED is not true: running as a dry run.")
        apply = False
    uri = os.environ.get("DATABASE_URI")
    if not uri:
        print("DATABASE_URI is not set.", file=sys.stderr)
        return 2
    engine = create_engine(uri, pool_pre_ping=True)
    with Session(engine) as session:
        report = run_cleanup(session, apply=apply)
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
