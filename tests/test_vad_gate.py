"""Security boundary tests: committed data and server-provided approval, no PR code execution."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "vad_gate.py"
spec = importlib.util.spec_from_file_location("vad_gate", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
vad = gate.vad


class GitHubRequests(unittest.TestCase):
    def test_api_urls_do_not_add_a_root_trailing_slash(self):
        with patch.dict(gate.os.environ, {"GITHUB_TOKEN": "fixture"}), patch.object(gate, "urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b"{}"
            api = gate.GitHub("example/project")
            for path, expected in (("", "https://api.github.com/repos/example/project"),
                                   ("pulls/7", "https://api.github.com/repos/example/project/pulls/7"),
                                   ("graphql", "https://api.github.com/graphql")):
                api.request(path)
                self.assertEqual(send.call_args[0][0].full_url, expected)


class FakeGitHub:
    repository = "example/project"

    def __init__(self, head):
        self.pr = {"number": 7, "state": "open", "head": {"sha": head},
                   "base": {"ref": "main", "repo": {"full_name": self.repository}}}
        self.comments = []
        self.permission = {"permission": "admin", "role_name": "admin", "user": {"id": 123}}
        self.fail_permission = False
        self.change_head = False
        self.pr_reads = 0
        self.run = {"event": "pull_request", "workflow_id": 10,
                    "path": ".github/workflows/ci.yml", "head_sha": head}
        self.associated = [self.pr]

    def get(self, path):
        if path == "":
            return {"private": False, "default_branch": "main"}
        if path == "pulls/7":
            self.pr_reads += 1
            if self.change_head and self.pr_reads > 1:
                changed = deepcopy(self.pr)
                changed["head"]["sha"] = "f" * 40
                return changed
            return self.pr
        if path.startswith("collaborators/"):
            if self.fail_permission:
                raise ValueError("GitHub permission lookup failed")
            return self.permission
        if path == "actions/runs/1":
            return self.run
        if path == "actions/workflows/ci.yml":
            return {"id": 10}
        raise AssertionError("Unexpected API request: " + path)

    def items(self, path):
        if path == "issues/7/comments":
            return iter(self.comments)
        if path.startswith("commits/"):
            return iter(self.associated)
        raise AssertionError("Unexpected list request: " + path)

    def comment_state(self, node_id):
        item = next(comment for comment in self.comments if comment["node_id"] == node_id)
        return {"__typename": "IssueComment", "body": item["body"],
                "author": {"login": item["user"]["login"], "databaseId": item["user"]["id"]},
                "lastEditedAt": "2026-12-10T01:00:00Z" if item.get("server_edited") else None}


class TrustedGate(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.git("init", "-q")
        (self.root / "app.py").write_text("answer = 42\n")
        (self.root / ".vad/changes").mkdir(parents=True)
        (self.root / ".vad/ci-change-id").write_text("demo\n")
        self.record_path = self.root / ".vad/changes/demo.json"
        self.document = {"schema_version": 1, "plan": {
            "title": "Trusted approval", "owner": "Maintainer", "risk": "High",
            "purpose": "Protect authorization", "environment": "Fixture",
            "recovery": "Revert without data loss", "impact": {
                "paths": "API path", "data": "No writes", "permissions": "Authorization",
                "regression": "Existing behavior"},
            "criteria": {"AC-1": "Only authorized access"},
            "checks": {"security": {"criteria": ["AC-1"], "procedure": "Run denial cases", "expected": "Denied"}}},
            "results": [], "approvals": []}
        self.commit()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-C", str(self.root), *args],
            capture_output=True, check=True).stdout

    def commit(self):
        self.git("add", "app.py")
        current = vad.context(self.root, self.document["plan"])
        self.document["results"] = [{"check": "security", "state": "Pass", "observed": "Denied",
            "evidence": "fixture test report", "context": current, "time": "2026-12-10T00:00:00Z", "head": "a" * 40}]
        self.record_path.write_text(json.dumps(self.document))
        self.git("add", ".")
        self.git("commit", "-qm", "Candidate")
        self.head = self.git("rev-parse", "HEAD").decode().strip()
        self.tree = gate.CommitTree(self.root, self.head)
        self.api = FakeGitHub(self.head)

    def inspect(self):
        self.api.pr_reads = 0
        return gate.evaluate(self.api, 7, self.tree)

    def comment(self, state=None, identifier=1):
        state = state or self.inspect()
        return {"id": identifier, "node_id": "node-" + str(identifier), "body": state["required_approval"],
                "user": {"id": 123, "login": "Richard-JHLee", "type": "User"},
                "created_at": "2026-12-10T01:00:00Z", "updated_at": "2026-12-10T01:00:00Z",
                "html_url": f"https://github.com/example/project/pull/7#issuecomment-{identifier}"}

    def test_git_object_fingerprint_matches_committed_worktree(self):
        self.assertEqual(self.tree.snapshot(), vad.source_snapshot(self.root))
        (self.root / "app.py").write_text("uncommitted = True\n")
        self.assertNotEqual(self.tree.snapshot(), vad.source_snapshot(self.root))
        self.api.comments = [self.comment()]
        self.assertEqual(self.inspect()["decision"], "Ready")

    def test_local_forged_approval_is_not_authentication(self):
        self.document["approvals"] = [{"reviewer": "Richard-JHLee", "context": self.document["results"][0]["context"],
            "results_digest": vad.digest(self.document["results"]), "time": "2026-12-10T01:00:00Z", "gate": "merge"}]
        self.commit()
        self.assertEqual(self.inspect()["decision"], "Not ready")
        self.assertIsNone(self.inspect()["github_approval"])

    def test_authenticated_admin_approves_exact_binding(self):
        self.api.comments = [self.comment()]
        state = self.inspect()
        self.assertEqual(state["decision"], "Ready")
        self.assertEqual(state["github_approval"]["login"], "Richard-JHLee")
        self.assertEqual(state["github_approval"]["head"], self.head)
        self.assertEqual(state["gaps"], [])

    def test_wrong_identity_role_binding_and_head_are_rejected(self):
        original = self.comment()
        for label in ("binding", "head", "bot", "id", "edited", "role"):
            with self.subTest(label=label):
                item = deepcopy(original)
                self.api.permission = {"permission": "admin", "user": {"id": 123}}
                if label == "binding":
                    item["body"] = "VAD approve " + self.head + " " + "0" * 64
                elif label == "head":
                    item["body"] = item["body"].replace(self.head, "a" * 40)
                elif label == "bot":
                    item["user"]["type"] = "Bot"
                elif label == "id":
                    item["user"]["id"] = 999
                elif label == "edited":
                    item["updated_at"] = "2026-12-10T02:00:00Z"
                else:
                    self.api.permission["permission"] = "write"
                self.api.comments = [item]
                self.assertEqual(self.inspect()["decision"], "Not ready")

    def test_current_maintainer_role_is_supported(self):
        self.api.comments = [self.comment()]
        self.api.permission = {"permission": "write", "role_name": "maintain", "user": {"id": 123}}
        self.assertEqual(self.inspect()["decision"], "Ready")

    def test_edited_deleted_and_revoked_approvals_do_not_pass(self):
        item = self.comment()
        self.api.comments = [item]
        self.assertEqual(self.inspect()["decision"], "Ready")
        item["updated_at"] = "2026-12-10T03:00:00Z"
        self.assertEqual(self.inspect()["decision"], "Not ready")
        self.api.comments = []
        self.assertEqual(self.inspect()["decision"], "Not ready")
        approve = self.comment(identifier=1)
        revoke = self.comment(identifier=2)
        revoke["body"] = "VAD revoke " + self.head
        self.api.comments = [revoke, approve]
        self.assertEqual(self.inspect()["decision"], "Not ready")
        self.api.comments.append(self.comment(identifier=3))
        self.assertEqual(self.inspect()["decision"], "Ready")

    def test_changed_record_cannot_reuse_approval(self):
        old = self.comment()
        self.document["plan"]["purpose"] = "Different authorization requirement"
        self.commit()
        self.api.comments = [old]
        self.assertEqual(self.inspect()["decision"], "Not ready")

    def test_permission_errors_and_head_races_fail_closed(self):
        self.api.comments = [self.comment()]
        self.api.fail_permission = True
        with self.assertRaises(ValueError):
            self.inspect()
        self.api.fail_permission = False
        self.api.change_head = True
        with self.assertRaises(ValueError):
            self.inspect()

    def test_critical_is_still_blocked_even_with_authentication(self):
        self.document["plan"]["risk"] = "Critical"
        self.commit()
        self.api.comments = [self.comment()]
        self.assertEqual(self.inspect()["decision"], "Not ready")

    def test_candidate_python_code_is_never_executed(self):
        marker = self.root.parent / (self.root.name + "-executed")
        (self.root / "tools").mkdir()
        (self.root / "tools/vad.py").write_text("from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('executed')\nraise RuntimeError('candidate code ran')\n")
        self.commit()
        self.api.comments = [self.comment()]
        self.assertEqual(self.inspect()["decision"], "Ready")
        self.assertFalse(marker.exists())

    def test_symlinked_records_and_submodules_are_rejected(self):
        self.record_path.unlink()
        self.record_path.symlink_to(self.root / "app.py")
        self.git("add", ".")
        self.git("commit", "-qm", "Symlink")
        head = self.git("rev-parse", "HEAD").decode().strip()
        tree = gate.CommitTree(self.root, head)
        with self.assertRaises(ValueError):
            tree.file(".vad/changes/demo.json")
        self.git("update-index", "--add", "--cacheinfo", "160000," + head + ",module")
        self.git("commit", "-qm", "Submodule")
        with self.assertRaises(ValueError):
            gate.CommitTree(self.root, self.git("rev-parse", "HEAD").decode().strip())

    def test_discovery_uses_verified_workflow_identity(self):
        event = {"workflow_run": {"id": 1}}
        self.assertEqual(gate.discover(self.api, event), 7)
        self.api.run["workflow_id"] = 99
        with self.assertRaises(ValueError):
            gate.discover(self.api, event)
        self.api.run["event"] = "push"
        self.assertIsNone(gate.discover(self.api, event))
        self.assertIsNone(gate.discover(self.api, {"issue": {"number": 7}}))
        event = {"issue": {"number": 7, "pull_request": {"url": "server"}},
                 "action": "created", "comment": self.comment()}
        self.assertEqual(gate.discover(self.api, event), 7)
        event["comment"]["body"] = "Unrelated discussion"
        self.assertIsNone(gate.discover(self.api, event))
        event["action"] = "edited"
        event["changes"] = {"body": {"from": self.comment()["body"]}}
        self.assertEqual(gate.discover(self.api, event), 7)
        event["issue"]["state"] = "closed"
        self.assertIsNone(gate.discover(self.api, event))

    def test_ambiguous_pr_head_is_rejected(self):
        other = deepcopy(self.api.pr)
        other["number"] = 8
        self.api.associated.append(other)
        with self.assertRaises(ValueError):
            self.inspect()

    def test_missing_permission_does_not_authorize_and_api_errors_block(self):
        self.api.comments = [self.comment()]
        original = self.api.get
        def missing(path):
            if path.startswith("collaborators/"):
                raise gate.GitHubError(404)
            return original(path)
        self.api.get = missing
        self.assertEqual(self.inspect()["decision"], "Not ready")

    def test_same_second_edit_is_rejected_using_server_edit_history(self):
        item = self.comment()
        item["server_edited"] = True
        self.assertEqual(item["created_at"], item["updated_at"])
        self.api.comments = [item]
        self.assertEqual(self.inspect()["decision"], "Not ready")

    def test_mismatched_or_unavailable_graphql_evidence_fails_closed(self):
        self.api.comments = [self.comment()]
        original = self.api.comment_state
        for field, value in (("body", "Different review"), ("author", None), ("__typename", "PullRequest")):
            with self.subTest(field=field):
                def changed(node_id):
                    state = original(node_id)
                    state[field] = value
                    return state
                self.api.comment_state = changed
                self.assertEqual(self.inspect()["decision"], "Not ready")
        def unavailable(node_id):
            raise ValueError("GitHub could not verify comment edit history")
        self.api.comment_state = unavailable
        with self.assertRaises(ValueError):
            self.inspect()


if __name__ == "__main__":
    unittest.main()
