#!/usr/bin/env python3
"""
Entry point.

    python run.py

No dependencies to install -- the whole app is standard library, and no API key
is required: the default ESPN feed and the Open-Meteo weather lookup are both
keyless, so this shows real live cricket straight away. Add RAPIDAPI_KEY to .env
if you also want bilateral international series.
"""
import sys

if sys.version_info < (3, 8):
    sys.exit("Python 3.8+ required (found %d.%d)" % sys.version_info[:2])

from app.server import serve  # noqa: E402

if __name__ == "__main__":
    serve()
