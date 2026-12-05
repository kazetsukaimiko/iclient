#!/usr/bin/env python3
"""POST a signed OpenBot envelope after a workflow run completes.

A CI notice names a pull request only when GitHub confirms exactly one open pull
request of this repository with this commit as its head: the one the run is
associated with, or else the only one found for the commit. A push to main with
no such pull request names none. A release run names none. A pull request run that
GitHub shows no open pull request for at this commit is superseded: the job
passes and nothing is sent. Anything ambiguous, and any failed or unreadable
lookup, is deferred: the job fails and nothing is sent, so the delivery id is
still unused when the sender job is re-run.

One notice has one delivery id and one body, both taken from the watched run and
its completion time. A run that completed seven days ago or earlier is skipped,
because the receiver no longer remembers older delivery ids. Certificates stay
verified. The envelope is the one freedriver-web sends.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

RELEASE_WORKFLOW = "Publish the release"
DEFAULT_BRANCH = "main"
RECEIPT_WINDOW = timedelta(days=7)
PAGE = 100


class Deferred(Exception):
    """The notice cannot be sent truthfully yet. The message holds no response body."""


class Superseded(Exception):
    """GitHub answered: no open pull request has this head any more, so nobody waits on the run."""


def die(message: str, code: int = 2) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def github_get(path: str, token: str, opener=urllib.request.urlopen) -> object:
    request = urllib.request.Request(
        f"https://api.github.com/{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "ci-notify-openbot",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with opener(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise Deferred(f"pull request lookup answered {error.code}") from None
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise Deferred(f"pull request lookup failed ({type(error).__name__})") from None


def is_open_head(pr: object, repo: str, sha: str) -> bool:
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return False
    head, base = pr.get("head") or {}, pr.get("base") or {}
    return (
        head.get("sha") == sha
        and (head.get("repo") or {}).get("full_name") == repo
        and (base.get("repo") or {}).get("full_name") == repo
    )


def readable(pr: object) -> dict:
    """A pull request answer that can be judged, so a malformed one is never read as superseded."""
    if isinstance(pr, dict) and isinstance(pr.get("state"), str):
        head = pr.get("head")
        if isinstance(head, dict) and isinstance(head.get("sha"), str):
            return pr
    raise Deferred("a pull request lookup answer is unreadable")


def associated_numbers(raw: str) -> list[int]:
    """The pull request numbers GitHub put on the watched run."""
    try:
        entries = json.loads(raw or "[]")
        if entries is None:
            return []
        numbers = [entry["number"] for entry in entries]
    except (ValueError, TypeError, KeyError):
        raise Deferred("the run's pull request association is unreadable") from None
    if not all(isinstance(n, int) and n > 0 for n in numbers):
        raise Deferred("the run's pull request association is unreadable")
    return sorted(set(numbers))


def resolve_pr(workflow: str, event: str, branch: str, repo: str, sha: str, associated: str, get) -> dict | None:
    """Return the one pull request of this notice or None for a notice without one.

    Raise Superseded when there is nobody to tell, Deferred when that cannot be established.
    """
    if workflow == RELEASE_WORKFLOW:
        return None
    main_push = event == "push" and branch == DEFAULT_BRANCH
    numbers = associated_numbers(associated)
    if numbers:
        answers = [readable(get(f"repos/{repo}/pulls/{n}")) for n in numbers]
        found = [pr for pr in answers if is_open_head(pr, repo, sha)]
        if len(found) == 1:
            return found[0]
        if found:
            raise Deferred("more than one open pull request has this head")
    pulls = get(f"repos/{repo}/commits/{sha}/pulls?per_page={PAGE}")
    if not isinstance(pulls, list) or len(pulls) >= PAGE:
        raise Deferred("the commit's pull request list is unusable")
    found = [pr for pr in map(readable, pulls) if is_open_head(pr, repo, sha)]
    if len(found) > 1:
        raise Deferred("more than one open pull request has this head")
    if found:
        if numbers and not main_push:
            raise Deferred("the open pull request at this head is not the associated one")
        return found[0]
    if main_push:
        return None
    if event == "pull_request":
        raise Superseded
    raise Deferred("no open pull request has this head")


def completed_time(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Deferred("the run's completion time is unreadable") from None


def expired(completed: datetime, now: datetime) -> bool:
    return now - completed >= RECEIPT_WINDOW


def envelope(env: dict, pr: dict | None) -> bytes:
    """The body depends only on the watched run and its pull request, so a re-run repeats it."""
    pr = pr or {}
    payload = {
        "type": "ci-run-completed",
        "occurredAt": env["COMPLETED_AT"],
        "data": {
            "repo": env["REPO"],
            "workflow": env.get("WORKFLOW") or "",
            "conclusion": env.get("CONCLUSION") or "",
            "html_url": env.get("HTML_URL") or "",
            "run_id": env.get("RUN_ID") or "",
            "sha": env["SHA"],
            "event": env.get("EVENT_NAME") or "",
            "actor": env.get("ACTOR") or "",
            "head_branch": env.get("HEAD_BRANCH") or "",
            "pr_number": pr.get("number"),
            "pr_url": pr.get("html_url"),
            "pr_author": (pr.get("user") or {}).get("login"),
        },
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()


ACCEPTED = (200, 202)  # 202: saved by the receiver. 200: it already had this delivery id.
TRANSIENT = (429, 502, 503, 504)
# Retries stay off until a re-run of this repository's sender is seen to start no
# second turn on the live receiver (#29). Then: RETRY_DELAYS = RETRY_SCHEDULE.
RETRY_SCHEDULE = (5, 15, 45)  # seconds before attempts 2, 3 and 4
RETRY_DELAYS: tuple = ()


def signed_request(url: str, secret: str, delivery: str, body: bytes, timestamp: str) -> urllib.request.Request:
    mac = hmac.new(
        secret.encode(),
        f"{timestamp}.{delivery}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-openbot-timestamp": timestamp,
            "x-openbot-delivery-id": delivery,
            "x-openbot-signature": f"sha256={mac}",
            "User-Agent": "ci-notify-openbot",
        },
    )


def delivery_id(repo: str, run_id: str, run_attempt: str) -> str:
    """One id for one notice: a re-run of the sender job repeats it, a re-run of the watched run does not."""
    if not (run_id.isdigit() and run_attempt.isdigit()):
        raise ValueError("RUN_ID and RUN_ATTEMPT must be numbers")
    return f"ci.{repo.split('/')[-1]}.{run_id}.{run_attempt}"


def deliver(
    url: str,
    secret: str,
    delivery: str,
    body: bytes,
    opener=urllib.request.urlopen,
    sleep=time.sleep,
    clock=time.time,
    delays: tuple = RETRY_DELAYS,
) -> tuple[int | None, int]:
    """POST one notice. Return the accepting or final status (None: no answer) and the attempts used.

    Only status codes and error class names are logged, never the URL, secret or a response body.
    """
    attempts = len(delays) + 1
    status: int | None = None
    for attempt in range(1, attempts + 1):
        request = signed_request(url, secret, delivery, body, str(int(clock())))
        try:
            with opener(request, timeout=30) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
        except (OSError, http.client.HTTPException) as error:
            status = None
            reason = getattr(error, "reason", error)
            if isinstance(reason, ssl.SSLCertVerificationError):
                print(f"attempt {attempt}: certificate verification failed", file=sys.stderr)
                return None, attempt
            print(f"attempt {attempt}: no answer ({type(reason).__name__})", file=sys.stderr)
        if status is not None:
            if status in ACCEPTED:
                return status, attempt
            print(f"attempt {attempt}: HTTP {status}", file=sys.stderr)
            if status not in TRANSIENT:
                return status, attempt
        if attempt < attempts:
            sleep(delays[attempt - 1])
    return status, attempts


class _Answer:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


def _self_test_delivery() -> None:
    """The receiver below follows OpenBot's documented rule: one run per delivery id."""
    secret, url, body, delivery = "test-secret", "https://receiver.invalid/hook", b'{"a":1}', "dabc"

    def run(script: list[str]) -> tuple[tuple[int | None, int], list, set, list]:
        seen: list = []
        runs: set = set()
        waits: list = []
        ticks = iter(range(1000, 2000, 10))

        def opener(request, timeout):
            headers = {key.lower(): value for key, value in request.header_items()}
            seen.append((headers["x-openbot-delivery-id"], request.data, headers["x-openbot-timestamp"]))
            signed = f"{headers['x-openbot-timestamp']}.{headers['x-openbot-delivery-id']}.".encode() + request.data
            if headers["x-openbot-signature"] != "sha256=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest():
                die("self-test: signature")
            step = script[min(len(seen), len(script)) - 1]
            if step == "eof-before":
                raise urllib.error.URLError(ssl.SSLEOFError("eof"))
            if step == "bad-certificate":
                raise urllib.error.URLError(ssl.SSLCertVerificationError("certificate"))
            if step in ("accept", "accept-then-lose"):
                status = 200 if headers["x-openbot-delivery-id"] in runs else 202
                runs.add(headers["x-openbot-delivery-id"])
                if step == "accept-then-lose":
                    raise http.client.RemoteDisconnected("closed")
                return _Answer(status)
            raise urllib.error.HTTPError(url, int(step), "no", None, None)

        result = deliver(url, secret, delivery, body, opener=opener, sleep=waits.append, clock=lambda: next(ticks), delays=RETRY_SCHEDULE)
        return result, seen, runs, waits

    result, seen, runs, waits = run(["eof-before", "accept"])
    if result != (202, 2) or len(runs) != 1 or waits != [5]:
        die("self-test: failure before acceptance")
    if {(entry[0], entry[1]) for entry in seen} != {(delivery, body)} or seen[0][2] == seen[1][2]:
        die("self-test: a retry keeps the id and body and signs a new timestamp")
    result, _, runs, _ = run(["accept-then-lose", "accept"])
    if result != (200, 2) or len(runs) != 1:
        die("self-test: lost response after acceptance")
    result, seen, _, waits = run(["401"])
    if result != (401, 1) or waits:
        die("self-test: permanent rejection")
    result, seen, _, waits = run(["503"])
    if result != (503, 4) or len(seen) != 4 or waits != [5, 15, 45]:
        die("self-test: retry budget")
    result, seen, _, _ = run(["eof-before"])
    if result != (None, 4):
        die("self-test: no answer exhausts the budget")
    result, seen, _, waits = run(["bad-certificate", "accept"])
    if result != (None, 1) or len(seen) != 1 or waits:
        die("self-test: certificate failure is not retried")


def _self_test_pull_request() -> None:
    repo, sha = "o/name", "abc"

    def pr(number, state="open", head=sha, head_repo=repo):
        return {"number": number, "state": state, "html_url": f"u{number}", "user": {"login": f"a{number}"},
                "head": {"sha": head, "repo": {"full_name": head_repo}}, "base": {"repo": {"full_name": repo}}}

    def run(associated, listed=(), by_number=None, workflow="CI", event="pull_request", branch="topic"):
        def get(path):
            if path.startswith(f"repos/{repo}/pulls/"):
                return (by_number or {})[int(path.rsplit("/", 1)[1])]
            return list(listed)

        try:
            found = resolve_pr(workflow, event, branch, repo, sha, json.dumps([{"number": n} for n in associated]), get)
        except Deferred:
            return "deferred"
        except Superseded:
            return "superseded"
        return None if found is None else found["number"]

    both = {1: pr(1), 2: pr(2)}
    if run([1], by_number=both) != 1:
        die("self-test: the associated pull request")
    if run([1, 2], by_number=both) != "deferred" or run([], listed=[pr(1), pr(2)]) != "deferred":
        die("self-test: two pull requests sharing a head are deferred")
    for stale in (pr(1, state="closed"), pr(1, head="old"), pr(1, head_repo="fork/name")):
        if run([1], by_number={1: stale}) != "superseded" or run([], listed=[stale]) != "superseded":
            die("self-test: a closed or moved-on pull request run is skipped")
        if run([1], listed=[pr(2)], by_number={1: stale}) != "deferred":
            die("self-test: another open pull request than the associated one is deferred")
    for broken in (None, {}, {"state": "open"}):
        if run([1], by_number={1: broken}) != "deferred" or run([], listed=[broken]) != "deferred":
            die("self-test: an unreadable answer is deferred")
    if run([], listed=[pr(3)]) != 3:
        die("self-test: a unique match without an association")
    if run([]) != "superseded":
        die("self-test: a pull request run without a match")
    if run([], event="push", branch="main") is not None:
        die("self-test: a main push without a pull request")
    if run([], event="push", branch="topic") != "deferred":
        die("self-test: only main may have no pull request")
    if run([], workflow=RELEASE_WORKFLOW, event="push", branch="0.1.0") is not None:
        die("self-test: a release notice names no pull request")

    def unreachable(request, timeout):
        raise urllib.error.URLError(ssl.SSLEOFError("eof"))

    def refused(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 502, "no", None, None)

    for opener in (unreachable, refused):
        for event, branch in (("pull_request", "topic"), ("push", "main")):
            try:
                resolve_pr("CI", event, branch, repo, sha, "[]", lambda path: github_get(path, "t", opener=opener))
                die("self-test: a failed lookup is deferred")
            except Deferred:
                pass


def _self_test_age() -> None:
    done = completed_time("2026-01-01T00:00:00Z")
    if expired(done, done + RECEIPT_WINDOW - timedelta(seconds=1)) or not expired(done, done + RECEIPT_WINDOW):
        die("self-test: seven day cutoff")
    env = {"REPO": "o/name", "SHA": "abc", "COMPLETED_AT": "2026-01-01T00:00:00Z", "RUN_ID": "12"}
    if envelope(env, None) != envelope(env, None) or b'"occurredAt":"2026-01-01T00:00:00Z"' not in envelope(env, None):
        die("self-test: a re-run repeats the body and the completion time")
    try:
        completed_time("")
        die("self-test: a missing completion time is deferred")
    except Deferred:
        pass


def cmd_self_test() -> None:
    if delivery_id("o/name", "12", "1") != "ci.name.12.1" or delivery_id("o/name", "12", "2") == "ci.name.12.1":
        die("self-test: delivery id")
    for bad in (("", "1"), ("12", ""), ("12", "x")):
        try:
            delivery_id("o/name", *bad)
            die("self-test: delivery id accepted a missing number")
        except ValueError:
            pass
    _self_test_pull_request()
    _self_test_age()
    _self_test_delivery()
    if RETRY_DELAYS:
        die("self-test: retries stay off until the replay proof")
    print("self-test OK")


def cmd_run() -> None:
    url = os.environ.get("OPENBOT_WEBHOOK_URL", "")
    secret = os.environ.get("OPENBOT_SIGNING_SECRET", "")
    if not url or not secret:
        die("missing OPENBOT_WEBHOOK_URL or OPENBOT_SIGNING_SECRET")

    env = dict(os.environ)
    repo = env["REPO"]
    delivery = delivery_id(repo, env.get("RUN_ID") or "", env.get("RUN_ATTEMPT") or "")
    try:
        completed = completed_time(env.get("COMPLETED_AT") or "")
        if expired(completed, datetime.now(timezone.utc)):
            print(json.dumps({"skipped": "completed seven days ago or earlier", "delivery": delivery}))
            return
        pr = resolve_pr(
            env.get("WORKFLOW") or "",
            env.get("EVENT_NAME") or "",
            env.get("HEAD_BRANCH") or "",
            repo,
            env["SHA"],
            env.get("PULL_REQUESTS") or "[]",
            lambda path: github_get(path, env["GH_TOKEN"]),
        )
    except Superseded:
        print(json.dumps({"skipped": "superseded", "delivery": delivery}))
        return
    except Deferred as reason:
        print(json.dumps({"deferred": str(reason), "delivery": delivery}))
        print("::error::GitBot notice deferred and not sent. TechOps checks the match, then re-runs this job.")
        sys.exit(3)
    body = envelope(env, pr)
    pr_author = None if pr is None else (pr.get("user") or {}).get("login")
    # Neither value is secret. They match this send to the receiver's receipt, also when it fails.
    sent_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(json.dumps({"delivery": delivery, "sentAt": sent_at}), flush=True)
    status, attempts = deliver(url, secret, delivery, body)
    print(
        json.dumps(
            {
                "status": status,
                "delivery": delivery,
                "sentAt": sent_at,
                "attempts": attempts,
                "repo": repo,
                "conclusion": env.get("CONCLUSION") or "",
                "pr_author": pr_author,
            }
        )
    )
    if status not in ACCEPTED:
        print(f"::error::GitBot notice not delivered after {attempts} attempt(s)")
        sys.exit(2)


def main() -> None:
    if "--self-test" in sys.argv:
        cmd_self_test()
        return
    cmd_run()


if __name__ == "__main__":
    main()
