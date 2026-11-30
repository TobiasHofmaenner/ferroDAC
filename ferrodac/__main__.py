"""Entry point: ``python -m ferrodac`` (``--self-check``: the release self-check,
dispatched before ``ferrodac.ui.app`` is imported — see main.py)."""

import sys

if __name__ == "__main__":
    if "--self-check" in sys.argv[1:]:
        from .selfcheck import main as self_check
        raise SystemExit(self_check(sys.argv[1:]))
    from .ui.app import main
    raise SystemExit(main())
