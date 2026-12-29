import unittest
from unittest import mock

import config


class ParseChatIdsTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(config.parse_chat_ids(None), ([], []))
        self.assertEqual(config.parse_chat_ids(""), ([], []))
        self.assertEqual(config.parse_chat_ids("123"), ([123], []))
        self.assertEqual(config.parse_chat_ids(" 123 , 456,, ;789 "), ([123, 456, 789], []))
        self.assertEqual(config.parse_chat_ids("123, abc, 4.5"), ([123], ["abc", "4.5"]))


class NormalizeMacTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(config.normalize_mac("DC:DA:0C:DF:CE:18"), "dcda0cdfce18")
        self.assertEqual(config.normalize_mac(" 48F6EEB6EC00 "), "48f6eeb6ec00")
        self.assertEqual(config.normalize_mac("dc-da-0c-df-ce-18"), "dcda0cdfce18")
        self.assertIsNone(config.normalize_mac(""))
        self.assertIsNone(config.normalize_mac("  "))
        self.assertIsNone(config.normalize_mac(None))


class InternetAlertChatIdsTest(unittest.TestCase):
    def ids(self, admin, extra):
        with mock.patch.object(config, "ADMIN_CHAT_ID", admin), \
                mock.patch.object(config, "INTERNET_ALERT_CHAT_IDS", extra):
            return config.internet_alert_chat_ids()

    def test_owner_and_extra_admins_without_duplicates(self):
        self.assertEqual(self.ids(777, [888, 777, 999]), [777, 888, 999])

    def test_only_owner(self):
        self.assertEqual(self.ids(777, []), [777])

    def test_only_extra_admins(self):
        self.assertEqual(self.ids(None, [888]), [888])

    def test_nobody(self):
        self.assertEqual(self.ids(None, []), [])


class ValidateTest(unittest.TestCase):
    def required(self):
        return mock.patch.object(config, "_REQUIRED", {"BOT_TOKEN": "x"})

    def test_invalid_internet_alert_ids_stop_start(self):
        with self.required(), mock.patch.object(config, "_INVALID_INTERNET_ALERT_IDS", ["abc"]):
            with self.assertRaises(SystemExit) as error:
                config.validate()
        self.assertIn("INTERNET_ALERT_CHAT_IDS", str(error.exception))
        self.assertIn("abc", str(error.exception))

    def test_valid(self):
        with self.required(), mock.patch.object(config, "_INVALID_INTERNET_ALERT_IDS", []):
            config.validate()


if __name__ == "__main__":
    unittest.main()


class ScheduleConfigTest(unittest.TestCase):
    def test_normalize_group(self):
        self.assertEqual(config.normalize_group("2.1"), "2.1")
        self.assertEqual(config.normalize_group(" gpv2.1 "), "2.1")
        self.assertIsNone(config.normalize_group(""))
        self.assertIsNone(config.normalize_group(None))

    def test_default_group_is_buildings_queue(self):
        import importlib
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("SCHEDULE_GROUP", None)
            self.assertEqual(importlib.reload(config).SCHEDULE_GROUP, "6.1")
        importlib.reload(config)

    def validate(self, **settings):
        with mock.patch.object(config, "_REQUIRED", {"BOT_TOKEN": "x"}), \
                mock.patch.object(config, "_INVALID_INTERNET_ALERT_IDS", []), \
                mock.patch.multiple(config, **settings):
            config.validate()

    def test_valid_and_disabled(self):
        self.validate(SCHEDULE_GROUP="2.1", SCHEDULE_REMIND_MINUTES=30)
        self.validate(SCHEDULE_GROUP=None, SCHEDULE_URL="")

    def test_invalid_values_stop_start(self):
        cases = [
            ({"SCHEDULE_GROUP": "друга"}, "SCHEDULE_GROUP"),
            ({"SCHEDULE_GROUP": "2.1", "SCHEDULE_URL": ""}, "SCHEDULE_URL"),
            ({"SCHEDULE_REMIND_MINUTES": 0}, "SCHEDULE_REMIND_MINUTES"),
        ]
        for settings, name in cases:
            with self.subTest(name), self.assertRaises(SystemExit) as error:
                self.validate(**settings)
            self.assertIn(name, str(error.exception))
