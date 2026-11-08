#!/usr/bin/env python3
# Copyright The Zephyr Project Contributors
# SPDX-License-Identifier: Apache-2.0
"""List PRs from https://pr-dashboard.zephyrproject.io/ needing attention.

By default mirrors the dashboard's "Needs 1 More Approval" table (manifest repo only):
  - assignee is also the author: exactly one approval and no change requests
  - otherwise: the assignee approved, nobody else did, and no change requests

With --unassigned, mirrors the "Unassigned" table instead: non-draft PRs without
an assignee. With --assignee, lists all PRs assigned to the given user(s).

--no-reviews keeps only PRs nobody but the author has reviewed or commented on.
Without --unassigned or --assignee it applies to all PRs. The dashboard data does
not record every review comment, so candidates are confirmed through the GitHub
GraphQL API, which needs an authenticated gh CLI.

Output is sorted oldest first (by creation date, or last update with --sort updated).
"""

import argparse
import fnmatch
import json
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://pr-dashboard.zephyrproject.io"
GRAPHQL_BATCH = 50
ACTIVITY_LISTS = ("approved", "previously_approved", "blocking", "commented")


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


def touched_by_others(key, pr, users):
    """True if the dashboard data records a review or comment by someone but the author."""
    if pr["approved"] or pr["blocked"] or pr["assignee_approved"]:
        return True
    return any(name != pr["author"] and key in v.get(lst, [])
               for name, v in users.items() for lst in ACTIVITY_LISTS)


def github_untouched(org, repo, candidates):
    """Yield (number, pr) from candidates that have no review or comment on GitHub from
    anyone but the author or a bot, preserving order."""
    fields = ("author { login } "
              "reviews(first: 100) { nodes { author { __typename login } } } "
              "comments(first: 100) { nodes { author { __typename login } } }")
    for i in range(0, len(candidates), GRAPHQL_BATCH):
        batch = candidates[i:i + GRAPHQL_BATCH]
        body = " ".join(f"pr{n}: pullRequest(number: {n}) {{ {fields} }}" for n, _ in batch)
        query = f'query {{ repository(owner: "{org}", name: "{repo}") {{ {body} }} }}'
        try:
            res = subprocess.run(["gh", "api", "graphql", "-f", f"query={query}"],
                                 capture_output=True, text=True, check=True)
        except FileNotFoundError:
            sys.exit("--no-reviews needs the gh CLI (https://cli.github.com/)")
        except subprocess.CalledProcessError as e:
            sys.exit(f"gh api graphql failed: {e.stderr.strip()}")
        data = json.loads(res.stdout)["data"]["repository"]
        for n, pr in batch:
            node = data.get(f"pr{n}")
            if node is None:
                continue
            author = (node["author"] or {}).get("login")
            others = [a for item in node["reviews"]["nodes"] + node["comments"]["nodes"]
                      if (a := item["author"]) and a["__typename"] != "Bot"
                      and a["login"] != author]
            if not others:
                yield n, pr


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
    parser.add_argument("--no-reviews", action="store_true",
                        help="only PRs with no reviews or comments from anyone but the "
                             "author (bots ignored; queries GitHub through gh)")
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
    users = fetch("users.json") if args.user or args.no_reviews else {}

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
    elif args.no_reviews:
        wanted, what = (lambda pr: True), "are open"
    else:
        wanted, what = needs_one_more, "need one more approval"
    if args.no_reviews:
        what += " with no reviews or comments"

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
        if args.no_reviews and touched_by_others(key, pr, users):
            continue
        selected.append((int(number), pr))

    selected.sort(key=lambda item: item[1][ts_field])
    if args.no_reviews:
        confirmed = []
        for item in github_untouched(org, repo, selected):
            confirmed.append(item)
            if len(confirmed) == args.limit:
                break
        selected = confirmed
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
