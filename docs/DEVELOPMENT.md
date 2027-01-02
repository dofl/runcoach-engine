# Development and tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# Full suite on all cores (about 1.5 minutes on 6 cores)
.venv/bin/pytest -n auto --dist worksteal

# Quick check while developing (about 45 s): skips the plan-optimizer-heavy files
.venv/bin/pytest -n auto --dist worksteal -m "not slow"

# One test or file, serial
.venv/bin/pytest tests/test_routing.py -v

# Lint
.venv/bin/ruff check .

# Offline planning simulation
.venv/bin/python cli.py simulate
```

CI (`.github/workflows/ci.yml`) runs `ruff check .` and `pytest -v` on Python 3.12 and 3.13.

Module map: [ARCHITECTURE.md](ARCHITECTURE.md).
