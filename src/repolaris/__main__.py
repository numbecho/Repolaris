from __future__ import annotations

import sys


def main() -> None:
    """Launch desktop GUI when invoked with no CLI args (e.g. Briefcase), else run CLI."""
    if len(sys.argv) <= 1:
        from repolaris.app import main as gui_main

        gui_main()
    else:
        from repolaris.cli import main as cli_main

        rc = cli_main()
        if isinstance(rc, int) and rc != 0:
            raise SystemExit(rc)


if __name__ == "__main__":
    main()
