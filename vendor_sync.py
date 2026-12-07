"""vendor_sync.py -- copy this tool's runtime files into a repo's buildtools/_flash_reset_tools/.

  python vendor_sync.py DEST_DIR            copy (creates DEST_DIR; creates .gitattributes, or appends
                                            the LF/CRLF rules an existing one lacks)
  python vendor_sync.py DEST_DIR --check    compare only; exit 1 if any file differs or is missing, or
                                            .gitattributes does not make the shims LF / .cmd CRLF
                                            (judged by `git check-attr` when DEST is in a work tree)

The firmware repos vendor a copy of the tool (as they did with the old exes). Use --check to prove a
vendored copy is identical to the source of truth (line endings are ignored). The README of the
destination folder is repo-specific and is NOT touched.
"""
import fnmatch
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RUNTIME = ["pkob4/__init__.py", "pkob4/cli.py", "pkob4/gen4.py", "pkob4/ops.py", "pkob4/ops_ck.py", "pkob4/packs.py",
           "pkob4/dbg.py",
           "pkob4_cli.py", "requirements.txt",
           "flash_pkob4.cmd", "reset_pkob4.cmd", "read_udid_pkob4.cmd",
           "flash_pkob4", "reset_pkob4", "read_udid_pkob4",
           # nEDBG (Curiosity Nano) tool, through pymcuprog (requirements-nedbg.txt)
           "nedbg/__init__.py", "nedbg/cli.py", "nedbg/hexprep.py", "nedbg/parts.py",
           "nedbg_cli.py", "requirements-nedbg.txt",
           "flash_nedbg.cmd", "reset_nedbg.cmd", "flash_nedbg", "reset_nedbg"]
GA_COMMENT = "# POSIX shell shims must stay LF (bash cannot run a CRLF shebang script)"
# (pattern, attributes that must be set). The same six rules as this repo's own .gitattributes.
GA_RULES = [("flash_pkob4", ("text", "eol=lf")), ("reset_pkob4", ("text", "eol=lf")),
            ("read_udid_pkob4", ("text", "eol=lf")), ("*.cmd", ("text", "eol=crlf")),
            ("flash_nedbg", ("text", "eol=lf")), ("reset_nedbg", ("text", "eol=lf"))]
GITATTRIBUTES = GA_COMMENT + "\n" + "".join(f"{p} {' '.join(a)}\n" for p, a in GA_RULES)
# The files that must come out of git with these line endings (what the rules above are FOR).
SHIM_EOL = {"flash_pkob4": "lf", "reset_pkob4": "lf", "read_udid_pkob4": "lf",
            "flash_pkob4.cmd": "crlf", "reset_pkob4.cmd": "crlf", "read_udid_pkob4.cmd": "crlf",
            "flash_nedbg": "lf", "reset_nedbg": "lf", "flash_nedbg.cmd": "crlf", "reset_nedbg.cmd": "crlf"}


def lf(b):
    return b.replace(b"\r\n", b"\n")


def rule_of(name):
    """The GA_RULES pattern that is meant to cover this shim file."""
    return "*.cmd" if name.endswith(".cmd") else name


def attrs_from_git(dest):
    """What git REALLY applies to each shim file in DEST: {name: {"text": v, "eol": v}} from
    `git check-attr`, which honours every .gitattributes up the tree, .git/info/attributes and
    core.attributesFile, and last-match-wins across broad globs like `*`. None when git cannot answer
    (not installed, DEST missing, or not inside a work tree)."""
    if not os.path.isdir(dest):
        return None
    try:
        r = subprocess.run(["git", "-C", dest, "check-attr", "text", "eol", "--", *SHIM_EOL],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    got = {n: {"text": "unspecified", "eol": "unspecified"} for n in SHIM_EOL}
    for line in r.stdout.splitlines():
        try:
            path, attr, val = line.rsplit(": ", 2)
        except ValueError:
            return None
        if path in got:
            got[path][attr] = val
    return got


def attrs_in_file(text, name):
    """Fallback when git cannot be asked: the `text`/`eol` attributes `name` gets from this one
    .gitattributes text -- the LAST matching line wins, per attribute, as in git. It understands plain
    basename globs (`*`, `*.cmd`, `flash_*`), which is all a flat vendored folder uses; it is an
    approximation of git's matcher, which is why git is asked first."""
    got = {"text": "unspecified", "eol": "unspecified"}
    for line in text.splitlines():
        tok = line.split()
        if not tok or tok[0].startswith(("#", "[attr]")):
            continue
        pat = tok[0].lstrip("/")
        if "/" in pat or not fnmatch.fnmatchcase(name, pat):
            continue
        for t in tok[1:]:
            if t == "binary":                       # macro for -diff -merge -text
                got["text"] = "unset"
            elif t.startswith("-") and t[1:] in got:
                got[t[1:]] = "unset"
            elif t.startswith("!") and t[1:] in got:
                got[t[1:]] = "unspecified"
            elif "=" in t:
                k, v = t.split("=", 1)
                if k in got:
                    got[k] = v
            elif t in got:
                got[t] = "set"
    return got


def ga_missing(dest, text):
    """([GA_RULES that do not take effect], how it was judged "git"|"file").

    A shim is fine when it comes out with the required `eol` and `text` is not switched off; it does
    not matter WHICH line achieves that. A rule is reported when it is absent, commented out, or
    overridden later in the file by the same pattern or by a broader glob such as `* text eol=crlf`."""
    got, how = attrs_from_git(dest), "git"
    if got is None:
        got, how = {n: attrs_in_file(text, n) for n in SHIM_EOL}, "file"
    bad = {rule_of(n) for n, eol in SHIM_EOL.items() if got[n]["eol"] != eol or got[n]["text"] == "unset"}
    return [(p, a) for p, a in GA_RULES if p in bad], how


def sync_gitattributes(dest, check):
    """Make sure DEST/.gitattributes makes the shims come out LF and the .cmd files CRLF; return 1 if
    --check found it missing or ineffective. Copy mode creates the file, or APPENDS the rules that do
    not take effect to an existing one (never rewrites the repo's own rules; appended lines win
    because git uses the last match), then re-checks that they really took effect."""
    ga = os.path.join(dest, ".gitattributes")
    cur = None
    if os.path.exists(ga):
        with open(ga, "rb") as fh:
            cur = fh.read().decode("utf-8", errors="replace")
    if cur is None:
        if check:
            print("MISSING  .gitattributes")
            return 1
        missing, new = GA_RULES, GITATTRIBUTES
    else:
        missing, how = ga_missing(dest, cur)
        if not missing:
            return 0
        if check:
            print("DIFFERS  .gitattributes (missing or overridden: "
                  + ", ".join(f"{p} {' '.join(a)}" for p, a in missing) + f"; judged by {how})")
            return 1
        eol = "\r\n" if "\r\n" in cur else "\n"  # keep the file's own line-ending style
        add = ("" if cur == "" or cur.endswith("\n") else eol) + GA_COMMENT + eol \
            + "".join(f"{p} {' '.join(a)}{eol}" for p, a in missing)
        new = cur + add
    os.makedirs(dest, exist_ok=True)
    with open(ga, "wb") as fh:
        fh.write(new.encode("utf-8"))
    print("wrote    .gitattributes" if cur is None else
          "updated  .gitattributes (+" + ", ".join(p for p, _ in missing) + ")")
    still, how = ga_missing(dest, new)
    if still:  # something outside this file (info/attributes, a deeper file) still wins
        print("DIFFERS  .gitattributes (still overridden after the update: "
              + ", ".join(p for p, _ in still) + f"; judged by {how})")
        return 1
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
