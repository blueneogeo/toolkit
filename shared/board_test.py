"""board.py against a made-up GitHub: no network, no real board. python3 shared/board_test.py"""

import contextlib
import importlib.util
import io
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("board.py")


def load(folder, repo="me/app"):
    """board.py as a module, in a folder with a .board of its own and a copy of its own."""
    Path(folder, ".board").write_text("owner = me\nproject = 1\n" + ("repo = " + repo + "\n" if repo else ""))
    os.system("git init -q " + folder)
    here = os.getcwd()
    os.chdir(folder)
    try:
        spec = importlib.util.spec_from_file_location("board", SCRIPT)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    finally:
        os.chdir(here)
    m.CACHE_DIR = folder
    m.CACHE = os.path.join(folder, "copy.json")
    return m


class Fake:
    """GitHub's answers; keeps every mutation it was sent."""

    def __init__(self):
        self.sent = []
        status = {"id": "F1", "name": "Status", "options": [{"id": "o1", "name": "Backlog"}, {"id": "o2", "name": "Done"}]}
        part = {"id": "F2", "name": "Part", "options": [{"id": "o3", "name": "Roads"}]}
        self.fields = [status, part]
        self.items = [self.draft("I1", "Old card"), self.issue("I2", 7, "Clouds")]

    def draft(self, item, title):
        return {"id": item, "isArchived": False, "content": {"__typename": "DraftIssue", "id": "D" + item, "title": title, "body": "text", "updatedAt": ""},
                "fieldValues": {"nodes": []}}

    def issue(self, item, number, title):
        return {"id": item, "isArchived": False, "fieldValues": {"nodes": []},
                "content": {"__typename": "Issue", "id": "S" + item, "number": number, "state": "OPEN", "title": title, "body": "text", "updatedAt": "",
                            "repository": {"nameWithOwner": "me/app"}, "comments": {"totalCount": 1, "nodes": [{"body": "shadows first", "createdAt": "2026-01-02T00:00:00Z"}]}}}

    def __call__(self, query, variables=None):
        if query.startswith("mutation"):
            self.sent.append(query)
            out = {}
            for name, kind, rest in re.findall(r"(\w+): (\w+)\(input: \{(.*)", query):
                item = re.search(r'itemId: "(\w+)"', rest)
                if kind == "addProjectV2DraftIssue":
                    out[name] = {"projectItem": {"id": "N" + name, "content": {"id": "DN" + name}}}
                elif kind == "convertProjectV2DraftIssueItemToIssue":
                    out[name] = {"item": {"id": item.group(1), "content": {"id": "S" + item.group(1), "number": 40 + int(name[1:])}}}
                else:
                    out[name] = {}
            return out
        if "repositoryOwner" in query:
            return {"repositoryOwner": {"projectV2": {"id": "P", "fields": {"nodes": self.fields},
                                                      "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.items}}}}
        if "repository(" in query:
            return {"repository": {"id": "R"}}
        c = next(i["content"] for i in self.items if i["content"]["id"] == variables["id"])
        return {"node": {**c, "comments": {**c.get("comments", {"nodes": []}), "pageInfo": {"hasNextPage": False, "endCursor": None}}}}


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.b = load(self.folder.name)
        self.gh = self.b.graphql = Fake()

    def tearDown(self):
        self.folder.cleanup()

    def run_board(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.b.main(list(args))
        return out.getvalue()

    def test_a_note_goes_to_the_issue_by_number(self):
        self.run_board("note", "#7", "Owner: shadows on the land first")
        self.assertIn('addComment(input: {subjectId: "SI2", body: "Owner: shadows on the land first"})', self.gh.sent[-1])
        self.assertIn("Clouds", self.run_board("find", "on the land first"))

    def test_show_prints_the_notes_with_the_date_here(self):
        os.environ["TZ"] = "Europe/Amsterdam"
        time.tzset()
        self.gh.items[1]["content"]["comments"]["nodes"][0]["createdAt"] = "2026-01-01T23:30:00Z"
        out = self.run_board("show", "7")
        self.assertIn("--- 2026-01-02\nshadows first", out)

    def test_a_draft_takes_no_note(self):
        with self.assertRaises(SystemExit):
            self.run_board("note", "Old card", "text")
        self.assertEqual(self.gh.sent, [])

    def test_a_new_card_becomes_an_issue(self):
        self.run_board("add", "New card", "--part", "Roads")
        self.assertTrue(any("convertProjectV2DraftIssueItemToIssue" in q for q in self.gh.sent))
        self.assertIn("#40  New card", self.run_board("list"))

    def test_without_a_repo_cards_stay_drafts(self):
        with tempfile.TemporaryDirectory() as folder:
            self.b = load(folder, repo="")
            self.gh = self.b.graphql = Fake()
            self.run_board("add", "New card", "--part", "Roads")
            self.assertFalse(any("ToIssue" in q for q in self.gh.sent))
            self.run_board("edit", "Old card", "--append", "more")
            self.assertIn("updateProjectV2DraftIssue", self.gh.sent[-1])

    def test_issues_converts_only_the_drafts(self):
        self.assertIn("made 1 issues", self.run_board("issues"))
        self.assertEqual(len(self.gh.sent), 1)
        self.assertIn('itemId: "I1"', self.gh.sent[0])
        self.assertNotIn('itemId: "I2"', self.gh.sent[0])

    def test_an_issue_changes_its_text_as_an_issue(self):
        self.run_board("edit", "#7", "--append", "more")
        self.assertIn('updateIssue(input: {id: "SI2", body: "text\\n\\nmore"})', self.gh.sent[-1])

    def test_close_notes_moves_and_closes(self):
        self.run_board("close", "#7", "Works in the app")
        sent = "\n".join(self.gh.sent)
        self.assertIn("addComment", sent)
        self.assertIn('singleSelectOptionId: "o2"', sent)
        self.assertIn("stateReason: COMPLETED", sent)

    def test_remove_closes_an_open_issue_as_not_planned(self):
        self.run_board("remove", "#7")
        sent = "\n".join(self.gh.sent)
        self.assertIn("stateReason: NOT_PLANNED", sent)
        self.assertIn("archiveProjectV2Item", sent)


if __name__ == "__main__":
    unittest.main()
