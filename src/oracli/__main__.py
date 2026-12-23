"""Allow ``python -m oracli`` as an alias for the ``oracli`` console script."""

from oracli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
