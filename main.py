#!/usr/bin/env python3
"""Entry point for the ferroDAC app.

Used by PyInstaller (and `python main.py`). It must use an **absolute** import:
PyInstaller runs the entry script as top-level ``__main__`` with no parent
package, so ``ferrodac/__main__.py``'s relative import can't be the frozen
entry point. (`python -m ferrodac` still works via ferrodac/__main__.py.)

``--self-check [--self-check-out FILE]`` runs the release self-check
(ferrodac/selfcheck.py) instead of the app. It is dispatched before
``ferrodac.ui.app`` is imported, so a module a broken bundle lacks is reported by
its check rather than aborting the launch.

``--migrate --dry-run [--out FILE]`` writes down what this version will find in the data
folder (ferrodac/migrate.py), without starting the app either.
"""

import sys

if __name__ == "__main__":
    if "--self-check" in sys.argv[1:]:
        from ferrodac.selfcheck import main as self_check
        raise SystemExit(self_check(sys.argv[1:]))
    if {"--migrate", "--dry-run"} & set(sys.argv[1:]):
        from ferrodac.migrate import main as migrate
        raise SystemExit(migrate(sys.argv[1:]))
    from ferrodac.ui.app import main
    raise SystemExit(main())
