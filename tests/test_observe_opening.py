import unittest

from scripts.observe_opening import summarize


class ObserverTests(unittest.TestCase):
    def test_echo_and_budget_freshness(self):
        data = {"mode": {"mode": "full"}, "report_age_s": 4,
                "runtime": {"stage": "full", "capabilities": ["ledger"],
                            "ledger": {"active": 12, "total": 11, "reserved": 3,
                                       "line_other": 20, "census_age_s": 71}},
                "opening": {"policy": {"keeper": "observe"}, "posts": [],
                            "private_site": "secret"}}
        sample = summarize(data)
        assert sample["applied"] == "observe" and sample["requested"] == "full"
        assert sample["placement_budget"] is None and sample["staffed_posts"] == 0
        assert "secret" not in str(sample)
        data["runtime"]["ledger"]["census_age_s"] = 70
        assert summarize(data)["placement_budget"]["remaining"] == 5
        data["report_age_s"] = 75
        assert summarize(data)["staffed_posts"] is None
        assert summarize(data)["applied"] is None
