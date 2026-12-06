#!/usr/bin/env python3
"""The project's GitHub board from the command line: ./build.sh board.

The board is a GitHub project (v2) named in the repo's .board file:
    owner = <user or org>
    project = <number>
Only that one board is ever read or changed. Cards are draft items; a card is
named by its step code at the end of its title ("(P3)") or at its start
("P3:"), by its item id, or by part of its title. A name that matches more than
one card lists them and changes nothing.
"""

import json
import os
import re
import subprocess
import sys

HELP = """Usage: ./build.sh board [command] [arguments]

  (none) | list [column]   The cards by column, or one column's cards.
  show <card>              One card in full.
  find <text>              Cards whose title or text holds <text>.
  add "<title>" --part <part> [--status <column>] [--body <text>]
                           A new card; the column defaults to Backlog.
  move <card> <column>     Moves a card: Backlog, Queued, Running,
                           "Waiting on owner" or Done.
  edit <card> [--title <text>] [--body <text>] [--part <part>]
                           Changes a card.
  remove <card>            Archives a card (GitHub keeps it; it can come back).
  columns | parts          The board's columns or parts.

A card is its step code (P3), its item id or part of its title.
The board is the one in .board at the repo's root; nothing else is touched.
"""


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


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        fail(r.stderr.strip() or "gh " + " ".join(args) + " failed")
    return r.stdout


def gh_json(*args):
    return json.loads(gh(*args, "--format", "json"))


def project_id():
    return gh_json("project", "view", NUMBER, "--owner", OWNER)["id"]


def fields():
    out = {}
    for f in gh_json("project", "field-list", NUMBER, "--owner", OWNER)["fields"]:
        out[f["name"]] = f
    return out


def option(fields_, field, name):
    f = fields_.get(field)
    if not f or "options" not in f:
        fail("the board has no " + field + " field")
    for o in f["options"]:
        if o["name"].lower() == name.lower():
            return f["id"], o["id"]
    fail(field + " has no '" + name + "'; it has: " + ", ".join(o["name"] for o in f["options"]))


def items():
    return gh_json("project", "item-list", NUMBER, "--owner", OWNER, "--limit", "1000")["items"]


def find_card(name, all_items=None, retry=True):
    all_items = all_items if all_items is not None else items()
    exact = [i for i in all_items if i["id"] == name]
    if exact:
        return exact[0]
    code = [i for i in all_items if re.search(r"\(" + re.escape(name) + r"\)\s*$", i["title"]) or i["title"].startswith(name + ":")]
    if len(code) == 1:
        return code[0]
    text = [i for i in all_items if name.lower() in i["title"].lower()]
    if len(text) == 1:
        return text[0]
    many = code or text
    if not many and retry:
        # a card just added takes GitHub a few seconds to list
        import time
        time.sleep(4)
        return find_card(name, None, False)
    if not many:
        fail("no card matches '" + name + "'")
    print("board: '" + name + "' matches " + str(len(many)) + " cards; name one:", file=sys.stderr)
    for i in many[:20]:
        print("  " + i["id"] + "  " + i["title"], file=sys.stderr)
    sys.exit(1)


def column_of(i):
    return i.get("status") or "(none)"


def cmd_list(args):
    all_items = items()
    order = [o["name"] for o in fields().get("Status", {}).get("options", [])]
    want = args[0].lower() if args else None
    for col in order + ["(none)"]:
        cards = [i for i in all_items if column_of(i) == col]
        if not cards or (want and col.lower() != want):
            continue
        print("== " + col + " (" + str(len(cards)) + ")")
        for i in cards:
            part = i.get("part") or ""
            print("  " + i["title"] + ("  [" + part + "]" if part else ""))


def cmd_show(args):
    if not args:
        fail("show <card>")
    i = find_card(" ".join(args))
    print(i["title"])
    print("column: " + column_of(i) + "   part: " + (i.get("part") or "") + "   id: " + i["id"])
    print()
    print((i.get("content") or {}).get("body", ""))


def cmd_find(args):
    if not args:
        fail("find <text>")
    q = " ".join(args).lower()
    for i in items():
        body = (i.get("content") or {}).get("body", "")
        if q in i["title"].lower() or q in body.lower():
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


def set_select(pid, item_id, field_id, option_id):
    gh("project", "item-edit", "--id", item_id, "--project-id", pid, "--field-id", field_id, "--single-select-option-id", option_id)


def cmd_add(args):
    f, rest = flags(args, {"part", "status", "body"})
    if not rest:
        fail('add "<title>" --part <part> [--status <column>] [--body <text>]')
    if "part" not in f:
        fail("add needs --part (./build.sh board parts lists them)")
    fs = fields()
    status = option(fs, "Status", f.get("status", "Backlog"))
    part = option(fs, "Part", f["part"])
    r = gh_json("project", "item-create", NUMBER, "--owner", OWNER, "--title", " ".join(rest), "--body", f.get("body", ""))
    pid = project_id()
    set_select(pid, r["id"], *status)
    set_select(pid, r["id"], *part)
    print("added to " + f.get("status", "Backlog") + ": " + " ".join(rest))


def cmd_move(args):
    if len(args) < 2:
        fail("move <card> <column>")
    i = find_card(args[0])
    status = option(fields(), "Status", " ".join(args[1:]))
    set_select(project_id(), i["id"], *status)
    print("moved to " + " ".join(args[1:]) + ": " + i["title"])


def cmd_edit(args):
    if not args:
        fail("edit <card> [--title ...] [--body ...] [--part ...]")
    f, rest = flags(args, {"title", "body", "part"})
    if not rest or not f:
        fail("edit <card> [--title ...] [--body ...] [--part ...]")
    i = find_card(" ".join(rest))
    content = i.get("content") or {}
    if "title" in f or "body" in f:
        if content.get("type") != "DraftIssue":
            fail("only draft cards can change their text here; '" + i["title"] + "' is an issue or pull request")
        e = ["project", "item-edit", "--id", content["id"]]
        if "title" in f:
            e += ["--title", f["title"]]
        if "body" in f:
            e += ["--body", f["body"]]
        gh(*e)
    if "part" in f:
        set_select(project_id(), i["id"], *option(fields(), "Part", f["part"]))
    print("edited: " + f.get("title", i["title"]))


def cmd_remove(args):
    if not args:
        fail("remove <card>")
    i = find_card(" ".join(args))
    gh("project", "item-archive", NUMBER, "--owner", OWNER, "--id", i["id"])
    print("archived: " + i["title"])


def cmd_options(field):
    for o in fields().get(field, {}).get("options", []):
        print(o["name"])


def main(argv):
    if argv and argv[0] in ("help", "-h", "--help"):
        print(HELP)
        return
    cmd, args = (argv[0], argv[1:]) if argv else ("list", [])
    table = {
        "list": cmd_list, "show": cmd_show, "find": cmd_find, "add": cmd_add,
        "move": cmd_move, "edit": cmd_edit, "remove": cmd_remove,
        "columns": lambda a: cmd_options("Status"), "parts": lambda a: cmd_options("Part"),
    }
    if cmd not in table:
        print(HELP)
        fail("no command '" + cmd + "'")
    table[cmd](args)


if __name__ == "__main__":
    main(sys.argv[1:])
