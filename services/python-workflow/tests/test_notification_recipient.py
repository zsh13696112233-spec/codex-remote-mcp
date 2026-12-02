import json
import unittest

from tests.test_workflow_outcomes import result
from workflow_outcomes import parse, schema, validate


class NotificationRecipientTests(unittest.TestCase):
    def test_recipient_decision_is_independent_of_business_outcome(self):
        for outcome in ("success", "no_task", "blocked"):
            for recipient in (None, {"status": "set", "displayName": "李四", "reason": ""},
                              {"status": "clear", "displayName": "", "reason": ""},
                              {"status": "unavailable", "displayName": "", "reason": "未确认接手人"}):
                with self.subTest(outcome=outcome, recipient=recipient):
                    value = result(outcome)
                    value["notificationRecipient"] = recipient
                    self.assertEqual(parse(json.dumps(value)), value)

    def test_recipient_validation(self):
        for recipient in ("李四", {}, {"status": "other", "displayName": "", "reason": ""},
                          {"status": "set", "displayName": " ", "reason": ""},
                          {"status": "clear", "displayName": "王五", "reason": ""},
                          {"status": "unavailable", "displayName": "", "reason": ""},
                          {"status": "set", "displayName": "张" * 161, "reason": ""},
                          {"status": "set", "displayName": "李四", "reason": "", "userId": "123"}):
            with self.subTest(recipient=recipient), self.assertRaises(ValueError):
                validate({**result(), "notificationRecipient": recipient})

    def test_versions_validate_their_own_fields(self):
        for version in (2, 3, 4, 5):
            self.assertIn("notificationRecipient", schema(version)["required"])
            self.assertNotIn("jiraDeveloper", schema(version)["properties"])
        value = result()
        del value["notificationRecipient"]
        self.assertEqual(validate(value, 1), value)
        with self.assertRaises(ValueError):
            validate(value, 2)
        for version in (True, 0, 6, "2"):
            with self.assertRaises(ValueError):
                schema(version)
