import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from backend.app.services.coverage import coverage, coverage_change
from backend.app.services.greenhouse_watch import GreenhouseWatch
from backend.tests.test_judgment_changes import match, posting
from contracts import RequirementLevel


class CoverageTest(unittest.TestCase):
    def test_weighted_groups_and_order(self):
        job = posting("a", "b", "c", "d", "e", "f")
        for i in (2, 3, 4):
            job.requirements[i] = job.requirements[i].model_copy(update={"level": RequirementLevel.PREFERRED})
        job.requirements[5] = job.requirements[5].model_copy(update={"level": RequirementLevel.TECH})
        rows = [match("a", "confirmed"), match("b", "unverified"), match("c", "partial"),
                match("d", "self_reported"), match("f", "confirmed")]
        state = {"posting": job, "matches": rows}
        self.assertEqual(coverage(state), {"required": 50, "preferred": 33})
        self.assertEqual(coverage(dict(state, matches=rows[::-1])), coverage(state))
        self.assertEqual(coverage_change(state, dict(state, matches=[rows[0], match("b", "partial"), *rows[2:]])),
                         {"required": {"before": 50, "after": 75}})

    def test_no_baseline_or_empty_group(self):
        self.assertEqual(coverage({"posting": posting("a")}), {})
        self.assertEqual(coverage({"posting": posting("a"), "matches": [match("a", "unverified")]}),
                         {"required": 0})

    def test_same_score_does_not_write_alert(self):
        service = Mock()
        before = {"posting": posting("a"), "matches": [match("a", "partial")]}
        after = dict(before, matches=[match("a", "self_reported")])
        event = SimpleNamespace(posting_id="greenhouse-demo-1")
        GreenhouseWatch.reassessed(service, event, before, after, None)
        service.connections.connection.assert_not_called()
