#!/usr/bin/env python3
"""The project's GitHub board from the command line: ./build.sh board.

The board is a GitHub project (v2) named in the repo's .board file:
    owner = <user or org>
    project = <number>
    repo = <owner>/<name>   (optional: cards are issues of this repository)
Only that one board, and the issues on it, are ever read or changed. Without
`repo` a card is a draft item, with one text and no log. With it every new card
is an issue: a number, a text, and notes with their date. A card is named by
its issue number ("#12"), by its step code at the end of its title ("(P3)") or
at its start ("P3:"), by its item id, or by part of its title. A name that
matches more than one card lists them and changes nothing.

The board is read into a local copy (one GraphQL call per 100 cards) and every
command reads that copy. A change costs one call, without reading the board
first. With BOARD_LATER=1 changes are only noted in the copy, and `push` sends
them all in a few calls: for a round of many changes. The copy is shared by
every checkout of the repo on this Mac (~/Library/Caches/map-build/), behind a
file lock, so agents in other worktrees see the same board.
"""

import calendar
import fcntl
import json
import os
import re
import subprocess
import sys
import time

HELP = """Usage: ./build.sh board [command] [arguments]

  (none) | list [column]   The cards by column, highest priority first.
  show <card>              One card in full, with its notes, read from GitHub.
  find <text>              Cards whose title, text or notes hold <text>.
  note <card> <text>       Adds a note with today's date: a decision and why, a
                           measurement, an open question. Issues only.
  add "<title>" --part <part> [--status <column>] [--priority <P>] [--body <text>]
                           A new card; the column defaults to Backlog.
  move <card> <column>     Moves a card: Backlog, Queued, Running,
                           "Waiting on owner" or Done.
  priority <card> <P>      Sets a card's priority (P0 to P3).
  edit <card> [--title <text>] [--body <text>] [--append <text>] [--part <part>]
                           Changes a card. --body replaces the text; --append
                           adds a paragraph after it.
  picture <card> <file>... [--note <text>]
                           Puts pictures on a card's issue: each is stored on
                           the repo's branch card-pictures and shown in one
                           comment, with <text> above them. Never a picture
                           someone else owns.
  close <card> [<text>]    The work is done: a last note, Done, the issue closed.
  remove <card>            Archives a card (GitHub keeps it; it can come back).
                           Its issue is closed as not planned, unless closed.
  issues                   Makes an issue of every draft card, on the same card.
  columns | parts | priorities
                           The board's columns, parts or priorities.
  pull                     Reads the board from GitHub again.
  push                     Sends the changes noted with BOARD_LATER=1.
  pending                  Lists the changes not sent yet.

The copy is read again by itself when it is older than 15 minutes, and by
`pull`. A change to a card's text checks GitHub's copy of that card first and
stops when someone changed it there since the last pull.
A card is its issue number (#12), its step code (P3), its item id or part of
its title. A commit that names #12 shows up in that issue.
The board is the one in .board at the repo's root; nothing else is touched.
"""

STALE_S = 15 * 60
BATCH = 25  # mutations sent in one call


def fail(msg):
    print("board: " + msg, file=sys.stderr)
    sys.exit(1)


def config():
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    path = os.path.join(root or ".", ".board")
    if not os.path.exists(path):
        fail("no .board file at the repo's root (owner = ..., project = ...)")
    cfg = {}
    for line in open(path):
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    if "owner" not in cfg or "project" not in cfg:
        fail(".board needs owner and project")
    if "repo" in cfg and cfg["repo"].count("/") != 1:
        fail(".board: repo is <owner>/<name>")
    return cfg["owner"], cfg["project"], cfg.get("repo", "")


OWNER, NUMBER, REPO = config()
CACHE_DIR = os.path.expanduser("~/Library/Caches/map-build")
CACHE = os.path.join(CACHE_DIR, "board-" + OWNER + "-" + NUMBER + ".json")


# --- GitHub -------------------------------------------------------------------

def graphql(query, variables=None):
    args = ["gh", "api", "graphql", "-f", "query=" + query]
    for k, v in (variables or {}).items():
        args += ["-F" if isinstance(v, int) else "-f", k + "=" + str(v)]
    for attempt in range(4):
        r = subprocess.run(args, capture_output=True, text=True)
        if r.returncode == 0:
            out = json.loads(r.stdout)
            if out.get("errors"):
                fail("GitHub: " + "; ".join(e.get("message", "") for e in out["errors"]))
            return out["data"]
        err = r.stderr.strip()
        if "rate limit" in err.lower() and attempt < 3:
            # GitHub's limit on bursts: wait and try again rather than give up
            time.sleep(20 * (attempt + 1))
            continue
        fail(err or "gh api graphql failed")


ITEMS_QUERY = """
query($owner: String!, $number: Int!, $after: String) {
  repositoryOwner(login: $owner) {
    ... on ProjectV2Owner {
      projectV2(number: $number) {
        id
        fields(first: 50) {
          nodes {
            ... on ProjectV2SingleSelectField { id name options { id name } }
          }
        }
        items(first: 100, after: $after) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id
            isArchived
            content {
              __typename
              ... on DraftIssue { id title body updatedAt }
              ... on Issue { id number state title body updatedAt repository { nameWithOwner }
                             comments(last: 50) { totalCount nodes { body createdAt } } }
              ... on PullRequest { id title body updatedAt }
            }
            fieldValues(first: 20) {
              nodes {
                ... on ProjectV2ItemFieldSingleSelectValue {
                  name
                  field { ... on ProjectV2SingleSelectField { name } }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def card_of(node):
    c = node.get("content") or {}
    card = {
        "id": node["id"],
        "title": c.get("title", ""),
        "content": {"type": c.get("__typename", ""), "id": c.get("id", ""), "body": c.get("body", "")},
        "updated": c.get("updatedAt", ""),
    }
    if c.get("__typename") == "Issue":
        card["number"] = c["number"]
        card["content"].update(state=c["state"], repo=c["repository"]["nameWithOwner"],
                               notes=[[n["createdAt"], n["body"]] for n in c["comments"]["nodes"]])
    for v in node["fieldValues"]["nodes"]:
        if v and v.get("field"):
            card[v["field"]["name"].lower()] = v["name"]
    return card


def fetch():
    cards, fields, pid, after = [], {}, None, None
    while True:
        d = graphql(ITEMS_QUERY, {"owner": OWNER, "number": int(NUMBER), **({"after": after} if after else {})})
        p = (d.get("repositoryOwner") or {}).get("projectV2")
        if not p:
            fail("no project " + NUMBER + " for " + OWNER)
        pid = p["id"]
        for f in p["fields"]["nodes"]:
            if f:
                fields[f["name"]] = f
        cards += [card_of(n) for n in p["items"]["nodes"] if n and not n["isArchived"]]
        if not p["items"]["pageInfo"]["hasNextPage"]:
            break
        after = p["items"]["pageInfo"]["endCursor"]
    return {"project": pid, "fields": fields, "cards": cards, "pulled": time.time(), "pending": []}


# --- the local copy -------------------------------------------------------------

class Board:
    """The local copy, held under a lock for one command."""

    def __enter__(self):
        os.makedirs(CACHE_DIR, exist_ok=True)
        self.lock = open(CACHE + ".lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.data = json.load(open(CACHE)) if os.path.exists(CACHE) else None
        if self.data is None or time.time() - self.data.get("pulled", 0) > STALE_S:
            self.refresh()
            self.save()
        return self

    def refresh(self):
        pending = (self.data or {}).get("pending", [])
        self.data = fetch()
        self.data["pending"] = pending
        for op in pending:  # changes not sent yet stay visible in the copy
            apply_local(self, op)

    def save(self):
        tmp = CACHE + ".tmp"
        with open(tmp, "w") as out:
            json.dump(self.data, out)
        os.replace(tmp, CACHE)

    def __exit__(self, *exc):
        fcntl.flock(self.lock, fcntl.LOCK_UN)
        self.lock.close()

    @property
    def cards(self):
        return self.data["cards"]

    def option(self, field, name):
        f = self.data["fields"].get(field)
        if not f or "options" not in f:
            fail("the board has no " + field + " field")
        for o in f["options"]:
            if o["name"].lower() == name.lower() or o["name"].split(" ")[0].lower() == name.lower():
                return f["id"], o["id"], o["name"]
        fail(field + " has no '" + name + "'; it has: " + ", ".join(o["name"] for o in f["options"]))

    def find(self, name):
        exact = [i for i in self.cards if i["id"] == name or (i.get("number") and name.lstrip("#") == str(i["number"]))]
        if exact:
            return exact[0]
        code = [i for i in self.cards if re.search(r"\(" + re.escape(name) + r"\)\s*$", i["title"]) or i["title"].startswith(name + ":")]
        if len(code) == 1:
            return code[0]
        text = [i for i in self.cards if name.lower() in i["title"].lower()]
        if len(text) == 1:
            return text[0]
        many = code or text
        if not many:
            fail("no card matches '" + name + "' (a card added on GitHub since the last pull? ./build.sh board pull)")
        print("board: '" + name + "' matches " + str(len(many)) + " cards; name one:", file=sys.stderr)
        for i in many[:20]:
            print("  " + i["id"] + "  " + i["title"], file=sys.stderr)
        sys.exit(1)


def apply_local(b, op):
    """Shows a change in the copy."""
    if op["kind"] == "add":
        card = {"id": op["temp"], "title": op["title"], "content": {"type": "DraftIssue", "id": "", "body": op["body"]}, "updated": ""}
        for name, (_, _, value) in op["fields"].items():
            card[name.lower()] = value
        b.cards.append(card)
        return
    card = next((c for c in b.cards if c["id"] == op["item"]), None)
    if card is None:
        return
    if op["kind"] == "field":
        card[op["name"].lower()] = op["value"]
    elif op["kind"] == "text":
        if "title" in op:
            card["title"] = op["title"]
        if "body" in op:
            card["content"]["body"] = op["body"]
    elif op["kind"] == "archive":
        b.cards.remove(card)
    elif op["kind"] == "note":
        card["content"].setdefault("notes", []).append([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), op["body"]])
    elif op["kind"] == "close":
        card["content"]["state"] = "CLOSED"


def later():
    return os.environ.get("BOARD_LATER", "") not in ("", "0")


def change(b, op):
    apply_local(b, op)
    b.data["pending"].append(op)
    if not later():
        send(b)
    b.save()


# --- sending ------------------------------------------------------------------

def quote(s):
    return json.dumps(s)


CONVERT_BATCH = 10  # GitHub limits how fast issues are made


def to_issues(items):
    """Makes an issue of each draft item, by item id. The card keeps its id and fields."""
    made = {}
    if not items:
        return made
    owner, name = REPO.split("/")
    d = graphql("query($o: String!, $n: String!) { repository(owner: $o, name: $n) { id } }", {"o": owner, "n": name})
    repo = d["repository"]["id"]
    for k in range(0, len(items), CONVERT_BATCH):
        body = "\n".join(
            "i%d: convertProjectV2DraftIssueItemToIssue(input: {itemId: %s, repositoryId: %s}) { item { id content { ... on Issue { id number } } } }"
            % (n, quote(item), quote(repo)) for n, item in enumerate(items[k:k + CONVERT_BATCH]))
        d = graphql("mutation {\n" + body + "\n}")
        for n, item in enumerate(items[k:k + CONVERT_BATCH]):
            got = d["i%d" % n]["item"]
            made[item] = (got["id"], got["content"]["id"], got["content"]["number"])
    return made


def note_issue(card, made):
    """A card in the copy that became an issue."""
    item, issue, number = made
    card["id"], card["number"] = item, number
    card["content"].update(type="Issue", id=issue, state="OPEN", repo=REPO, notes=card["content"].get("notes", []))


def send(b):
    """Sends the noted changes: new cards first (their ids are needed), then the rest in batches."""
    pending = b.data["pending"]
    if not pending:
        return 0
    pid = b.data["project"]
    adds = [op for op in pending if op["kind"] == "add"]
    rest = [dict(op) for op in pending if op["kind"] != "add"]
    ids = {}
    for k in range(0, len(adds), BATCH):
        chunk = adds[k:k + BATCH]
        body = "\n".join(
            "a%d: addProjectV2DraftIssue(input: {projectId: %s, title: %s, body: %s}) { projectItem { id content { ... on DraftIssue { id } } } }"
            % (n, quote(pid), quote(op["title"]), quote(op["body"])) for n, op in enumerate(chunk))
        d = graphql("mutation {\n" + body + "\n}")
        for n, op in enumerate(chunk):
            item = d["a%d" % n]["projectItem"]
            ids[op["temp"]] = item["id"]
            for card in b.cards:
                if card["id"] == op["temp"]:
                    card["id"], card["content"]["id"] = item["id"], item["content"]["id"]
            for field_id, option_id, _ in op["fields"].values():
                rest.insert(0, {"kind": "field", "item": item["id"], "field": field_id, "option": option_id})
    if REPO:
        made = to_issues(list(ids.values()))
        for card in b.cards:
            if card["id"] in made:
                note_issue(card, made[card["id"]])
    lines = []
    for n, op in enumerate(rest):
        item = ids.get(op.get("item"), op.get("item"))
        if op["kind"] == "field":
            lines.append("m%d: updateProjectV2ItemFieldValue(input: {projectId: %s, itemId: %s, fieldId: %s, value: {singleSelectOptionId: %s}}) { projectV2Item { id } }"
                         % (n, quote(pid), quote(item), quote(op["field"]), quote(op["option"])))
        elif op["kind"] == "text":
            draft = op["draft"] or next((c["content"]["id"] for c in b.cards if c["id"] == item), "")
            parts = ["draftIssueId: " + quote(draft)]
            if "title" in op:
                parts.append("title: " + quote(op["title"]))
            if "body" in op:
                parts.append("body: " + quote(op["body"]))
            if next((c["content"]["type"] for c in b.cards if c["content"].get("id") == draft), "DraftIssue") == "Issue":
                parts[0] = "id: " + quote(draft)
                lines.append("m%d: updateIssue(input: {%s}) { issue { id } }" % (n, ", ".join(parts)))
            else:
                lines.append("m%d: updateProjectV2DraftIssue(input: {%s}) { draftIssue { id } }" % (n, ", ".join(parts)))
        elif op["kind"] in ("note", "close"):
            issue = op["issue"] or next((c["content"]["id"] for c in b.cards if c["id"] == item), "")
            if op["kind"] == "note":
                lines.append("m%d: addComment(input: {subjectId: %s, body: %s}) { commentEdge { node { id } } }" % (n, quote(issue), quote(op["body"])))
            else:
                lines.append("m%d: closeIssue(input: {issueId: %s, stateReason: %s}) { issue { id } }" % (n, quote(issue), op["reason"]))
        elif op["kind"] == "archive":
            lines.append("m%d: archiveProjectV2Item(input: {projectId: %s, itemId: %s}) { item { id } }" % (n, quote(pid), quote(item)))
    for k in range(0, len(lines), BATCH):
        graphql("mutation {\n" + "\n".join(lines[k:k + BATCH]) + "\n}")
    b.data["pending"] = []
    return len(pending)


def changed_on_github(card):
    """Whether GitHub's copy of a card's text differs from ours: someone edited it since the pull."""
    if card["id"].startswith("new-") or not card["content"].get("id"):
        return False
    d = graphql("query($id: ID!) { node(id: $id) { ... on DraftIssue { title body } ... on Issue { title body } } }", {"id": card["content"]["id"]})
    n = d.get("node") or {}
    return n.get("body", card["content"]["body"]) != card["content"]["body"] or n.get("title", card["title"]) != card["title"]


# --- commands -----------------------------------------------------------------

def number_of(i):
    return "#" + str(i["number"]) + "  " if i.get("number") else ""


def own_issue(i):
    """Whether the card is an issue this command may change: one of .board's repository."""
    return i["content"].get("type") == "Issue" and bool(REPO) and i["content"].get("repo", "").lower() == REPO.lower()


def column_of(i):
    return i.get("status") or "(none)"


def cmd_list(args):
    with Board() as b:
        order = [o["name"] for o in b.data["fields"].get("Status", {}).get("options", [])]
        ranks = [o["name"] for o in b.data["fields"].get("Priority", {}).get("options", [])]
        want = " ".join(args).lower() if args else None
        for col in order + ["(none)"]:
            cards = [i for i in b.cards if column_of(i) == col]
            if not cards or (want and col.lower() != want):
                continue
            print("== " + col + " (" + str(len(cards)) + ")")
            # highest priority first; a card without one comes last
            cards.sort(key=lambda i: ranks.index(i["priority"]) if i.get("priority") in ranks else len(ranks))
            for i in cards:
                part = i.get("part") or ""
                rank = (i.get("priority") or "--").split(" ")[0] + "  " if ranks else ""
                print("  " + rank + number_of(i) + i["title"] + ("  [" + part + "]" if part else ""))
        if b.data["pending"]:
            print("(" + str(len(b.data["pending"])) + " changes not sent: ./build.sh board push)")


def cmd_show(args):
    if not args:
        fail("show <card>")
    with Board() as b:
        i = b.find(" ".join(args))
        notes = i["content"].get("notes", [])
        if i["content"].get("type") == "Issue":
            notes = read_issue(i)
            b.save()
        print(number_of(i) + i["title"])
        print("column: " + column_of(i) + "   part: " + (i.get("part") or "") + "   priority: " + (i.get("priority") or "--") + "   id: " + i["id"])
        print()
        print(i["content"].get("body", ""))
        for at, text in notes:
            print("\n--- " + local_day(at) + "\n" + text)


def local_day(at):
    """The day of a GitHub time (UTC) on this Mac's clock."""
    return time.strftime("%Y-%m-%d", time.localtime(calendar.timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ"))))


def read_issue(i):
    """The issue's text and all its notes as they are on GitHub now; the copy gets them too."""
    notes, after = [], None
    while True:
        n = graphql("query($id: ID!, $after: String) { node(id: $id) { ... on Issue { title body state "
                    "comments(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { body createdAt } } } } }",
                    {"id": i["content"]["id"], **({"after": after} if after else {})})["node"]
        notes += [[c["createdAt"], c["body"]] for c in n["comments"]["nodes"]]
        if not n["comments"]["pageInfo"]["hasNextPage"]:
            break
        after = n["comments"]["pageInfo"]["endCursor"]
    i["title"] = n["title"]
    i["content"].update(body=n["body"], state=n["state"], notes=notes)
    return notes


def cmd_find(args):
    if not args:
        fail("find <text>")
    q = " ".join(args).lower()
    with Board() as b:
        for i in b.cards:
            texts = [i["title"], i["content"].get("body", "")] + [n[1] for n in i["content"].get("notes", [])]
            if any(q in t.lower() for t in texts):
                print(column_of(i).ljust(18) + number_of(i) + i["title"])


def flags(args, names):
    out, rest = {}, []
    k = 0
    while k < len(args):
        a = args[k]
        if a.startswith("--") and a[2:] in names:
            if k + 1 >= len(args):
                fail(a + " needs a value")
            out[a[2:]] = args[k + 1]
            k += 2
        else:
            rest.append(a)
            k += 1
    return out, rest


def cmd_add(args):
    f, rest = flags(args, {"part", "status", "body", "priority"})
    if not rest:
        fail('add "<title>" --part <part> [--status <column>] [--priority <P>] [--body <text>]')
    if "part" not in f:
        fail("add needs --part (./build.sh board parts lists them)")
    with Board() as b:
        fields = {"Status": b.option("Status", f.get("status", "Backlog")), "Part": b.option("Part", f["part"])}
        if "priority" in f:
            fields["Priority"] = b.option("Priority", f["priority"])
        title = " ".join(rest)
        change(b, {"kind": "add", "temp": "new-%d" % int(time.time() * 1000), "title": title, "body": f.get("body", ""), "fields": fields})
        print(("noted" if later() else "added") + " to " + fields["Status"][2] + ": " + title)


def set_field(args, field, usage):
    if len(args) < 2:
        fail(usage)
    with Board() as b:
        i = b.find(args[0])
        field_id, option_id, value = b.option(field, " ".join(args[1:]))
        change(b, {"kind": "field", "item": i["id"], "name": field, "field": field_id, "option": option_id, "value": value})
        print(field.lower() + " " + value + ": " + i["title"])


def cmd_move(args):
    set_field(args, "Status", "move <card> <column>")


def cmd_priority(args):
    set_field(args, "Priority", "priority <card> <P>")


def cmd_edit(args):
    if not args:
        fail("edit <card> [--title ...] [--body ...] [--append ...] [--part ...]")
    f, rest = flags(args, {"title", "body", "append", "part"})
    if not rest or not f:
        fail("edit <card> [--title ...] [--body ...] [--append ...] [--part ...]")
    with Board() as b:
        i = b.find(" ".join(rest))
        if {"title", "body", "append"} & f.keys():
            if i["content"].get("type") != "DraftIssue" and not own_issue(i):
                fail("'" + i["title"] + "' is a pull request, or an issue outside .board's repo: its text stays")
            if not later() and changed_on_github(i):
                b.refresh()
                b.save()
                fail("'" + i["title"] + "' changed on GitHub since the last pull; the copy is read again: look at it (show) and edit again")
            op = {"kind": "text", "item": i["id"], "draft": i["content"]["id"]}
            if "title" in f:
                op["title"] = f["title"]
            if "body" in f:
                op["body"] = f["body"]
            if "append" in f:
                op["body"] = (op.get("body", i["content"].get("body", "")).rstrip() + "\n\n" + f["append"]).strip()
            change(b, op)
        if "part" in f:
            field_id, option_id, value = b.option("Part", f["part"])
            change(b, {"kind": "field", "item": i["id"], "name": "Part", "field": field_id, "option": option_id, "value": value})
        print("edited: " + f.get("title", i["title"]))


def cmd_remove(args):
    if not args:
        fail("remove <card>")
    with Board() as b:
        i = b.find(" ".join(args))
        if own_issue(i) and i["content"].get("state") == "OPEN":
            change(b, {"kind": "close", "item": i["id"], "issue": i["content"]["id"], "reason": "NOT_PLANNED"})
        change(b, {"kind": "archive", "item": i["id"]})
        print("archived: " + i["title"])


def noteworthy(b, name):
    i = b.find(name)
    if not own_issue(i) and not (REPO and i["id"].startswith("new-")):
        fail("'" + i["title"] + "' is no issue of .board's repo (./build.sh board issues makes issues of the drafts)")
    return i


def cmd_note(args):
    if len(args) < 2 or not args[1].strip():
        fail("note <card> <text>")
    with Board() as b:
        i = noteworthy(b, args[0])
        change(b, {"kind": "note", "item": i["id"], "issue": i["content"]["id"], "body": " ".join(args[1:])})
        print("noted on " + number_of(i) + i["title"])


PICTURES = "card-pictures"


def rest(method, path, fields=None):
    args = ["gh", "api", "-X", method, "repos/" + REPO + path]
    if fields is not None:
        args += ["--input", "-"]
    r = subprocess.run(args, input=json.dumps(fields) if fields is not None else None, capture_output=True, text=True)
    return r.returncode, (json.loads(r.stdout) if r.stdout.strip().startswith(("{", "[")) else {}), r.stderr.strip()


def pictures_branch():
    """The branch that holds the cards' pictures, made with no history of its own the first time."""
    code, _, _ = rest("GET", "/git/ref/heads/" + PICTURES)
    if code == 0:
        return
    code, tree, err = rest("POST", "/git/trees", {"tree": [{"path": "README.md", "mode": "100644", "type": "blob",
                                                         "content": "Pictures shown on the board's cards (./build.sh board picture).\n"}]})
    if code != 0:
        fail("could not make the pictures' tree: " + err)
    code, commit, err = rest("POST", "/git/commits", {"message": "Pictures for the board's cards", "tree": tree["sha"], "parents": []})
    if code != 0:
        fail("could not make the pictures' first commit: " + err)
    code, _, err = rest("POST", "/git/refs", {"ref": "refs/heads/" + PICTURES, "sha": commit["sha"]})
    if code != 0:
        fail("could not make the branch " + PICTURES + ": " + err)


def cmd_picture(args):
    note, files = "", []
    i = 0
    while i < len(args):
        if args[i] == "--note" and i + 1 < len(args):
            note = args[i + 1]
            i += 2
            continue
        files.append(args[i])
        i += 1
    if len(files) < 2:
        fail("picture <card> <file>... [--note <text>]")
    card, files = files[0], files[1:]
    if not REPO:
        fail("pictures need repo in .board")
    for f in files:
        if not os.path.isfile(f):
            fail("no file " + f)
    with Board() as b:
        i = noteworthy(b, card)
    pictures_branch()
    number = number_of(i).strip().lstrip("#").strip() or "card"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shown = []
    for n, f in enumerate(files):
        name = os.path.splitext(os.path.basename(f))[0]
        small = os.path.join(CACHE_DIR, "picture-" + stamp + "-" + str(n) + ".jpg")
        os.makedirs(CACHE_DIR, exist_ok=True)
        r = subprocess.run(["sips", "-Z", "1600", "-s", "format", "jpeg", "-s", "formatOptions", "85", f, "--out", small],
                           capture_output=True, text=True)
        if r.returncode != 0:
            fail("could not shrink " + f + ": " + r.stderr.strip())
        import base64
        data = base64.b64encode(open(small, "rb").read()).decode()
        os.remove(small)
        path = number + "/" + stamp + "-" + str(n) + "-" + re.sub(r"[^A-Za-z0-9_-]+", "-", name) + ".jpg"
        code, _, err = rest("PUT", "/contents/" + path, {"message": "#" + number + ": " + name, "content": data, "branch": PICTURES})
        if code != 0:
            fail("could not store " + f + ": " + err)
        shown.append("![" + name + "](https://github.com/" + REPO + "/blob/" + PICTURES + "/" + path + "?raw=true)")
    body = ((note + "\n\n") if note else "") + "\n\n".join(shown)
    with Board() as b:
        i = noteworthy(b, card)
        change(b, {"kind": "note", "item": i["id"], "issue": i["content"]["id"], "body": body})
        print("pictures on " + number_of(i) + i["title"] + " (" + str(len(files)) + ")")


def cmd_close(args):
    if not args:
        fail("close <card> [<text>]")
    with Board() as b:
        i = noteworthy(b, args[0])
        if len(args) > 1:
            change(b, {"kind": "note", "item": i["id"], "issue": i["content"]["id"], "body": " ".join(args[1:])})
        field_id, option_id, value = b.option("Status", "Done")
        change(b, {"kind": "field", "item": i["id"], "name": "Status", "field": field_id, "option": option_id, "value": value})
        change(b, {"kind": "close", "item": i["id"], "issue": i["content"]["id"], "reason": "COMPLETED"})
        print("closed: " + number_of(i) + i["title"])


def cmd_issues(args):
    if not REPO:
        fail(".board names no repo (repo = <owner>/<name>)")
    with Board() as b:
        if b.data["pending"]:
            fail("changes not sent yet: ./build.sh board push first")
        b.refresh()
        drafts = [c for c in b.cards if c["content"]["type"] == "DraftIssue"]
        made = to_issues([c["id"] for c in drafts])
        for c in drafts:
            note_issue(c, made[c["id"]])
            print(number_of(c) + c["title"])
        b.save()
        print("made " + str(len(drafts)) + " issues")


def cmd_options(field):
    with Board() as b:
        for o in b.data["fields"].get(field, {}).get("options", []):
            print(o["name"])


def cmd_pull(args):
    with Board() as b:
        b.refresh()
        b.save()
        print("read " + str(len(b.cards)) + " cards" + (", " + str(len(b.data["pending"])) + " changes not sent" if b.data["pending"] else ""))


def cmd_push(args):
    with Board() as b:
        n = send(b)
        b.save()
        print("sent " + str(n) + " changes")


def cmd_pending(args):
    with Board() as b:
        names = {c["id"]: c["title"] for c in b.cards}
        for op in b.data["pending"]:
            what = op.get("value") or ("title/text" if op["kind"] == "text" else op["kind"])
            print(op["kind"].ljust(8) + str(what).ljust(20) + (op.get("title") or names.get(op.get("item"), "")))


def main(argv):
    if argv and argv[0] in ("help", "-h", "--help"):
        print(HELP)
        return
    cmd, args = (argv[0], argv[1:]) if argv else ("list", [])
    table = {
        "list": cmd_list, "show": cmd_show, "find": cmd_find, "add": cmd_add,
        "note": cmd_note, "picture": cmd_picture, "close": cmd_close, "issues": cmd_issues, "move": cmd_move, "priority": cmd_priority, "edit": cmd_edit, "remove": cmd_remove,
        "pull": cmd_pull, "push": cmd_push, "pending": cmd_pending,
        "columns": lambda a: cmd_options("Status"), "parts": lambda a: cmd_options("Part"),
        "priorities": lambda a: cmd_options("Priority"),
    }
    if cmd not in table:
        print(HELP)
        fail("no command '" + cmd + "'")
    table[cmd](args)


if __name__ == "__main__":
    main(sys.argv[1:])
