#!/usr/bin/env python3
"""Boot the TradingView MCP server with offline tradingview_scraper mocks."""

import os
import sys
from pathlib import Path

# Start coverage collection in the subprocess when pytest-cov enables it.
import coverage  # noqa: E402

if os.environ.get("COVERAGE_PROCESS_START"):
    coverage.process_startup()

# Use a dedicated test database so alerts don't pollute the default alerts.db.
_test_db_path = Path(__file__).resolve().parent / "alerts_test.db"
os.environ.setdefault("ALERTS_DB_PATH", str(_test_db_path))
try:
    _test_db_path.unlink(missing_ok=True)
except OSError:
    pass

# Make the project root importable so ``import tests.mocks`` resolves.
project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))

import tests.mocks  # noqa: F401  # applies patches before the server is imported
import tradingview_server  # noqa: E402

tests.mocks.install_server_mocks()

if __name__ == "__main__":
    tradingview_server.mcp.run(transport="stdio")
