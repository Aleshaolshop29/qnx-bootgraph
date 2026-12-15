"""BootGraph command line interface.

  python3 -m qnxbootgraph check  <project> [--json] [--html FILE] [--fix FILE]
  python3 -m qnxbootgraph graph  <project> [--html FILE]
  python3 -m qnxbootgraph rules
  python3 -m qnxbootgraph explain BG009
"""
from __future__ import annotations

import argparse
import difflib
import os
import sys

from .core import RULES, boot_graph, check_project, fix_buildfile, scan_project
from .report import html_report, json_report, text_report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="qnxbootgraph",
                                 description="Cross-artifact consistency checker and boot-graph "
                                             "visualiser for QNX 8.0 projects (host-based, no licence).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check a QNX project directory")
    c.add_argument("project")
    c.add_argument("--json", action="store_true")
    c.add_argument("--html", metavar="FILE")
    c.add_argument("--fix", metavar="FILE", help="write a buildfile with safe fixes applied")
    c.add_argument("--graph", action="store_true", help="also print the boot graph")
    g = sub.add_parser("graph", help="print/write the boot graph")
    g.add_argument("project")
    g.add_argument("--html", metavar="FILE")
    sub.add_parser("rules", help="list all rules")
    e = sub.add_parser("explain", help="explain one rule")
    e.add_argument("rule")
    args = ap.parse_args(argv)

    if args.cmd == "rules":
        for rid, (sev, title, doc) in RULES.items():
            print(f"{rid}  {sev:7s}  {title}\n         {doc}")
        return 0
    if args.cmd == "explain":
        rid = args.rule.upper()
        if rid not in RULES:
            print(f"unknown rule {rid}; try: qnxbootgraph rules", file=sys.stderr)
            return 2
        sev, title, doc = RULES[rid]
        print(f"{rid} ({sev}): {title}\nQNX SDP 8.0 reference: {doc}")
        return 0

    if not os.path.isdir(args.project):
        print(f"not a directory: {args.project}", file=sys.stderr)
        return 2
    proj = scan_project(args.project)
    findings = check_project(proj)
    graph = boot_graph(proj)

    if args.cmd == "graph":
        if args.html:
            with open(args.html, "w", encoding="utf-8") as fh:
                fh.write(html_report(args.project, findings, graph))
            print(f"wrote {args.html}")
        else:
            for e_ in graph["edges"]:
                print(f"{e_['from']} --{e_['label']}--> {e_['to']}")
        return 0

    # check
    if args.html:
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(html_report(args.project, findings, graph))
    if args.fix:
        if not proj.buildfiles:
            print("no buildfile to fix", file=sys.stderr)
            return 2
        bf = proj.buildfiles[0]
        fixed = fix_buildfile(bf)
        with open(args.fix, "w", encoding="utf-8") as fh:
            fh.write(fixed)
        diff = difflib.unified_diff(
            ("\n".join(bf.lines) + "\n").splitlines(keepends=True),
            fixed.splitlines(keepends=True),
            fromfile=os.path.basename(bf.path), tofile=os.path.basename(args.fix))
        sys.stdout.writelines(diff)
        print(f"wrote fixed buildfile to {args.fix}")
    if args.json:
        print(json_report(args.project, findings, graph))
    else:
        print(text_report(args.project, findings, graph if args.graph else None))
    return 1 if any(f.severity == "error" for f in findings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
