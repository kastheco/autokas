"""Finding intake, serialization, reconciliation and GitHub request cost."""

import copy
import hmac
import hashlib
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import unquote

import runner
from test_merge_gate import PendingStore
from test_queue_ack import REPO, Response
from test_review_dispatch import COMMENTS, PR, REVIEW, ReviewGitHub, event
from test_runner import section


class GateGitHub(ReviewGitHub):
    def __init__(self):
        super().__init__()
        self.pr = {**copy.deepcopy(PR), "labels": []}
        self.findings.append({**copy.deepcopy(COMMENTS[0]), "id": 125,
                              "html_url": f"https://github.com/{REPO}/pull/42#discussion_r125",
                              "body": section("Prompt for AI Agents", "Handle a third boundary.")})
        self.requests, self.checks, self.failures = [], {}, {}
        self.next_check = 500
        self.reviews, self.outcomes, self.threads = [], [], []

    def __call__(self, request, timeout):
        method = request.get_method()
        path = request.full_url.removeprefix("https://api.github.com/")
        self.requests.append((method, path))
        failure = self.failures.pop((method, path), None)
        if failure:
            raise failure
        if path == f"repos/{REPO}/pulls/42" and method == "GET":
            return Response(copy.deepcopy(self.pr))
        if path == "graphql":
            return Response({"data": {"repository": {"pullRequest": {"reviewThreads": {
                "nodes": self.threads, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})
        if path == f"users/{runner.CONFIG['git_author']['name']}":
            return Response({key: runner.CONFIG["pr_agent"][key] for key in ("id", "login")})
        if path.startswith(f"repos/{REPO}/pulls/42/reviews?"):
            return Response(copy.deepcopy(self.reviews))
        if path.startswith(f"repos/{REPO}/issues/42/comments?"):
            return Response(copy.deepcopy(self.outcomes))
        if path.startswith(f"repos/{REPO}/commits/") and "/check-runs?" in path:
            head = path.split("/commits/", 1)[1].split("/", 1)[0]
            return Response({"check_runs": [copy.deepcopy(check) for check in self.checks.values()
                                            if check["head_sha"] == head]})
        if path == f"repos/{REPO}/labels" and method == "POST":
            return Response(json.loads(request.data))
        if path == f"repos/{REPO}/issues/42/labels" and method == "POST":
            names = {item["name"] for item in self.pr["labels"]}
            names.update(json.loads(request.data)["labels"])
            self.pr["labels"] = [{"name": name} for name in sorted(names)]
            return Response(copy.deepcopy(self.pr["labels"]))
        if path.startswith(f"repos/{REPO}/issues/42/labels/") and method == "DELETE":
            name = unquote(path.rsplit("/", 1)[1])
            self.pr["labels"] = [item for item in self.pr["labels"] if item["name"] != name]
            return Response({})
        if path == f"repos/{REPO}/check-runs" and method == "POST":
            self.next_check += 1
            data = json.loads(request.data)
            check = {**data, "id": self.next_check, "app": {"slug": runner.CONFIG["github_app"]["name"]}}
            self.checks[check["id"]] = check
            return Response(copy.deepcopy(check))
        if path.startswith(f"repos/{REPO}/check-runs/") and method == "GET":
            return Response(copy.deepcopy(self.checks[int(path.rsplit("/", 1)[1])]))
        if path.startswith(f"repos/{REPO}/check-runs/") and method == "PATCH":
            check = self.checks[int(path.rsplit("/", 1)[1])]
            check.update(json.loads(request.data))
            return Response(copy.deepcopy(check))
        return super().__call__(request, timeout)


class FixLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.store = PendingStore()
        self.api = GateGitHub()
        self.jobs, self.finalizers = [], []
        for target, value in (("CLAIMS", self.store), ("_known_fix_labels", set())):
            patcher = patch.object(runner, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, kwargs in (("github_token", {"return_value": "test"}),
                               ("log", {})):
            patcher = patch.object(runner, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        owners = patch.dict(runner.CONFIG, allowed_owners=[REPO.split("/")[0]])
        owners.start()
        self.addCleanup(owners.stop)
        http = patch.object(runner.urllib.request, "urlopen", self.api)
        http.start()
        self.addCleanup(http.stop)
        pool = patch.object(runner, "PRWorker")
        self.pool = pool.start()
        self.addCleanup(pool.stop)
        self.pool.return_value.run.spawn.side_effect = self.capture_job
        spawn = patch.object(runner.worker, "spawn", side_effect=self.spawn)
        spawn.start()
        self.addCleanup(spawn.stop)

    def capture_job(self, job):
        self.jobs.append(copy.deepcopy(job))
        return Mock(object_id="coding-call")

    def spawn(self, job):
        if job.get("mode") == "fix_finalize":
            self.finalizers.append(copy.deepcopy(job))
        else:
            runner.worker.local(copy.deepcopy(job))
        return Mock(object_id="worker-call")

    def deliver(self, kind="pull_request_review", source=None):
        job = runner.event_job(kind, event(kind, source or REVIEW))
        runner.dispatch(job)
        return job

    def finalize(self, job, state="fixed"):
        runner.worker.local({**copy.deepcopy(job), "mode": "fix_finalize", "fix_state": state})

    def test_review_and_three_inline_deliveries_share_one_check_in_18_requests(self):
        self.deliver()
        for finding in self.api.findings:
            self.deliver("pull_request_review_comment", finding)
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(len(self.api.checks), 1)
        self.assertEqual(next(iter(self.api.checks.values()))["status"], "in_progress")
        self.assertEqual(len(self.api.requests), 18)
        self.assertEqual(sum(path == f"repos/{REPO}/issues/42/labels" for _, path in self.api.requests), 1)
        self.assertFalse(any(key.startswith("intake-fix:") for key in self.store.keys()))
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))

    def test_every_failed_post_intake_stage_cleans_up_and_can_be_redelivered(self):
        for stage in ("metadata", "canonicalization", "routing", "spawn"):
            with self.subTest(stage=stage):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    if stage in {"metadata", "canonicalization"}:
                        path = f"repos/{REPO}/pulls/42" if stage == "metadata" else f"repos/{REPO}/pulls/42/reviews/987"
                        self.api.failures[("GET", path)] = RuntimeError(stage)
                    put = self.store.put
                    routed_failure = [stage == "routing"]
                    def fail_route(key, value, **kwargs):
                        if key.startswith("routed:") and routed_failure[0]:
                            routed_failure[0] = False
                            raise RuntimeError("routing")
                        return put(key, value, **kwargs)
                    self.pool.return_value.run.spawn.side_effect = RuntimeError("spawn") if stage == "spawn" else self.capture_job
                    with patch.object(self.store, "put", side_effect=fail_route):
                        with self.assertRaises(RuntimeError):
                            self.deliver()
                    self.pool.return_value.run.spawn.side_effect = self.capture_job
                    if stage == "spawn":
                        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
                        self.assertEqual(self.api.checks[501]["status"], "in_progress")
                        runner.worker.local({"repo": REPO, "pr": 42, "mode": "fix_reconcile", "key": "recover"})
                        self.finalize(self.jobs[-1])
                        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
                    else:
                        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
                        self.assertTrue(all(check["status"] == "completed" for check in self.api.checks.values()))
                        self.deliver()
                        self.assertTrue(runner.pending_fix_jobs(REPO, 42))

    def test_outdated_canonical_review_releases_intake_without_a_check(self):
        self.api.review["state"] = "DISMISSED"
        self.deliver()
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.checks, {})

    def test_removed_repository_releases_unrouted_intake_without_github_calls(self):
        job = runner.event_job("pull_request_review", event("pull_request_review", REVIEW))
        runner.register_fix_intake(job)
        with patch.dict(runner.CONFIG, allowed_owners=[]):
            runner.worker.local(job)
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.requests, [])

    def test_failed_label_delete_is_observable_and_reconciled_after_receipt_release(self):
        self.deliver()
        job = self.jobs[-1]
        self.api.failures[("DELETE", f"repos/{REPO}/issues/42/labels/autokas%3Afixing")] = RuntimeError("502")
        self.finalize(job)
        self.assertNotIn(job["fix_receipt"], self.store.values)
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(len(self.finalizers), 1)
        self.finalize(self.finalizers.pop(), "blocked")
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:fixed"}])
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def test_concurrent_completion_requests_finalize_serially_and_clear_fixing(self):
        self.deliver()
        first = self.jobs[-1]
        second = {**copy.deepcopy(first), "key": "second-review",
                  "fix_receipt": f"pending-fix:{REPO}:42:second-review"}
        self.store.put(second["fix_receipt"], {"head": self.api.pr["head"]["sha"], "job": second})
        requests = []
        with patch.object(runner.worker, "remote", side_effect=lambda job: requests.append(copy.deepcopy(job))):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda job: runner.finalize_fix_work(copy.deepcopy(job), "fixed"), (first, second)))
        for request in requests:
            runner.worker.local(request)
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:fixed"}])
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))

    def test_last_completion_restores_a_held_review_on_the_new_current_head(self):
        self.deliver()
        job = self.jobs[-1]
        self.api.pr["head"]["sha"] = "c" * 40
        check = runner.start_review_check(REPO, "c" * 40, "current-review")
        runner.finish_review_check(REPO, check, "current-review", "success", "no findings", number=42)
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        real_failure = runner.start_review_check(REPO, "c" * 40, "real-finding")
        runner.finish_review_check(REPO, real_failure, "real-finding", "failure", "1 P1", number=42)
        self.finalize(job)
        self.assertEqual(self.api.checks[check]["conclusion"], "success")
        self.assertEqual(self.api.checks[real_failure]["conclusion"], "failure")
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))

    def test_blocked_old_head_restores_clean_current_head(self):
        self.deliver()
        job = self.jobs[-1]
        self.api.pr["head"]["sha"] = "c" * 40
        check = runner.start_review_check(REPO, "c" * 40, "current-review")
        runner.finish_review_check(REPO, check, "current-review", "success", "no findings", number=42)
        self.finalize(job, "blocked")
        self.assertEqual(self.api.checks[check]["conclusion"], "success")
        self.assertEqual(self.api.checks[501]["conclusion"], "failure")

    def test_blocked_same_head_keeps_held_review_failed(self):
        self.deliver()
        check = runner.start_review_check(REPO, self.api.pr["head"]["sha"], "current-review")
        runner.finish_review_check(REPO, check, "current-review", "success", "no findings", number=42)
        self.finalize(self.jobs[-1], "blocked")
        self.assertEqual(self.api.checks[check]["output"]["title"], "fix blocked")

    def test_blocked_settlement_stays_failed_after_fix_completion(self):
        self.deliver()
        head = self.api.pr["head"]["sha"]
        check = runner.start_review_check(REPO, head, "settled:777")
        runner.finish_review_check(REPO, check, "settle", "success", "adjudicated",
                                   external_id="settled:777", number=42)
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        self.finalize(self.jobs[-1])
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        runner.finish_review_check(REPO, check, "settle-again", "success", "adjudicated",
                                   external_id="settled:777", number=42)
        self.assertEqual(self.api.checks[check]["conclusion"], "success")

    def autokas_review(self, *findings):
        """Post autokas's own review of the current head and its failing check, then queue its fixer."""
        head = self.api.pr["head"]["sha"]
        user = {**runner.CONFIG["pr_agent"], "type": "Bot"}
        findings = [{"severity": severity, "header": header, "file": "flow.js", "lines": "696-696", "content": header}
                    for severity, header in findings]
        self.api.review = {**copy.deepcopy(REVIEW), "user": user, "body": runner.pr_agent_marker(head, 1, findings)}
        self.api.reviews = [self.api.review]
        check = runner.start_review_check(REPO, head, "review")
        runner.finish_review_check(REPO, check, "review", *runner.review_conclusion(findings),
                                   details_url=REVIEW["html_url"], number=42)
        runner.dispatch(runner.event_job(
            "pull_request_review", {**event("pull_request_review", self.api.review), "sender": user}, posted_review=True))
        return self.jobs[-1]

    def outcome(self, job, *bullets, heading="🚫 rejected · already correct · no changes"):
        """The fixer's outcome comment. bullets are (icon, title). without any, it rejects each of the job's findings."""
        url = f"https://github.com/{REPO}/pull/42#issuecomment-{len(self.api.outcomes) + 1}"
        lines = ([(icon, title, REVIEW["html_url"]) for icon, title in bullets]
                 or [("🚫", "finding", target["finding_url"]) for target in job["targets"]]
                 or [("🚫", "finding", f"https://github.com/{REPO}/pull/42#pullrequestreview-{job['comment']}")])
        self.api.outcomes.append({"user": runner.CONFIG["pr_agent"], "html_url": url, "body": (
            f"### {heading}\n\n" + "\n".join(f"- {icon} [{title}]({link}): checked." for icon, title, link in lines)
            + "\n\n<details><summary>why</summary>\n\n- ✅ [a caller](https://example/caller) is fine\n</details>\n\n"
            + runner.fix_outcome_marker(job))})
        return url

    def fix_check(self):
        [check] = [check for check in self.api.checks.values() if check["external_id"].startswith("pending-fix:")]
        return check

    def test_rejecting_every_open_finding_passes_the_check_and_links_the_rejection(self):
        job = self.autokas_review(("P0", "Lost row"), ("P1", "Wrong key"),
                                  ("P2", "Slow path"), ("P3", "Naming"))
        url = self.outcome(job, ("🚫", "🟥 P0 lost row"), ("🚫", "🟧 P1 wrong key"),
                           ("🚫", "🟨 P2 reworded title"))
        self.finalize(job, "rejected")
        check = self.fix_check()
        self.assertEqual((check["conclusion"], check["details_url"]), ("success", url))
        self.assertIn(url, check["output"]["summary"])
        self.assertEqual(check["id"], max(self.api.checks))  # GitHub goes by the newest run of a name.
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:rejected"}])

    def test_a_finding_that_is_open_blocked_or_uncertain_keeps_the_check_red(self):
        two = [("P1", "Wrong key"), ("P2", "Skipped reel")]
        both = [("🚫", "P1 wrong key"), ("🚫", "P2 skipped reel")]
        rejected = "🚫 rejected · already correct · no changes"
        thread = {"isResolved": False, "comments": {"nodes": [{"body": COMMENTS[0]["body"], "author": {
            "__typename": "Bot", "login": runner.CONFIG["coderabbit"]["login"].removesuffix("[bot]")}}]}}
        for name, state, heading, bullets, threads in (
                ("finding without a verdict", "rejected", rejected, both[:1], []),
                ("blocked finding", "rejected", rejected, [both[0], ("⛔", "P2 skipped reel")], []),
                ("uncertain finding", "rejected", "❓ uncertain 1 · 🚫 rejected 1 · no changes", both, []),
                ("severity-first blocked finding", "rejected", rejected, [both[0], ("🟨", "P2 skipped reel")], []),
                ("verdict-free finding", "rejected", rejected, [both[0], ("", "P2 skipped reel")], []),
                ("blocked job", "blocked", rejected, both, []),
                ("no outcome comment", "rejected", None, [], []),
                ("open review thread", "rejected", rejected, both, [thread])):
            with self.subTest(name=name):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    job = self.autokas_review(*two)
                    self.api.threads = threads
                    if heading:
                        self.outcome(job, *bullets, heading=heading)
                    self.finalize(job, state)
                    self.assertEqual(self.fix_check()["conclusion"], "failure")

    def test_another_reviewers_job_on_the_same_head_decides_with_it(self):
        for state, conclusion in (("rejected", "success"), ("blocked", "failure")):
            for autokas_first in (True, False):
                with self.subTest(state=state, autokas_first=autokas_first):
                    self.store.values.clear()
                    self.api = GateGitHub()
                    with patch.object(runner.urllib.request, "urlopen", self.api):
                        job = self.autokas_review(("P2", "Skipped reel"))
                        head = self.api.pr["head"]["sha"]
                        other = {**copy.deepcopy(job), "key": "coderabbit-review", "reviewer": "coderabbit", "comment": 988}
                        other["fix_receipt"] = f"pending-fix:{REPO}:42:{other['key']}"
                        check = runner.start_review_check(REPO, head, other["fix_receipt"])
                        self.store.put(other["fix_receipt"], {"head": head, "job": other, "check": check})
                        self.outcome(job, ("🚫", "P2 skipped reel"))
                        self.outcome(other, heading=f"{'🚫 rejected' if state == 'rejected' else '⛔ blocked'} · no changes")
                        order = [(job, "rejected"), (other, state)]
                        for item, result in order if autokas_first else reversed(order):
                            self.finalize(item, result)
                        newest = self.api.checks[max(self.api.checks)]
                        self.assertEqual(newest["conclusion"], conclusion)
                        if state == "blocked":
                            self.assertEqual({check["conclusion"] for check in self.api.checks.values()}, {"failure"})

    def test_blocked_trace_survives_another_heads_finalization(self):
        job = self.autokas_review(("P2", "Skipped reel"))
        head = self.api.pr["head"]["sha"]
        self.outcome(job, ("🚫", "P2 skipped reel"))
        self.finalize(job, "rejected")
        review = runner.pr_agent_history(REPO, 42)[2]
        other = {**copy.deepcopy(job), "key": "blocked-other", "reviewer": "coderabbit"}
        runner.queue_fix_work(other, self.api.pr)
        self.finalize(other, "blocked")
        self.api.pr["head"]["sha"] = "c" * 40
        later = {**copy.deepcopy(other), "key": "later-head"}
        runner.queue_fix_work(later, self.api.pr)
        self.finalize(later, "fixed")
        self.assertIsNone(runner.review_rejection(REPO, 42, review))
        self.assertTrue(self.store.get(f"fix-outcome:{REPO}:42:{head}")["other_blocked"])
        self.assertFalse(self.store.get(f"fix-outcome:{REPO}:42:{'c' * 40}").get("other_blocked", False))

    def test_unchanged_rejection_gate_recovers_a_block_before_deciding(self):
        job = self.autokas_review(("P2", "Skipped reel"))
        self.outcome(job, ("🚫", "P2 skipped reel"))
        self.finalize(job, "rejected")
        review = runner.pr_agent_history(REPO, 42)[2]
        other = {**copy.deepcopy(job), "key": "blocked-other", "reviewer": "coderabbit"}
        runner.queue_fix_work(other, self.api.pr)
        self.api.failures[("GET", f"repos/{REPO}/pulls/42")] = TimeoutError("retry finalization")
        self.finalize(other, "blocked")
        self.assertTrue(runner.retained_fix_work(REPO, 42))
        self.api.pr["head"]["sha"] = "c" * 40
        check = runner.start_review_check(REPO, "c" * 40, "unchanged-push")
        runner.worker.local({"repo": REPO, "pr": 42, "key": "unchanged-push",
                             "mode": "review_rejection_check", "check": check, "review": review,
                             "title": "diff unchanged", "recover": True})
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        self.assertEqual(self.api.checks[check]["details_url"], review["html_url"])

    def test_rejection_requires_distinct_selected_findings(self):
        job = self.autokas_review(("P1", "Wrong key"), ("P2", "Skipped reel"), ("P2", "Lost row"),
                                  ("P3", "Naming"))
        review = runner.pr_agent_history(REPO, 42)[2]
        for titles, accepted in (
                (["P1 wrong key", "P1 wrong key", "P1 wrong key"], False),
                (["P1 wrong key", "P2 skipped reel", "P2 skipped reel"], False),
                (["P1 wrong key", "P2 unknown", "P3 naming"], False),
                (["P1 wrong key", "P2 skipped reel", "P2 lost row"], True)):
            with self.subTest(titles=titles):
                self.api.outcomes.clear()
                url = self.outcome(job, *(("🚫", title) for title in titles))
                self.assertEqual(runner.review_rejection(REPO, 42, review), url if accepted else None)

    def test_rejected_findings_with_the_same_title_need_a_bullet_each(self):
        job = self.autokas_review(("P2", "Missing check"), ("P2", "Missing check"), ("P2", "Lost row"))
        review = runner.pr_agent_history(REPO, 42)[2]
        for titles, accepted in ((["P2 missing check", "P2 lost row"], False),
                                 (["P2 missing check"] * 3, False),
                                 (["P2 missing check", "P2 missing check", "P2 lost row"], True)):
            with self.subTest(titles=titles):
                self.api.outcomes.clear()
                url = self.outcome(job, *(("🚫", title) for title in titles))
                self.assertEqual(runner.review_rejection(REPO, 42, review), url if accepted else None)

    def test_clean_review_does_not_replace_the_jobs_own_verdicts(self):
        rejected = "### 🚫 rejected · already correct · no changes\n\n"
        bullets = [f"- 🚫 [finding]({finding['html_url']}): checked.\n" for finding in self.api.findings]
        complete = rejected + "".join(bullets)
        for name, bodies, conclusion in (
                ("no bullets", [rejected], "failure"),
                ("one missing", [rejected + "".join(bullets[1:])], "failure"),
                ("one twice", [rejected + "".join([bullets[1], *bullets[1:]])], "failure"),
                ("all", [complete], "success"),
                ("later block", [complete, "### ⛔ blocked · new evidence · no changes\n\n"], "failure"),
                ("later rejection", ["### ⛔ blocked · unclear · no changes\n\n", complete], "success")):
            with self.subTest(name=name):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    self.deliver()
                    job = self.jobs[-1]
                    self.api.reviews = [{**copy.deepcopy(REVIEW), "user": {**runner.CONFIG["pr_agent"], "type": "Bot"},
                                         "body": runner.pr_agent_marker(self.api.pr["head"]["sha"], 1, [])}]
                    self.api.outcomes = [{"user": runner.CONFIG["pr_agent"], "html_url": f"https://example/{number}",
                                          "body": body + "\n" + runner.fix_outcome_marker(job)}
                                         for number, body in enumerate(bodies)]
                    self.finalize(job, "rejected")
                    self.assertEqual(self.fix_check()["conclusion"], conclusion)
                    if conclusion == "success":
                        self.assertEqual(self.fix_check()["details_url"], f"https://example/{len(bodies) - 1}")

    def test_autokas_job_needs_its_own_verdicts_after_a_clean_review_of_the_same_head(self):
        for titles, conclusion in ((["P1 wrong key"], "failure"), (["P1 wrong key", "P2 skipped reel"], "success")):
            with self.subTest(titles=titles):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    job = self.autokas_review(("P1", "Wrong key"), ("P2", "Skipped reel"))
                    self.api.reviews = [*self.api.reviews, {
                        **copy.deepcopy(self.api.review), "id": 988,
                        "body": runner.pr_agent_marker(self.api.pr["head"]["sha"], 1, [])}]
                    self.outcome(job, *(("🚫", title) for title in titles))
                    self.finalize(job, "rejected")
                    self.assertEqual(self.fix_check()["conclusion"], conclusion)

    def test_held_rejection_lookup_failure_retains_finalization_until_retry(self):
        job = self.autokas_review(("P2", "Skipped reel"))
        other = {**copy.deepcopy(job), "key": "pending-other", "reviewer": "coderabbit"}
        other.pop("fix_receipt", None)
        runner.queue_fix_work(other, self.api.pr)
        check = self.store.get(job["fix_receipt"])["check"]
        url = self.outcome(job, ("🚫", "P2 skipped reel"))
        self.finalize(job, "rejected")
        held = f"held-review:{REPO}:42:{check}"
        self.assertIn(held, self.store.values)
        before = copy.deepcopy(self.api.checks[check])
        with patch.object(runner, "fix_rejection", side_effect=TimeoutError("lookup")):
            self.finalize(other, "fixed")
        self.assertIn(held, self.store.values)
        self.assertEqual(self.api.checks[check], before)
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        runner.worker.local({"repo": REPO, "pr": 42, "mode": "fix_reconcile", "key": "retry"})
        self.assertNotIn(held, self.store.values)
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual((self.api.checks[check]["conclusion"], self.api.checks[check]["details_url"]),
                         ("success", url))

    def test_unchanged_rejection_lookup_failure_still_completes_as_failure(self):
        job = self.autokas_review(("P2", "Skipped reel"))
        review = runner.pr_agent_history(REPO, 42)[2]
        check = runner.start_review_check(REPO, "c" * 40, "unchanged-push")
        with patch.object(runner, "review_rejection", side_effect=TimeoutError("lookup")):
            runner.worker.local({"repo": REPO, "pr": 42, "key": "unchanged-push",
                                 "mode": "review_rejection_check", "check": check, "review": review,
                                 "title": "diff unchanged", "recover": False})
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        self.assertEqual(self.api.checks[check]["details_url"], review["html_url"])

    def test_held_rejection_rechecks_the_original_head_before_restoring_success(self):
        job = self.autokas_review(("P2", "Skipped reel"))
        self.outcome(job, ("🚫", "P2 skipped reel"))
        self.finalize(job, "rejected")
        review = runner.pr_agent_history(REPO, 42)[2]
        other = {**copy.deepcopy(job), "key": "pending-other", "reviewer": "coderabbit"}
        runner.queue_fix_work(other, self.api.pr)
        self.api.pr["head"]["sha"] = "c" * 40
        check = runner.start_review_check(REPO, "c" * 40, "unchanged-push")
        runner.worker.local({"repo": REPO, "pr": 42, "key": "unchanged-push",
                             "mode": "review_rejection_check", "check": check, "review": review,
                             "title": "diff unchanged", "recover": True})
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        self.finalize(other, "blocked")
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")

    def test_carried_rejection_waits_for_both_original_head_jobs(self):
        for state, conclusion in (("blocked", "failure"), ("rejected", "success")):
            for autokas_first in (True, False):
                with self.subTest(state=state, autokas_first=autokas_first):
                    self.store.values.clear()
                    self.api = GateGitHub()
                    with patch.object(runner.urllib.request, "urlopen", self.api):
                        job = self.autokas_review(("P2", "Skipped reel"))
                        other = {**copy.deepcopy(job), "key": "pending-other", "reviewer": "coderabbit", "comment": 988}
                        other.pop("fix_receipt", None)
                        runner.queue_fix_work(other, self.api.pr)
                        self.api.pr["head"]["sha"] = "c" * 40
                        check = runner.start_review_check(REPO, "c" * 40, "unchanged-push")
                        runner.finish_review_check(REPO, check, "unchanged-push", "failure", "1 P2", number=42,
                                                   details_url=REVIEW["html_url"])
                        url = self.outcome(job, ("🚫", "P2 skipped reel"))
                        self.outcome(other, heading=f"{'⛔ blocked' if state == 'blocked' else '🚫 rejected'} · no changes")
                        order = [(job, "rejected"), (other, state)]
                        if not autokas_first:
                            order.reverse()
                        self.finalize(*order[0])
                        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
                        self.finalize(*order[1])
                        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
                        self.assertEqual(self.api.checks[check]["conclusion"], conclusion)
                        self.assertEqual(self.api.checks[check]["details_url"],
                                         REVIEW["html_url"] if state == "blocked" else url)

    def test_clean_review_keeps_each_held_fix_jobs_rejection_evidence(self):
        for result in ("rejected", "blocked", "withdrawn"):
            with self.subTest(result=result):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    self.deliver()
                    first = self.jobs[-1]
                    head = self.api.pr["head"]["sha"]
                    self.api.reviews = [{**copy.deepcopy(REVIEW),
                                         "user": {**runner.CONFIG["pr_agent"], "type": "Bot"},
                                         "body": runner.pr_agent_marker(head, 1, [])}]
                    second = {**copy.deepcopy(first), "key": "newer-other"}
                    second.pop("fix_receipt", None)
                    runner.queue_fix_work(second, self.api.pr)
                    first_check = self.store.get(first["fix_receipt"])["check"]
                    second_check = self.store.get(second["fix_receipt"])["check"]
                    second_url = self.outcome(second)
                    self.finalize(second, "rejected")
                    self.assertEqual(self.api.checks[second_check]["conclusion"], "failure")
                    if result == "withdrawn":
                        self.api.outcomes.clear()
                    first_url = self.outcome(first)
                    self.finalize(first, "blocked" if result == "blocked" else "rejected")
                    self.assertFalse(runner.pending_fix_jobs(REPO, 42))
                    self.assertEqual(self.api.checks[first_check]["conclusion"],
                                     "failure" if result == "blocked" else "success")
                    self.assertEqual(self.api.checks[second_check]["conclusion"],
                                     "success" if result == "rejected" else "failure")
                    if result == "rejected":
                        self.assertEqual(self.api.checks[first_check]["details_url"], first_url)
                        self.assertEqual(self.api.checks[second_check]["details_url"], second_url)

    def test_held_fix_rejection_uses_the_latest_verdict_before_restoring(self):
        job = self.autokas_review(("P2", "Skipped reel"))
        other = {**copy.deepcopy(job), "key": "pending-other", "reviewer": "coderabbit", "comment": 988}
        other.pop("fix_receipt", None)
        runner.queue_fix_work(other, self.api.pr)
        check = self.store.get(job["fix_receipt"])["check"]
        self.outcome(job, ("🚫", "P2 skipped reel"))
        self.finalize(job, "rejected")
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        self.outcome(job, ("⛔", "P2 skipped reel"), heading="⛔ blocked · new evidence · no changes")
        self.outcome(other)
        self.finalize(other, "rejected")
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")
        self.assertEqual(self.api.checks[check]["details_url"], REVIEW["html_url"])

    def test_rejection_passes_an_unchanged_push_made_while_the_fixer_ran(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    job = self.autokas_review(("P2", "Skipped reel"))
                    self.api.pr["head"]["sha"] = "c" * 40
                    check = runner.start_review_check(REPO, "c" * 40, "push")
                    runner.finish_review_check(REPO, check, "push", "failure", "1 P2", number=42,
                                               details_url="https://example/new-review" if changed else REVIEW["html_url"])
                    url = self.outcome(job, ("🚫", "P2 skipped reel"))
                    self.finalize(job, "rejected")
                    self.assertEqual(self.fix_check()["conclusion"], "failure")
                    self.assertEqual(self.api.checks[check]["conclusion"], "failure" if changed else "success")
                    if not changed:
                        self.assertEqual(self.api.checks[check]["details_url"], url)

    def test_legacy_held_settlement_is_not_restored(self):
        self.deliver()
        head = self.api.pr["head"]["sha"]
        check = runner.start_review_check(REPO, head, "settled:777")
        runner.finish_review_check(REPO, check, "settle", "success", "adjudicated",
                                   external_id="settled:777", number=42)
        self.store.put(f"held-review:{REPO}:42:{check}", {
            "head": head, "check": check,
            "payload": {"status": "completed", "conclusion": "success",
                        "output": {"title": "adjudicated", "summary": "adjudicated"}}})
        self.finalize(self.jobs[-1])
        self.assertEqual(self.api.checks[check]["conclusion"], "failure")

    def test_expired_work_reconciles_through_serialized_recovery(self):
        self.deliver()
        job = self.jobs[-1]
        record = self.store.get(job["fix_receipt"])
        record["expires_at"] = 1
        self.store.put(job["fix_receipt"], record)
        runner.worker.local({"mode": "fix_recover", "repo": REPO, "pr": 42, "key": "recovery"})
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:blocked"}])
        self.assertEqual(self.api.checks[501]["conclusion"], "failure")

    def test_expired_intake_does_not_clear_another_live_job(self):
        self.deliver()
        job = runner.event_job("pull_request_review", event("pull_request_review", REVIEW))
        job["key"] = "abandoned-intake"
        runner.register_fix_intake(job)
        record = self.store.get(job["fix_receipt"])
        record["expires_at"] = 1
        self.store.put(job["fix_receipt"], record)
        runner.worker.local({"mode": "fix_recover", "repo": REPO, "pr": 42, "key": "recovery"})
        self.assertNotIn(job["fix_receipt"], self.store.values)
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:fixing"}])

    def test_recovery_preserves_first_fixed_outcome_after_patch_failure(self):
        self.deliver()
        job = self.jobs[-1]
        record = self.store.get(job["fix_receipt"])
        record.update(expires_at=1, state="fixed")
        self.store.put(job["fix_receipt"], record)
        self.api.failures[("PATCH", f"repos/{REPO}/check-runs/501")] = RuntimeError("502")
        recovery = {"mode": "fix_recover", "repo": REPO, "pr": 42, "key": "recovery"}
        with self.assertRaises(RuntimeError):
            runner.worker.local(recovery)
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        runner.worker.local(recovery)
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:fixed"}])
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def test_legacy_work_gets_full_window_then_expires_at_boundary(self):
        self.deliver()
        job = self.jobs[-1]
        record = self.store.get(job["fix_receipt"])
        record.pop("expires_at")
        self.store.put(job["fix_receipt"], record)
        recovery = {"mode": "fix_recover", "repo": REPO, "pr": 42, "key": "recovery"}
        with patch.object(runner.time, "time", return_value=100):
            runner.worker.local(recovery)
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        with patch.object(runner.time, "time", return_value=100 + runner.FIX_RECEIPT_TTL):
            runner.worker.local(recovery)
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:blocked"}])

    def test_recovery_clears_orphan_fixing_label_without_receipts(self):
        self.api.pr["labels"] = [{"name": "autokas:fixing"}]
        runner.worker.local({"mode": "fix_recover", "repo": REPO, "pr": 42, "key": "recovery"})
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:blocked"}])

    def test_check_patch_failure_retains_reconciliation_then_retries(self):
        self.deliver()
        job = self.jobs[-1]
        self.api.failures[("PATCH", f"repos/{REPO}/check-runs/501")] = RuntimeError("502")
        self.finalize(job)
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(len(self.finalizers), 1)
        runner.worker.local(self.finalizers.pop())
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def exhaust_finalization(self):
        self.deliver()
        job = self.jobs[-1]
        for attempt in range(3):
            self.api.failures[("DELETE", f"repos/{REPO}/issues/42/labels/autokas%3Afixing")] = RuntimeError("502")
            if attempt == 0:
                self.finalize(job)
            else:
                runner.worker.local(self.finalizers.pop(0))
        self.assertEqual(self.finalizers, [])
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        return job

    def test_clean_gate_recovers_after_immediate_retries_are_exhausted(self):
        self.exhaust_finalization()
        with patch.object(runner.worker, "remote", side_effect=lambda job: runner.worker.local(job)):
            self.assertFalse(runner.review_fixes_pending(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:fixed"}])
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def test_settlement_recovers_after_immediate_retries_are_exhausted(self):
        self.exhaust_finalization()
        head = self.api.pr["head"]["sha"]
        comment = {"id": 777, "user": {**runner.CONFIG["pr_agent"], "type": "Bot"},
                   "body": runner.pr_agent_marker(head, 1, [{"severity": "P1"}]),
                   "pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/42",
                   "state": "COMMENTED", "commit_id": head,
                   "html_url": f"https://github.com/{REPO}/pull/42#pullrequestreview-777"}
        github = runner.github
        def read(path):
            if path.endswith("/permission"):
                return {"permission": "write"}
            if path.endswith("/pulls/42/reviews/777"):
                return comment
            return github(path)
        check = {"status": "completed", "conclusion": "failure", "details_url": comment["html_url"],
                 "html_url": "https://example/check"}
        with patch.object(runner, "github", side_effect=read), \
                patch.object(runner, "latest_review_check", return_value=check):
            runner.settle_review({"repo": REPO, "pr": 42, "key": "settle", "author": "kas",
                                 "author_type": "User", "comment": 777, "reason": "verified",
                                 "source_url": "https://example/settlement"})
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:fixed"}])

    def assert_last_intake_reconciles(self, outdated):
        self.deliver()
        first = self.jobs[-1]
        raw = runner.event_job("pull_request_review_comment",
                               event("pull_request_review_comment", self.api.findings[0]))
        runner.register_fix_intake(raw)
        self.finalize(first)
        self.assertEqual(self.api.checks[501]["conclusion"], "failure")
        self.assertIn({"name": "autokas:fixing"}, self.api.pr["labels"])
        if outdated:
            self.api.review["state"] = "DISMISSED"
        runner.worker.local(raw)
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertNotIn({"name": "autokas:fixing"}, self.api.pr["labels"])
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def test_dropping_the_last_outdated_intake_reconciles_the_gate(self):
        self.assert_last_intake_reconciles(True)

    def test_dropping_the_last_folded_intake_reconciles_the_gate(self):
        self.assert_last_intake_reconciles(False)

    def test_old_head_blocked_and_rejected_do_not_overwrite_a_clean_new_head(self):
        for state in ("blocked", "rejected"):
            with self.subTest(state=state):
                self.store.values.clear()
                self.api = GateGitHub()
                with patch.object(runner.urllib.request, "urlopen", self.api):
                    self.deliver()
                    old_job = self.jobs[-1]
                    self.api.pr["head"]["sha"] = "c" * 40
                    current = runner.start_review_check(REPO, "c" * 40, "current")
                    runner.finish_review_check(REPO, current, "current", "success", "no findings", number=42)
                    self.finalize(old_job, state)
                    self.assertEqual(self.api.checks[501]["conclusion"], "failure")
                    self.assertEqual(self.api.checks[current]["conclusion"], "success")
                    self.assertEqual(self.api.pr["labels"], [])

    def test_pool_spawn_with_lost_reply_stays_pending_and_the_actual_fixer_can_finish_fixed(self):
        def accepted_then_lost(job):
            self.capture_job(job)
            raise RuntimeError("reply lost")
        self.pool.return_value.run.spawn.side_effect = accepted_then_lost
        with self.assertRaises(RuntimeError):
            self.deliver()
        actual = self.jobs[-1]
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.checks[501]["status"], "in_progress")
        self.finalize(actual, "fixed")
        self.assertEqual(self.api.checks[501]["conclusion"], "success")
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))

    def test_two_accepted_pool_launches_execute_the_fixer_only_once(self):
        self.deliver()
        job = self.jobs[-1]
        self.store.put("started:" + job["key"], {"call": "first-call", "state": "started"})
        with patch.object(runner.modal, "current_function_call_id", return_value="duplicate-call"), \
                patch.object(runner, "check_proxy_model") as proxy:
            runner.PRWorker(pr_key=f"{REPO}#42").run.local(job)
        proxy.assert_not_called()
        self.assertTrue(runner.pending_fix_jobs(REPO, 42))

    def test_fix_check_summary_carries_the_stop_reason(self):
        self.deliver()
        job = self.jobs[-1]
        with patch.object(runner.worker, "remote", side_effect=lambda request: runner.worker.local(request)):
            runner.finalize_fix_work(job, "blocked", "omp exited with -9")
        output = self.api.checks[501]["output"]
        self.assertEqual((self.api.checks[501]["conclusion"], output["title"], output["summary"]),
                         ("failure", "fix blocked", "omp exited with -9"))
        self.assertEqual(self.api.pr["labels"], [{"name": "autokas:blocked"}])

    def test_followup_preemption_after_claim_recovers_before_finalization(self):
        self.deliver()
        job = self.jobs[-1]
        head = self.api.pr["head"]["sha"]
        key = f"{REPO}:pr_review:42:{head}"
        receipt = f"followup-review:{REPO}:42:{key}"
        started = []

        def start_review(review):
            started.append(review["head"])
            with patch.object(runner, "github", return_value={"state": "closed"}), \
                    patch.object(runner.modal, "current_function_call_id", return_value="review-call"):
                runner.pr_review.local(review)
            return Mock(object_id="review-call")

        with patch.object(runner.worker, "spawn", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.dispatch_fix_followup(job, {}, head)
        self.assertEqual(self.store.get(key), "claimed")
        self.assertIn(receipt, self.store.values)
        with patch.object(runner.worker, "spawn", side_effect=start_review):
            runner.recover_fix_work(REPO, 42)
            runner.recover_fix_work(REPO, 42)
        self.finalize(job)
        self.assertEqual(started, [head])
        self.assertNotIn(receipt, self.store.values)
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def test_preempted_published_fix_retries_followup_after_finalization(self):
        self.deliver()
        job = self.jobs[-1]
        old_head = self.api.pr["head"]["sha"]
        head = "b" * 40
        self.api.pr["head"]["sha"] = head
        key = f"{REPO}:pr_review:42:{head}"
        receipt = f"followup-review:{REPO}:42:{key}"
        started = []
        github = runner.github

        def published(path):
            if path.startswith(f"repos/{REPO}/compare/"):
                return {"status": "ahead"}
            return github(path)

        def start_review(review):
            self.assertFalse(runner.pending_fix_jobs(REPO, 42))
            started.append(review["head"])
            with patch.object(runner, "github", return_value={"state": "closed"}), \
                    patch.object(runner.modal, "current_function_call_id", return_value="review-call"):
                runner.pr_review.local(review)
            return Mock(object_id="review-call")

        attempts = [False]

        def dispatch_review(review):
            if not attempts[0]:
                attempts[0] = True
                raise RuntimeError("dispatch unavailable")
            return start_review(review)

        outcome = {"body": '### ✅ fixed\n<!-- omp-runner:fix ' + json.dumps({"commit": head}) + ' -->'}
        with patch.object(runner, "delivered_outcome", return_value=(outcome, None)), \
                patch.object(runner, "github", side_effect=published), \
                patch.object(runner.worker, "spawn", side_effect=dispatch_review), \
                patch.object(runner.worker, "remote", side_effect=lambda request: runner.worker.local(request)):
            self.assertTrue(runner.recover_preempted_fix(job, self.api.pr, {}, {"head": old_head}))
        self.assertEqual(started, [head])
        self.assertNotIn(receipt, self.store.values)
        self.assertFalse(runner.pending_fix_jobs(REPO, 42))
        self.assertEqual(self.api.checks[501]["conclusion"], "success")

    def test_retained_followup_waits_for_last_pending_fix(self):
        self.deliver()
        first = self.jobs[-1]
        last = {**copy.deepcopy(first), "key": "second-review",
                "fix_receipt": f"pending-fix:{REPO}:42:second-review"}
        self.store.put(last["fix_receipt"], {"head": self.api.pr["head"]["sha"], "job": last})
        head = self.api.pr["head"]["sha"]
        key = f"{REPO}:pr_review:42:{head}"
        receipt = f"followup-review:{REPO}:42:{key}"
        with patch.object(runner.worker, "spawn", side_effect=RuntimeError("dispatch unavailable")):
            runner.dispatch_fix_followup(first, {}, head)
        reviews = []

        def start_review(review):
            reviews.append(review["head"])
            self.store.put("review-started:" + review["key"], {"call": "review-call"})
            return Mock(object_id="review-call")

        with patch.object(runner.worker, "spawn", side_effect=start_review):
            self.finalize(first)
            self.assertEqual(reviews, [])
            self.assertIn(receipt, self.store.values)
            self.finalize(last)
        self.assertEqual(reviews, [head])
        self.assertNotIn(receipt, self.store.values)

    def test_followup_duplicate_keeps_recovery_until_worker_starts(self):
        job = {"repo": REPO, "pr": 42, "key": "fixer"}
        head = self.api.pr["head"]["sha"]
        key = f"{REPO}:pr_review:42:{head}"
        receipt = f"followup-review:{REPO}:42:{key}"
        self.store.put(key, "claimed")
        runner.dispatch_fix_followup(job, {}, head)
        self.assertIn(receipt, self.store.values)
        with patch.object(runner.worker, "spawn", return_value=Mock(object_id="queued")):
            runner.recover_fix_work(REPO, 42)
        self.assertIn(receipt, self.store.values)
        self.store.put("review-started:" + key, {"call": "queued"})
        with patch.object(runner.worker, "spawn") as spawn:
            runner.recover_fix_work(REPO, 42)
        spawn.assert_not_called()
        self.assertNotIn(receipt, self.store.values)



class WebhookIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_webhook_has_no_github_calls_and_failed_spawn_can_be_redelivered(self):
        payload = event("pull_request_review", REVIEW)
        raw = json.dumps(payload).encode()
        request = Mock(body=AsyncMock(return_value=raw), headers={"x-github-event": "pull_request_review",
            "x-hub-signature-256": "sha256=" + hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()})
        store = PendingStore()
        claims = Mock()
        claims.put.side_effect = AssertionError("blocking write in async webhook")
        claims.put.aio = AsyncMock(side_effect=store.put)
        claims.get.aio = AsyncMock(side_effect=store.get)
        claims.get.side_effect = store.get
        claims.pop.aio = AsyncMock(side_effect=store.pop)
        with patch.dict(os.environ, GITHUB_WEBHOOK_SECRET="test-secret"), \
                patch.dict(runner.CONFIG, allowed_owners=[REPO.split("/")[0]]), \
                patch.object(runner, "CLAIMS", claims), patch.object(runner, "github_request") as github, \
                patch.object(runner.worker, "spawn") as spawn:
            spawn.aio = AsyncMock(side_effect=[RuntimeError("spawn unavailable"), Mock(object_id="call")])
            with self.assertRaises(runner.HTTPException):
                await runner.webhook.local(request)
            pending = [value for key, value in store.values.items() if key.startswith("intake-fix:")]
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["launch"], "uncertain")
            # A process can die after claiming but before registering/spawning.
            key = runner.event_job("pull_request_review", payload)["key"]
            store.put(key, "claimed")
            response = await runner.webhook.local(request)
        self.assertEqual(response.status_code, 202)
        github.assert_not_called()
        self.assertEqual(spawn.aio.await_count, 2)


if __name__ == "__main__":
    unittest.main()
