"""Entry point: python -u nedbg_cli.py {flash|reset} [options]  (nEDBG / Curiosity Nano, via pymcuprog)"""
import sys

from nedbg.cli import main

sys.exit(main())
