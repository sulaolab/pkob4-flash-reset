"""vendor_sync.py -- copy this tool's runtime files into a repo's buildtools/_flash_reset_tools/.

  python vendor_sync.py DEST_DIR            copy (creates DEST_DIR and its .gitattributes if missing)
  python vendor_sync.py DEST_DIR --check    compare only; exit 1 if any file differs or is missing

The firmware repos vendor a copy of the tool (as they did with the old exes). Use --check to prove a
vendored copy is identical to the source of truth (line endings are ignored). The README of the
destination folder is repo-specific and is NOT touched.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RUNTIME = ["pkob4/__init__.py", "pkob4/cli.py", "pkob4/gen4.py", "pkob4/ops.py", "pkob4/packs.py",
           "pkob4_cli.py", "requirements.txt",
           "flash_pkob4.cmd", "reset_pkob4.cmd", "read_udid_pkob4.cmd",
           "flash_pkob4", "reset_pkob4", "read_udid_pkob4"]
GITATTRIBUTES = ("# POSIX shell shims must stay LF (bash cannot run a CRLF shebang script)\n"
                 "flash_pkob4 text eol=lf\nreset_pkob4 text eol=lf\nread_udid_pkob4 text eol=lf\n"
                 "*.cmd text eol=crlf\n")


def lf(b):
    return b.replace(b"\r\n", b"\n")


def main(argv):
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 1
    dest, check = argv[0], "--check" in argv[1:]
    bad = 0
    for rel in RUNTIME:
        with open(os.path.join(HERE, rel), "rb") as fh:
            src = lf(fh.read())
        if rel.endswith(".cmd"):
            src = src.replace(b"\n", b"\r\n")  # cmd.exe wants CRLF
        d = os.path.join(dest, rel)
        cur = None
        if os.path.exists(d):
            with open(d, "rb") as fh:
                cur = fh.read()
        same = cur is not None and lf(cur) == lf(src)
        if check:
            if not same:
                print(("MISSING  " if cur is None else "DIFFERS  ") + rel)
                bad += 1
            continue
        if not same:
            os.makedirs(os.path.dirname(d), exist_ok=True)
            with open(d, "wb") as fh:  # LF everywhere except .cmd; git's eol rules do the rest
                fh.write(src)
            print("wrote    " + rel)
    ga = os.path.join(dest, ".gitattributes")
    if not os.path.exists(ga):
        if check:
            print("MISSING  .gitattributes")
            bad += 1
        else:
            os.makedirs(dest, exist_ok=True)
            with open(ga, "w", newline="\n") as fh:
                fh.write(GITATTRIBUTES)
            print("wrote    .gitattributes")
    if check:
        print("in sync" if not bad else f"{bad} file(s) out of sync")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
