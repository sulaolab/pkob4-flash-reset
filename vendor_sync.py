"""vendor_sync.py -- copy this tool's runtime files into a repo's buildtools/_flash_reset_tools/.

  python vendor_sync.py DEST_DIR            copy (creates DEST_DIR; creates .gitattributes, or appends
                                            the LF/CRLF rules an existing one lacks)
  python vendor_sync.py DEST_DIR --check    compare only; exit 1 if any file differs or is missing, or
                                            .gitattributes lacks a required LF/CRLF rule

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
GA_COMMENT = "# POSIX shell shims must stay LF (bash cannot run a CRLF shebang script)"
# (pattern, attributes that must be set). The same four rules as this repo's own .gitattributes.
GA_RULES = [("flash_pkob4", ("text", "eol=lf")), ("reset_pkob4", ("text", "eol=lf")),
            ("read_udid_pkob4", ("text", "eol=lf")), ("*.cmd", ("text", "eol=crlf"))]
GITATTRIBUTES = GA_COMMENT + "\n" + "".join(f"{p} {' '.join(a)}\n" for p, a in GA_RULES)


def lf(b):
    return b.replace(b"\r\n", b"\n")


def ga_missing(text):
    """The GA_RULES that an existing .gitattributes does not (or no longer) satisfy.

    git applies the LAST line that matches a path, so for each required pattern only the last line
    naming exactly that pattern counts: a later `flash_pkob4 -text` or `eol=crlf` defeats an earlier
    correct line. (A broader glob such as `*` placed after it is not detected -- that would need git
    itself; appending the rules at the end, as copy mode does, always wins over such a glob.)"""
    last = {}
    for line in text.splitlines():
        tok = line.split("#", 1)[0].split()
        if tok:
            last[tok[0]] = set(tok[1:])
    return [(p, a) for p, a in GA_RULES if not set(a) <= last.get(p, set())]


def sync_gitattributes(dest, check):
    """Make sure DEST/.gitattributes carries the LF/CRLF rules the shims need; return 1 if --check
    found it missing or incomplete. Copy mode creates the file, or APPENDS the missing rules to an
    existing one (never rewrites the repo's own rules; appended lines win because git uses the last
    match)."""
    ga = os.path.join(dest, ".gitattributes")
    cur = None
    if os.path.exists(ga):
        with open(ga, "rb") as fh:
            cur = fh.read().decode("utf-8", errors="replace")
    missing = GA_RULES if cur is None else ga_missing(cur)
    if not missing:
        return 0
    if check:
        what = "MISSING  .gitattributes" if cur is None else \
            "DIFFERS  .gitattributes (lacks: " + ", ".join(f"{p} {' '.join(a)}" for p, a in missing) + ")"
        print(what)
        return 1
    os.makedirs(dest, exist_ok=True)
    if cur is None:
        text = GITATTRIBUTES
        eol = "\n"
    else:
        eol = "\r\n" if "\r\n" in cur else "\n"  # keep the file's own line-ending style
        text = ("" if cur == "" or cur.endswith("\n") else eol) + GA_COMMENT + eol \
            + "".join(f"{p} {' '.join(a)}{eol}" for p, a in missing)
    with open(ga, "ab" if cur is not None else "wb") as fh:
        fh.write(text.encode("utf-8"))
    print("wrote    .gitattributes" if cur is None else
          "updated  .gitattributes (+" + ", ".join(p for p, _ in missing) + ")")
    return 0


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
    bad += sync_gitattributes(dest, check)
    if check:
        print("in sync" if not bad else f"{bad} file(s) out of sync")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
