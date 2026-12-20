"""Run the same Beak CLI as python -m beak."""

from beak.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
