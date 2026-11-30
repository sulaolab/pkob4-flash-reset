"""Entry point: python -u pkob4_cli.py {flash|reset|udid} [options]"""
import sys

from pkob4.cli import main

sys.exit(main())
