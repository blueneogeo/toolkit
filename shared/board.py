#!/usr/bin/env python3
"""The project's GitHub board from the command line: ./build.sh board.

The board is a GitHub project (v2) named in the repo's .board file:
    owner = <user or org>
    project = <number>
Only that one board is ever read or changed. Cards are draft items; a card is
named by its step code at the end of its title ("(P3)") or at its start
("P3:"), by its item id, or by part of its title. A name that matches more than
one card lists them and changes nothing.

The board is read into a local copy (one GraphQL call per 100 cards) and every
command reads that copy. A change costs one call, without reading the board
first. With BOARD_LATER=1 changes are only noted in the copy, and `push` sends
them all in a few calls: for a round of many changes. The copy is shared by
every checkout of the repo on this Mac (~/Library/Caches/map-build/), behind a
file lock, so agents in other worktrees see the same board.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import time

HELP = """Usage: ./build.sh board [command] [arguments]

  (none) | list [column]   The cards by column, highest priority first.
  show <card>              One card in full.
  find <text>              Cards whose title or text holds <text>.
  add "<title>" --part <part> [--status <column>] [--priority <P>] [--body <text>]
                           A new card; the column defaults to Backlog.
  move <card> <column>     Moves a card: Backlog, Queued, Running,
                           "Waiting on owner" or Done.
  priority <card> <P>      Sets a card's priority (P0 to P3).
  edit <card> [--title <text>] [--body <text>] [--append <text>] [--part <part>]
                           Changes a card. --body replaces the text; --append
                           adds a paragraph after it.
  remove <card>            Archives a card (GitHub keeps it; it can come back).
  columns | parts | priorities
                           The board's columns, parts or priorities.
  pull                     Reads the board from GitHub again.
  push                     Sends the changes noted with BOARD_LATER=1.
  pending                  Lists the changes not sent yet.

The copy is read again by itself when it is older than 15 minutes, and by
`pull`. A change to a card's text checks GitHub's copy of that card first and
stops when someone changed it there since the last pull.
A card is its step code (P3), its item id or part of its title.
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
    return cfg["owner"], cfg["project"]


OWNER, NUMBER = config()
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
              ... on Issue { id title body updatedAt }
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
        exact = [i for i in self.cards if i["id"] == name]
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
            lines.append("m%d: updateProjectV2DraftIssue(input: {%s}) { draftIssue { id } }" % (n, ", ".join(parts)))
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
    d = graphql("query($id: ID!) { node(id: $id) { ... on DraftIssue { title body } } }", {"id": card["content"]["id"]})
    n = d.get("node") or {}
    return n.get("body", card["content"]["body"]) != card["content"]["body"] or n.get("title", card["title"]) != card["title"]


# --- commands -----------------------------------------------------------------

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
                print("  " + rank + i["title"] + ("  [" + part + "]" if part else ""))
        if b.data["pending"]:
            print("(" + str(len(b.data["pending"])) + " changes not sent: ./build.sh board push)")


def cmd_show(args):
    if not args:
        fail("show <card>")
    with Board() as b:
        i = b.find(" ".join(args))
        print(i["title"])
        print("column: " + column_of(i) + "   part: " + (i.get("part") or "") + "   priority: " + (i.get("priority") or "--") + "   id: " + i["id"])
        print()
        print(i["content"].get("body", ""))


def cmd_find(args):
    if not args:
        fail("find <text>")
    q = " ".join(args).lower()
    with Board() as b:
        for i in b.cards:
            if q in i["title"].lower() or q in i["content"].get("body", "").lower():
                print(column_of(i).ljust(18) + i["title"])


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
            if i["content"].get("type") != "DraftIssue":
                fail("only draft cards can change their text here; '" + i["title"] + "' is an issue or pull request")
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
        change(b, {"kind": "archive", "item": i["id"]})
        print("archived: " + i["title"])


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
        "move": cmd_move, "priority": cmd_priority, "edit": cmd_edit, "remove": cmd_remove,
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
