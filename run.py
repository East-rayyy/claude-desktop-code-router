#!/usr/bin/python3
"""Starts the Code router package without depending on the caller's Python path (isolated mode)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ccd_router import cli

if __name__ == '__main__':
    sys.exit(cli.main())
