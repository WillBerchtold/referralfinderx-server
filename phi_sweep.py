"""CLI entry point for the daily patient-information sweep. The logic lives in
app/phi_sweep.py (run, print_summary) so app/routers/phi_review.py can import
it directly; this thin wrapper is what makes `python3 phi_sweep.py ...` work
from the repository root.

It reads its settings the way the API does: from the environment only. Export
`DATABASE_URL` (and any other setting) in the scheduler's environment; no
`.env` file is read, in the checkout or anywhere else.

Usage:
    python3 phi_sweep.py                  dry run, every organization, counts only
    python3 phi_sweep.py --apply          actually clear matches
    python3 phi_sweep.py --org-id ...     restrict to one organization
    python3 phi_sweep.py --max-rows N     override the per-source row ceiling
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from app.phi_sweep import main  # noqa: E402  -- after the path line above

if __name__ == "__main__":
    raise SystemExit(main())
