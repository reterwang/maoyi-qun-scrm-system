"""Open the source account manager alongside existing callback services."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "repository": str(Path(__file__).resolve().parents[1]),
    "data_root": str(Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AI-SCRM"),
}
# ========================================================================


def main(argv=None) -> int:
    """Reuse account data and keep existing callback owners running."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=USER_CONFIG["repository"])
    parser.add_argument("--data-root", default=USER_CONFIG["data_root"])
    args = parser.parse_args(argv)
    repo = Path(args.repository).resolve()
    sys.path.insert(0, str(repo))
    from scrm_account_manager import AccountManager, show_manager
    return show_manager(AccountManager(repo, Path(args.data_root)), initialize_wecom=False)


if __name__ == "__main__":
    raise SystemExit(main())
