import unittest

from porpoise import quota


def response():
    return {"ordinaryUsageAllowed": True,
            "rateLimits": {"limitId": "codex",
                           "primary": {"windowDurationMins": 300, "usedPercent": 90, "resetsAt": 2000},
                           "secondary": {"windowDurationMins": 10080, "usedPercent": 95, "resetsAt": 3000}}}


class QuotaTests(unittest.TestCase):
    def test_both_views_and_stop_boundaries(self):
        data = response()
        expected = {"five": {"remaining": 10, "reset": 2000},
                    "week": {"remaining": 5, "reset": 3000}}
        self.assertEqual(quota.parse(data, 1000), expected)
        data["rateLimitsByLimitId"] = {"codex": data["rateLimits"], "other": {}}
        self.assertEqual(quota.parse(data, 1000), expected)
        self.assertEqual(quota.wake_at(expected), 3180)
        expected["week"]["remaining"] = 6
        self.assertEqual(quota.wake_at(expected), 2180)
        expected["five"]["remaining"] = 11
        self.assertIsNone(quota.wake_at(expected))
        expected["week"]["remaining"] = 0
        self.assertEqual(quota.wake_at(expected), 3180)

    def test_no_inferred_recovery(self):
        for allowed in (False, None, 1):
            data = response()
            data.update(ordinaryUsageAllowed=allowed, rateLimitResetCredits={"availableCount": 1})
            data["rateLimits"]["credits"] = {"hasCredits": True, "unlimited": True}
            with self.assertRaises(ValueError):
                quota.parse(data, 1000)
        for update in ({"limitId": "other"}, {"rateLimitReachedType": "rate_limit_reached"},
                       {"spendControlReached": True}, {"secondary": None}):
            data = response()
            data["rateLimits"].update(update)
            with self.assertRaises(ValueError):
                quota.parse(data, 1000)
        for update in ({"usedPercent": True}, {"usedPercent": 101}, {"usedPercent": -1},
                       {"resetsAt": 1000}, {"resetsAt": 2000000}, {"windowDurationMins": 60}):
            data = response()
            data["rateLimits"]["primary"].update(update)
            with self.assertRaises(ValueError):
                quota.parse(data, 1000)

    def test_polling(self):
        for remaining, delay in ((41, 240), (40, 60), (20, 60), (19, 40)):
            snapshot = {"five": {"remaining": 90}, "week": {"remaining": remaining}}
            self.assertEqual(quota.interval(snapshot), delay)

    def test_last_uncached_input(self):
        usage = {"last": {"inputTokens": 200, "cachedInputTokens": 150},
                 "total": {"inputTokens": 50000}}
        self.assertFalse(quota.should_replace(usage, 50))
        self.assertTrue(quota.should_replace(usage, 49))
        usage["last"]["cachedInputTokens"] = 201
        with self.assertRaises(ValueError):
            quota.should_replace(usage, 50)
