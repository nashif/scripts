#!/usr/bin/env python3
# Copyright The Zephyr Project Contributors
# SPDX-License-Identifier: Apache-2.0
"""List PRs from https://pr-dashboard.zephyrproject.io/ needing attention.

By default mirrors the dashboard's "Needs 1 More Approval" table (manifest repo only):
  - assignee is also the author: exactly one approval and no change requests
  - otherwise: the assignee approved, nobody else did, and no change requests

With --unassigned, mirrors the "Unassigned" table instead: non-draft PRs without
an assignee. With --assignee, lists all PRs assigned to the given user(s).

Output is sorted oldest first (by creation date, or last update with --sort updated).
"""

import argparse
import fnmatch
import json
import sys
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://pr-dashboard.zephyrproject.io"


def fetch(name):
    with urllib.request.urlopen(f"{BASE_URL}/{name}", timeout=60) as resp:
        return json.load(resp)


def needs_one_more(pr):
    if pr["assignee_names"] and pr["author"] in pr["assignee_names"]:
        return pr["approved"] == 1 and pr["blocked"] == 0
    return pr["assignee_approved"] == 1 and pr["blocked"] == 0 and pr["approved"] == 0


def is_unassigned(pr):
    return not pr["assignee_names"] and not pr["draft"]


def assignee_logins(pr):
    """Assignee names without the '+' (approved) / '-' (changes requested) prefix."""
    return {n.lstrip("+-").lower() for n in pr["assignee_names"]}


def hidden_for(key, pr, users, me, check_assignee):
    """Dashboard's 'hide no-op PRs' filter for the given user(s)."""
    if pr["author"] in me:
        return True
    if any(key in users.get(name, {}).get("approved", []) for name in me):
        return True
    # Still waiting on an assignee approval that someone else must give
    if check_assignee and pr["assignee_approved"] == 0:
        pending = [n for n in pr["assignee_names"] if n != pr["author"]]
        if pending and not any(n in me for n in pending):
            return True
    return False


def age_days(ts):
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - dt).days


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--unassigned", action="store_true",
                      help="list unassigned non-draft PRs instead of PRs needing one "
                           "more approval")
    mode.add_argument("--assignee", action="append", default=[], metavar="LOGIN",
                      help="list all PRs assigned to this user instead of PRs needing "
                           "one more approval (repeatable)")
    parser.add_argument("--sort", choices=["created", "updated"], default="created",
                        help="timestamp used for oldest-first ordering (default: created)")
    parser.add_argument("--branch", action="append", default=[],
                        help="base branch name or glob, e.g. main or 'v4.*-branch' "
                             "(repeatable; default: all)")
    parser.add_argument("--no-drafts", action="store_true", help="skip draft PRs")
    parser.add_argument("--mergeable", action="store_true",
                        help="only PRs GitHub reports as mergeable")
    parser.add_argument("--ci-passing", action="store_true",
                        help="only PRs whose CI passes")
    parser.add_argument("--user", action="append", default=[],
                        help="GitHub login; hide PRs this user authored or already "
                             "approved (repeatable)")
    parser.add_argument("--limit", type=int, default=0, help="print at most N PRs")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    output.add_argument("-q", "--numbers-only", action="store_true",
                        help="print only PR numbers, one per line")
    args = parser.parse_args()

    metadata = fetch("metadata.json")
    prs = fetch("prs.json")
    users = fetch("users.json") if args.user else {}

    org = metadata["org"]
    repo = metadata["manifest_repo"]
    ts_field = f"{args.sort}_at"

    if args.unassigned:
        wanted, what = is_unassigned, "are unassigned"
    elif args.assignee:
        logins = {a.lower() for a in args.assignee}

        def wanted(pr):
            return not assignee_logins(pr).isdisjoint(logins)
        what = f"are assigned to {', '.join(args.assignee)}"
    else:
        wanted, what = needs_one_more, "need one more approval"

    selected = []
    for key, pr in prs.items():
        pr_repo, number = key.split("/", 1)
        if pr_repo != repo or not wanted(pr):
            continue
        if args.branch and not any(fnmatch.fnmatchcase(pr["base"], b) for b in args.branch):
            continue
        if args.no_drafts and pr.get("draft"):
            continue
        if args.mergeable and not pr.get("mergeable"):
            continue
        if args.ci_passing and not pr.get("ci_passes"):
            continue
        if args.user and hidden_for(key, pr, users, args.user,
                                    not (args.unassigned or args.assignee)):
            continue
        selected.append((int(number), pr))

    selected.sort(key=lambda item: item[1][ts_field])
    if args.limit > 0:
        selected = selected[:args.limit]

    if args.numbers_only:
        for n, _ in selected:
            print(n)
        return

    if args.json:
        out = [{"number": n, "url": f"https://github.com/{org}/{repo}/pull/{n}", **pr}
               for n, pr in selected]
        json.dump(out, sys.stdout, indent=2)
        print()
        return

    print(f"{len(selected)} PRs in {org}/{repo} {what} "
          f"(oldest {args.sort} first)\n")
    print(f"{'PR':>6}  {'Age':>5}  {'Created':10}  {'Branch':12}  {'Author':20}  {'Assignees':24}  Title")
    for n, pr in selected:
        print(f"{n:>6}  {age_days(pr[ts_field]):>4}d  {pr['created_at'][:10]:10}  {pr['base'][:12]:12}  "
              f"{pr['author'][:20]:20}  {','.join(pr['assignee_names'])[:24]:24}  "
              f"{pr['title']}")


if __name__ == "__main__":
    main()
