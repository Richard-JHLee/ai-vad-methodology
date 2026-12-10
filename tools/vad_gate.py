#!/usr/bin/env python3
"""Inspect committed PR data with a trusted checker and GitHub approval evidence."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# With python -I, add only this trusted script directory, never the candidate tree.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import vad


STATUS = "VAD authenticated gate"
SHA = r"[0-9a-f]{40}"


class GitHubError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__("GitHub API failed (HTTP " + str(code) + ")")


class GitHub:
    def __init__(self, repository):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or any(part in (".", "..") for part in repository.split("/")):
            raise ValueError("Invalid GitHub repository")
        self.repository = repository
        self.token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if not self.token:
            raise ValueError("A GitHub token is required; never put it in PR data")

    def request(self, path, data=None):
        url = "https://api.github.com/graphql" if path == "graphql" else "https://api.github.com/repos/" + self.repository + ("/" + path if path else "")
        request = Request(url,
            data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json", "Content-Type": "application/json",
                     "User-Agent": "VAD-trusted-gate"})
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read(10 * 1024 * 1024 + 1)
                if len(body) > 10 * 1024 * 1024:
                    raise ValueError("GitHub response exceeds size limit")
                return json.loads(body)
        except HTTPError as error:
            raise GitHubError(error.code) from None
        except URLError:
            raise ValueError("GitHub API connection failed") from None

    def get(self, path):
        return self.request(path)

    def items(self, path):
        for page in range(1, 101):
            values = self.get(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
            if not isinstance(values, list):
                raise ValueError("Expected a GitHub list response")
            yield from values
            if len(values) < 100:
                return
        raise ValueError("GitHub pagination limit reached; refusing incomplete evidence")

    def publish(self, head, state, description, url=None):
        if not re.fullmatch(SHA, head):
            raise ValueError("Invalid status target SHA")
        data = {"state": state, "context": STATUS, "description": description}
        if url:
            data["target_url"] = url
        self.request("statuses/" + head, data)

    def comment_state(self, node_id):
        response = self.request("graphql", {
            "query": "query($id:ID!){node(id:$id){__typename ... on IssueComment{body lastEditedAt author{login ... on User{databaseId}}}}}",
            "variables": {"id": node_id}})
        if response.get("errors"):
            raise ValueError("GitHub could not verify comment edit history")
        return response.get("data", {}).get("node")


class CommitTree:
    def __init__(self, repository, head):
        if not re.fullmatch(SHA, head):
            raise ValueError("Invalid candidate SHA")
        self.repository, self.head = Path(repository), head
        self.entries = {}
        for entry in vad.git(self.repository, "ls-tree", "-r", "-z", head).split(b"\0"):
            if entry:
                info, name = entry.split(b"\t", 1)
                mode, kind, oid = info.split()
                if kind != b"blob" or mode not in (b"100644", b"100755", b"120000"):
                    raise ValueError("Submodules or unsupported tree entries are not allowed")
                self.entries[name] = (mode, oid.decode())

    def blob(self, oid, limit=64 * 1024 * 1024):
        # shortcut: reject blobs above 64 MiB, stream when larger source repositories are needed.
        if int(vad.git(self.repository, "cat-file", "-s", oid)) > limit:
            raise ValueError("Candidate blob exceeds size limit")
        return vad.git(self.repository, "cat-file", "blob", oid)

    def file(self, name):
        entry = self.entries.get(name.encode())
        if entry is None or entry[0] == b"120000":
            raise ValueError("Missing or symlinked VAD file: " + name)
        return self.blob(entry[1], 1024 * 1024)

    def snapshot(self):
        result = hashlib.sha256()
        for name, (mode, oid) in sorted(self.entries.items()):
            if name == b".vad" or name.startswith(b".vad/"):
                continue
            kind = b"link" if mode == b"120000" else b"executable" if mode == b"100755" else b"file"
            result.update(name + b"\0" + kind + b"\0" + hashlib.sha256(self.blob(oid)).digest())
        return result.hexdigest()


def authorized(api, user, permissions):
    if not isinstance(user, dict):
        return False
    login = user.get("login", "")
    if user.get("type") != "User" or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
        return False
    if login not in permissions:
        try:
            permissions[login] = api.get("collaborators/" + login + "/permission")
        except GitHubError as error:
            if error.code != 404:
                raise
            permissions[login] = {}
    role = permissions[login]
    return (type(user.get("id")) is int and user["id"] > 0
        and (role.get("user") or {}).get("id") == user["id"]
        and (role.get("permission") in ("admin", "maintain") or role.get("role_name") == "maintain"))


def approval(api, number, head, binding):
    receipt, permissions = None, {}
    for comment in sorted(api.items(f"issues/{number}/comments"), key=lambda item: item["id"]):
        body = (comment.get("body") or "").strip()
        match = re.fullmatch(r"VAD approve (" + SHA + r") ([0-9a-f]{64})", body)
        revoke = body == "VAD revoke " + head
        if not revoke and (not match or match[1] != head):
            continue
        user = comment.get("user") or {}
        login = user.get("login", "")
        if not authorized(api, user, permissions):
            continue
        receipt = None
        if not revoke and match[2] == binding and comment.get("created_at") and comment.get("created_at") == comment.get("updated_at"):
            state = api.comment_state(comment["node_id"])
            if (not state or state.get("__typename") != "IssueComment" or state.get("lastEditedAt") is not None
                or state.get("body") != comment["body"] or (state.get("author") or {}).get("databaseId") != user["id"]):
                continue
            receipt = {"login": login, "user_id": user["id"], "comment_id": comment["id"],
                       "url": comment["html_url"], "created_at": comment["created_at"],
                       "head": head, "binding": binding, "unedited_verified": True}
    return receipt


def pull_request(api, number):
    pr = api.get(f"pulls/{number}")
    metadata = api.get("")
    if metadata.get("private"):
        raise ValueError("This version fetches only public repositories")
    if pr.get("state") != "open" or pr["base"]["ref"] != metadata["default_branch"]:
        raise ValueError("Only open PRs to the default branch are supported")
    if pr["base"]["repo"]["full_name"].lower() != api.repository.lower():
        raise ValueError("PR targets a different repository")
    if not re.fullmatch(SHA, pr["head"]["sha"]):
        raise ValueError("Invalid PR head SHA")
    return pr


def evaluate(api, number, tree):
    pr = pull_request(api, number)
    if pr["head"]["sha"] != tree.head:
        raise ValueError("PR head changed during verification")
    peers = [item for item in api.items("commits/" + tree.head + "/pulls")
             if item["state"] == "open" and item["head"]["sha"] == tree.head
             and item["base"]["repo"]["full_name"].lower() == api.repository.lower()
             and item["base"]["ref"] == pr["base"]["ref"]]
    if len(peers) != 1 or peers[0]["number"] != number:
        raise ValueError("Exactly one open PR per head and target branch is required")
    change_id = tree.file(".vad/ci-change-id").decode("utf-8").strip()
    vad.paths(tree.repository, change_id)
    with tempfile.TemporaryDirectory(prefix="vad-record-") as directory:
        path = Path(directory) / "record.json"
        path.write_bytes(tree.file(".vad/changes/" + change_id + ".json"))
        document = vad.load(path)
    current = vad.digest({"source": tree.snapshot(), "plan": document["plan"]})
    binding = vad.digest({"repository": api.repository.lower(), "pr": number,
        "head": tree.head, "change_id": change_id, "context": current,
        "results_digest": vad.digest(document["results"])})
    receipt = approval(api, number, tree.head, binding)
    gaps = vad.assess(document, current, authenticated_review=bool(receipt))
    if api.get(f"pulls/{number}")["head"]["sha"] != tree.head:
        raise ValueError("PR head changed before the decision")
    return {"decision": "Ready" if not gaps and receipt else "Not ready",
        "repository": api.repository, "pr": number, "head": tree.head,
        "change_id": change_id, "context": current, "binding": binding, "gaps": gaps,
        "github_approval": receipt,
        "required_approval": "VAD approve " + tree.head + " " + binding,
        "note": "Local approval JSON is not an authentication source. Reviewers must inspect the actual source and evidence."}


def discover(api, event):
    if "issue" in event:
        if not event["issue"].get("pull_request") or event["issue"].get("state") == "closed":
            return None
        comment = event.get("comment", {})
        bodies = (comment.get("body", ""), event.get("changes", {}).get("body", {}).get("from", ""))
        if not any(body.strip().startswith(("VAD approve ", "VAD revoke ")) for body in bodies):
            return None
        if event.get("action") == "created" and not authorized(api, comment.get("user", {}), {}):
            return None
        return event["issue"]["number"]
    if "workflow_run" in event:
        run = api.get("actions/runs/" + str(event["workflow_run"]["id"]))
        workflow = api.get("actions/workflows/ci.yml")
        if run["event"] != "pull_request":
            return None
        if run["workflow_id"] != workflow["id"] or run["path"] != ".github/workflows/ci.yml":
            raise ValueError("Unexpected source workflow")
        prs = list(api.items("commits/" + run["head_sha"] + "/pulls"))
        matches = [pr for pr in prs if pr["state"] == "open" and pr["head"]["sha"] == run["head_sha"]
                   and pr["base"]["repo"]["full_name"].lower() == api.repository.lower()]
        if len(matches) > 1:
            raise ValueError("Multiple open PRs for this head are unsupported")
        return matches[0]["number"] if matches else None
    return int(event.get("inputs", {})["pr_number"])


def write_report(directory, result):
    rendered = json.dumps(result, ensure_ascii=True, indent=2)
    (directory / "check.json").write_text(rendered + "\n", encoding="utf-8")
    report = "# Authenticated VAD gate\n\nDecision: " + result["decision"] + "\n\n"
    if result.get("github_approval"):
        report += "GitHub-verified approval receipt is included below.\n\n"
    elif result.get("required_approval"):
        report += "Review the PR source and evidence, then post this exact approval as a PR comment:\n\n    " + result["required_approval"] + "\n\n"
    report += "\n".join("    " + line for line in rendered.splitlines()) + "\n"
    (directory / "report.md").write_text(report, encoding="utf-8")
    return rendered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--pr", type=int)
    selection.add_argument("--event", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--discover-only", action="store_true")
    args = parser.parse_args()
    if args.discover_only and args.publish:
        parser.error("Discovery does not publish status")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    api, head, result = None, None, None
    run_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com") + "/" + args.repository + "/actions/runs/" + os.environ.get("GITHUB_RUN_ID", "")
    try:
        api = GitHub(args.repository)
        number = args.pr if args.pr is not None else discover(api, json.loads(args.event.read_text()))
        if number is None:
            result = {"decision": "Skipped", "reason": "No current open PR for this event"}
            return 0
        if type(number) is not int or number <= 0:
            raise ValueError("Invalid PR number")
        if args.discover_only:
            result = {"decision": "Discovered", "pr_number": number}
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"pr_number={number}\n")
            return 0
        pr = pull_request(api, number)
        head = pr["head"]["sha"]
        if args.publish:
            api.publish(head, "pending", "Checking source and authenticated approval", run_url)
        with tempfile.TemporaryDirectory(prefix="vad-candidate-") as directory:
            bare = Path(directory) / "candidate.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True, capture_output=True)
            # No candidate checkout, filters, hooks, Python modules, tests or artifacts are executed.
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(bare),
                "fetch", "--quiet", "--no-tags", "--depth=1",
                "https://github.com/" + args.repository + ".git", f"refs/pull/{number}/head"],
                check=True, capture_output=True, timeout=120)
            fetched = vad.git(bare, "rev-parse", "FETCH_HEAD").decode().strip()
            if fetched != head:
                raise ValueError("PR changed while its objects were fetched")
            result = evaluate(api, number, CommitTree(bare, head))
        if api.get(f"pulls/{number}")["head"]["sha"] != head or approval(api, number, head, result["binding"]) != result["github_approval"]:
            raise ValueError("PR or approval changed before publication; retry verification")
        # Persist the receipt before publishing a passing protection status.
        write_report(args.output_dir, result)
        if args.publish:
            api.publish(head, "success" if result["decision"] == "Ready" else "failure",
                "Authenticated VAD review passed" if result["decision"] == "Ready" else "VAD evidence or authenticated approval is missing", run_url)
        return 0 if result["decision"] == "Ready" else 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result = {"decision": "Error", "reason": str(error) if isinstance(error, ValueError) else "Could not verify configuration, API permissions or candidate data.",
                  "error_type": type(error).__name__}
        if args.publish and api and head:
            try:
                api.publish(head, "failure", "Trusted VAD verification failed", run_url)
            except (ValueError, OSError):
                result["status_update_failed"] = True
        return 2
    finally:
        if result is not None:
            print(write_report(args.output_dir, result))


if __name__ == "__main__":
    sys.exit(main())
