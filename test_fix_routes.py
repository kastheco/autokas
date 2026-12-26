"""Which route a fix job gets from its PR's review history, through the real router."""

import copy
import unittest
import urllib.error
from unittest.mock import Mock, patch

import runner
from test_merge_gate import PendingStore
from test_pr_review import HEAD, PR, comment_event
from test_queue_ack import REPO
from test_runner import section


def setUpModule():
    owners = patch.dict(runner.CONFIG, allowed_owners=["example-org", "example"])
    owners.start()
    unittest.addModuleCleanup(owners.stop)


ROUND_1, ROUND_2 = "1" * 40, "2" * 40


def finding(file="cart.py", severity="P2", **extra):
    return {"severity": severity, "header": "Total ignores the discount", "file": file, "lines": "7-9",
            "content": "the total is wrong for an empty cart.", **extra}


def again(comment, index=0, file="cart.py", prior="unresolved", **extra):
    """A finding that a review raised before, first at this review and position."""
    return finding(file, prior=prior, **{"from": [comment, index]}, **extra)


def review(comment, head, round_, findings, **marker):
    return {"id": comment, "user": {**runner.CONFIG["pr_agent"], "type": "Bot"},
            "body": runner.pr_agent_marker(head, round_, findings, **marker),
            "state": "COMMENTED", "commit_id": head,
            "pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/42",
            "html_url": f"https://github.com/{REPO}/pull/42#pullrequestreview-{comment}"}


class FixRouteTests(unittest.TestCase):
    def setUp(self):
        self.store = PendingStore()
        self.jobs, self.logs, self.inputs = [], [], []
        routes = patch.object(runner, "FIX_ROUTES", {})
        routes.start()
        self.addCleanup(routes.stop)
        pool = Mock()
        pool.return_value.run.spawn.side_effect = lambda job: (self.jobs.append(copy.deepcopy(job))
                                                               or Mock(object_id="coding"))
        for target, value in (("CLAIMS", self.store), ("PRWorker", pool), ("REPO_WORKERS", {}),
                              ("set_fix_label", Mock()), ("start_review_check", Mock(return_value=None)),
                              ("log", lambda event, **fields: self.logs.append((event, fields)))):
            patcher = patch.object(runner, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        spawn = patch.object(runner.worker, "spawn", side_effect=lambda job: (
            self.inputs.append(copy.deepcopy(job)) or runner.worker.local(copy.deepcopy(job)) or Mock(object_id="router")))
        spawn.start()
        self.addCleanup(spawn.stop)

    def reads(self, reviews, renames=None):
        """GitHub as the router sees it. `renames` maps an old head to its renamed files, or None for a lost commit."""
        def read(path):
            if path == f"repos/{REPO}/pulls/42":
                return copy.deepcopy(PR)
            if path == f"repos/{REPO}/pulls/42/reviews?per_page=100&page=1":
                return reviews
            if path.endswith("/permission"):
                return {"permission": "write"}
            if path.startswith(f"repos/{REPO}/compare/"):
                old, _, head = path.rsplit("/", 1)[1].partition("...")
                self.assertEqual(head, f"{HEAD}?per_page=1")
                renamed = (renames or {}).get(old, {})
                if renamed is None:
                    raise urllib.error.HTTPError(path, 404, "gone", {}, None)
                return {"files": [{"filename": "added.py", "status": "added"}]
                        + [{"filename": new, "previous_filename": before, "status": "renamed"}
                           for before, new in renamed.items()]}
            return next(item for item in reviews if path == f"repos/{REPO}/pulls/42/reviews/{item['id']}")
        return read

    def post(self, findings, round_=1, earlier=(), tried=(), renames=None, wrap=lambda read: read, **marker):
        """Post one review the way `pr_review` does. `wrap` can break the reads the router makes for it."""
        self.store.values.clear()
        for found in (self.jobs, self.logs, self.inputs):
            found.clear()
        if tried:
            self.store.put(f"fix-tried:{REPO}:42", set(tried))
        current = review(777, HEAD, round_, findings, **marker)
        with (patch.object(runner, "github", side_effect=wrap(self.reads([*earlier, current], renames))),
              patch.object(self.store, "get", side_effect=wrap(self.store.get))):
            runner.dispatch(runner.event_job("pull_request_review", {
                "action": "submitted", "repository": {"full_name": REPO}, "sender": current["user"],
                "review": current, "pull_request": copy.deepcopy(PR)}, posted_review=True))

    def queued_route(self):
        [job] = self.jobs
        [logged] = [fields for event, fields in self.logs if event == "fix_routed"]
        self.assertEqual((job["route"], job["route_reason"]), (logged["route"], logged["reason"]))
        return job["route"], job["route_reason"]

    def route(self, *args, **kwargs):
        self.post(*args, **kwargs)
        return self.queued_route()

    def test_each_route_and_reason(self):
        cart = [review(701, ROUND_1, 1, [finding()])]
        cases = (
            ("half fixed", dict(findings=[again(701, prior="partial")], round_=2, earlier=cart),
             ("deep", "half-fixed finding")),
            ("P0 in a first round", dict(findings=[finding(severity="P0")]), ("deep", "P0 or P1 finding")),
            ("P1 in a first round", dict(findings=[finding(severity="P1")]), ("deep", "P0 or P1 finding")),
            ("unresolved after a fix attempt",
             dict(findings=[again(701)], round_=2, earlier=cart, tried=[(701, 0)]),
             ("deep", "raised again after a fix attempt")),
            ("unresolved after two rounds, tried only in the first",
             dict(findings=[again(701)], round_=3, tried=[(701, 0)], earlier=[*cart, review(702, ROUND_2, 2, [again(701)])]),
             ("deep", "raised again after a fix attempt")),
            ("unresolved, but no fixer ever ran",
             dict(findings=[again(701)], round_=2, earlier=cart), ("normal", "later round")),
            ("unresolved, but the fixer worked on another finding in the file",
             dict(findings=[again(701)], round_=2, earlier=cart, tried=[(701, 1), (700, 0)]), ("normal", "later round")),
            ("new finding when the same head was reviewed again",
             dict(findings=[finding()], round_=2, earlier=[review(701, HEAD, 1, [finding()])]),
             ("deep", "new finding in a file with an earlier one")),
            ("new finding in a known file", dict(findings=[finding()], round_=2, earlier=cart),
             ("deep", "new finding in a file with an earlier one")),
            ("new finding in another file", dict(findings=[finding("mail.py")], round_=2, earlier=cart),
             ("normal", "later round")),
            ("new finding in a file that only had one below the threshold",
             dict(findings=[finding()], round_=2, earlier=[review(701, ROUND_1, 1, [finding(severity="P3")])]),
             ("normal", "later round")),
            ("findings without a file don't match each other",
             dict(findings=[finding("")], round_=2, earlier=[review(701, ROUND_1, 1, [finding("")])]),
             ("normal", "later round")),
            ("few P2s in a first round", dict(findings=[finding(), finding("mail.py"), finding("tax.py")]),
             ("quick", "small first round")),
            ("many P2s in a first round", dict(findings=[finding(f"{n}.py") for n in range(4)]),
             ("normal", "too many findings for quick")),
            ("first review is a restack", dict(findings=[finding()], round_=0, restack=True),
             ("quick", "small first round")),
            ("restack after a counted round", dict(findings=[finding("mail.py")], earlier=cart, restack=True),
             ("normal", "later round")),
            ("restack that repeats a finding no fixer worked on",
             dict(findings=[again(701)], earlier=cart, restack=True), ("normal", "later round")),
            ("restack with a new finding in a known file", dict(findings=[finding()], earlier=cart, restack=True),
             ("deep", "new finding in a file with an earlier one")),
            ("unresolved in a file renamed since the fix attempt",
             dict(findings=[again(701, file="basket.py")], round_=2, earlier=cart, tried=[(701, 0)]),
             ("deep", "raised again after a fix attempt")),
            ("new finding in a renamed file",
             dict(findings=[finding("basket.py")], round_=2, earlier=cart, renames={ROUND_1: {"cart.py": "basket.py"}}),
             ("deep", "new finding in a file with an earlier one")),
            ("earlier head lost in a force-push",
             dict(findings=[finding("basket.py")], round_=2, earlier=cart, renames={ROUND_1: None}),
             ("normal", "later round")),
            ("new finding in a file whose earlier one was replaced by a clean review of the same head",
             dict(findings=[finding()], round_=3, earlier=[*cart, review(702, ROUND_1, 2, [])]),
             ("deep", "new finding in a file with an earlier one")),
        )
        for name, review_, expected in cases:
            with self.subTest(name):
                self.assertEqual(self.route(**review_), expected)

    def test_hardest_finding_decides_a_mixed_review(self):
        cart = [review(701, ROUND_1, 1, [finding()])]
        self.assertEqual(self.route([finding("mail.py"), finding("tax.py"), again(701, prior="partial")], 2, cart),
                         ("deep", "half-fixed finding"))
        # these never reach the fixer, so they can't raise the route.
        for left_out in (again(701, prior="partial", severity="P3"), again(701, prior="partial", needs_person=True)):
            with self.subTest(left_out):
                self.assertEqual(self.route([finding("mail.py"), left_out], 2, cart, tried=[(701, 0)]),
                                 ("normal", "later round"))

    def test_quick_requires_only_selected_p2_findings(self):
        with patch.dict(runner.CONFIG["pr_review"], fix_severity="P3"):
            for severities in (("P3",), ("P2", "P3"), ("P2",)):
                with self.subTest(severities=severities):
                    route = self.route([finding(f"{index}.py", severity=severity)
                                        for index, severity in enumerate(severities)])
                    self.assertEqual(route[0], "quick" if severities == ("P2",) else "normal")
        self.assertEqual(self.route([finding(), finding("mail.py", severity="P3")])[0], "quick")

    def test_comparison_at_file_limit_is_unavailable_history(self):
        cart = [review(701, ROUND_1, 1, [finding()])]
        for count in (299, 300):
            def capped(call):
                def run(target, *args):
                    if "/compare/" in target:
                        return {"files": [{"filename": f"{index}.py", "status": "modified"}
                                          for index in range(count)]}
                    return call(target, *args)
                return run

            with self.subTest(count=count):
                self.assertEqual(self.route([finding("basket.py")], 2, cart, wrap=capped),
                                 ("normal", "review history unavailable" if count == 300 else "later round"))
                self.assertEqual("fix_history_unavailable" in [event for event, _ in self.logs], count == 300)
                self.assertEqual(self.route([finding("basket.py", severity="P1")], 2, cart, wrap=capped),
                                 ("deep", "P0 or P1 finding"))

    def test_quick_limit_comes_from_the_config(self):
        for routes, expected in (({"quick": {"max_findings": 1}}, "normal"), ({"quick": {"max_findings": 2}}, "quick"),
                                 ({"quick": {}}, "quick"), ({}, "quick")):
            with self.subTest(routes=routes), patch.object(runner, "FIX_ROUTES", routes):
                self.assertEqual(self.route([finding(), finding("mail.py")])[0], expected)

    def test_no_interrupted_or_failed_read_costs_the_fix(self):
        """Modal redelivers an interrupted router input. wherever a read stops it, exactly one fixer starts."""
        renamed = dict(findings=[finding("basket.py"), again(701)], round_=2, renames={ROUND_1: {"cart.py": "basket.py"}},
                       earlier=[review(701, ROUND_1, 1, [finding()])])
        for read in ("/reviews?per_page", "/compare/", "fix-tried:"):
            for error in (KeyboardInterrupt(), TimeoutError("unavailable")):
                errors = [error]

                def fail_once(call):
                    def run(target, *args):
                        if read in target and errors:
                            raise errors.pop()
                        return call(target, *args)
                    return run

                with self.subTest(read=read, error=type(error).__name__):
                    if isinstance(error, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            self.post(**renamed, wrap=fail_once)
                        self.assertEqual(self.jobs, [])
                        current = review(777, HEAD, 2, renamed["findings"])
                        with patch.object(runner, "github", side_effect=self.reads(
                                [*renamed["earlier"], current], renamed["renames"])):
                            runner.worker.local(copy.deepcopy(self.inputs[0]))
                        self.assertEqual(self.queued_route(), ("deep", "new finding in a file with an earlier one"))
                    else:
                        self.assertEqual(self.route(**renamed, wrap=fail_once), ("normal", "review history unavailable"))
                        self.assertIn("fix_history_unavailable", [event for event, _ in self.logs])
                    self.assertEqual(errors, [])
                    self.assertTrue(runner.pending_fix_jobs(REPO, 42))

    def test_failed_history_read_keeps_what_the_review_itself_shows(self):
        def fail(call):
            def run(target, *args):
                if "/reviews?per_page" in target:
                    raise TimeoutError("unavailable")
                return call(target, *args)
            return run
        self.assertEqual(self.route([again(701, prior="partial")], wrap=fail), ("deep", "half-fixed finding"))

    def test_history_and_renames_are_only_read_when_they_can_change_the_route(self):
        cart = [review(701, ROUND_1, 1, [finding()])]
        for name, unread, review_, expected in (
                ("repeat after a fix attempt", "/reviews?per_page",
                 dict(findings=[again(701), finding("mail.py")], round_=2, earlier=cart, tried=[(701, 0)]),
                 ("deep", "raised again after a fix attempt")),
                ("only a repeat", "/reviews?per_page", dict(findings=[again(701)], round_=2, earlier=cart),
                 ("normal", "later round")),
                ("new finding on the known path", "/compare/",
                 dict(findings=[finding(), finding("mail.py")], round_=2, earlier=cart),
                 ("deep", "new finding in a file with an earlier one"))):
            def fail(call, unread=unread):
                def run(target, *args):
                    if unread in target:
                        raise TimeoutError("unavailable")
                    return call(target, *args)
                return run

            with self.subTest(name):
                self.assertEqual(self.route(**review_, wrap=fail), expected)

    def test_other_reviewers_stay_normal(self):
        comment = {"id": 555, "user": {**runner.CONFIG["coderabbit"], "type": "Bot"},
                   "issue_url": f"https://api.github.com/repos/{REPO}/issues/42",
                   "body": section("Prompt for AI Agents", "Handle the empty cart.")}
        job = runner.event_job("issue_comment", {
            "action": "created", "repository": {"full_name": REPO}, "sender": comment["user"], "comment": comment,
            "issue": {"number": 42, "pull_request": {"url": f"https://api.github.com/repos/{REPO}/pulls/42"}}})
        with patch.object(runner, "github", side_effect=self.reads([review(701, ROUND_1, 1, [finding()])])):
            runner.dispatch(job)
        self.assertEqual((self.jobs[0]["route"], self.jobs[0]["route_reason"]), ("normal", "no review history"))

    def test_fix_anyway_is_routed_from_the_same_history(self):
        last = runner.CONFIG["pr_review"]["max_fix_rounds"] + 1
        for name, round_, raised, tried in (("past the limit", last, again(701), {(701, 0)}),
                                            ("a person had to look", 2, again(701, needs_person=True), set())):
            with self.subTest(name):
                self.store.values.clear()
                self.jobs.clear()
                self.store.put(f"fix-tried:{REPO}:42", tried)
                reviews = [review(701, ROUND_1, round_ - 1, [finding()]), review(777, HEAD, round_, [raised])]
                with patch.object(runner, "github", side_effect=self.reads(reviews)):
                    runner.worker.local(runner.event_job(*comment_event("!kas fix review 777")))
                [job] = self.jobs
                self.assertTrue(job["bypass_depth"])
                self.assertEqual((job["route"], job["route_reason"]), ("deep", "raised again after a fix attempt"))

    def test_relaunch_after_a_lost_spawn_reply_keeps_the_route(self):
        spawn = runner.PRWorker.return_value.run.spawn
        launch, spawn.side_effect = spawn.side_effect, TimeoutError("lost reply")
        with self.assertRaises(TimeoutError):
            self.route([again(701, prior="partial")], 2)
        spawn.side_effect = launch
        # what the history says by now doesn't matter: the receipt already holds the route.
        with patch.object(runner, "github", side_effect=self.reads([])):
            runner.worker.local({"repo": REPO, "pr": 42, "mode": "fix_reconcile", "key": "recover"})
        self.assertEqual([(job["route"], job["route_reason"]) for job in self.jobs], [("deep", "half-fixed finding")])


class FixRouteConfigTests(unittest.TestCase):
    def check(self, **config):
        return runner.fix_route_config({"omp_models": {"providers": {"proxy": {"models": [{"id": "big"}, {"id": "small"}]}}},
                                        **config})

    def test_valid_routes_pass_and_stay_optional(self):
        self.assertEqual(self.check(), {})
        for routes in ({}, {"deep": {}}, {"normal": {"thinking": "low"}}, {"quick": {"max_findings": 0}},
                       {"quick": {"model": "proxy/small", "thinking": "medium", "service_tier": "default", "max_findings": 3},
                        "deep": {"model": "proxy/big", "thinking": "high", "service_tier": "priority"}}):
            with self.subTest(routes=routes):
                self.assertEqual(self.check(fix_routes=routes), routes)

    def test_a_provider_without_a_model_list_is_valid_but_no_route_can_name_its_models(self):
        providers = {"proxy": {"models": [{"id": "big"}]}, "local": {"baseUrl": "http://127.0.0.1:1/v1"}}
        for routes in ({}, {"deep": {"model": "proxy/big"}}):
            with self.subTest(routes=routes):
                self.assertEqual(self.check(omp_models={"providers": providers}, fix_routes=routes), routes)
        self.assertEqual(self.check(omp_models={"providers": providers}), {})
        with self.assertRaisesRegex(ValueError, "fix_routes.deep.model can't be checked: .*'local'"):
            self.check(omp_models={"providers": providers}, fix_routes={"deep": {"model": "local/big"}})

    def test_wrong_routes_are_rejected(self):
        for routes in (None, [], {"deeper": {}}, {"deep": None}, {"deep": "proxy/big"},
                       {"deep": {"model": "proxy/bigger"}}, {"deep": {"model": "big"}}, {"deep": {"model": None}},
                       {"deep": {"model": ["proxy/big"]}}, {"deep": {"thinking": "hihg"}}, {"deep": {"service_tier": "fast"}},
                       {"deep": {"effort": "high"}}, {"deep": {"max_findings": 3}}, {"quick": {"max_findings": "3"}},
                       {"quick": {"max_findings": 2.5}}, {"quick": {"max_findings": True}}, {"quick": {"max_findings": None}},
                       {"quick": {"max_findings": -1}}):
            with self.subTest(routes=routes), self.assertRaisesRegex(ValueError, "fix_routes"):
                self.check(fix_routes=routes)


if __name__ == "__main__":
    unittest.main()
