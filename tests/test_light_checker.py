import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

import requests

import light_checker
from light_checker import (
    INITIAL,
    INTERNET,
    LOST,
    RESTORED,
    LightChecker,
    Reading,
    ShellyApiError,
    StateChange,
    StateTracker,
    format_alert,
    format_duration,
    format_moment,
    format_status_message,
)

MAC = "48f6eeb6ec00"
NOW = 1_800_000_000


def device(voltage=230.5, freq=50.0, **extra):
    status = {"switch:0": {"id": 0, "voltage": voltage, "freq": freq}}
    status.update(extra)
    return status


def payload(devices):
    return {"isok": True, "data": {"devices_status": devices}}


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._json


class FakeSession:
    """Повертає (або кидає) заздалегідь задані відповіді по черзі."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def post(self, url, data=None, timeout=None):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_checker(*responses, mac=MAC, router_host=None):
    session = FakeSession(*responses)
    return LightChecker(auth_key="key", base_url="https://shelly.test", target_mac=mac,
                        session=session, router_host=router_host, router_port=8080), session


class ParseReadingTest(unittest.TestCase):
    def setUp(self):
        self.checker, _ = make_checker()

    def parse(self, devices):
        return self.checker.parse_reading({"devices_status": devices}, NOW)

    def test_light_present(self):
        r = self.parse({MAC: device(230.5, 49.9)})
        self.assertTrue(r.has_light)
        self.assertEqual(r.voltage, 230.5)
        self.assertEqual(r.frequency, 49.9)
        self.assertTrue(r.online)

    def test_mac_is_case_insensitive(self):
        self.assertTrue(self.parse({MAC.upper(): device()}).has_light)

    def test_low_voltage_means_no_light(self):
        r = self.parse({MAC: device(voltage=40)})
        self.assertIs(r.has_light, False)
        self.assertEqual(r.voltage, 40)

    def test_device_missing_means_offline(self):
        r = self.parse({"other": device()})
        self.assertIs(r.has_light, False)
        self.assertIs(r.online, False)

    def test_no_devices_means_offline(self):
        self.assertIs(self.checker.parse_reading({}, NOW).has_light, False)
        self.assertIs(self.parse({}).has_light, False)

    def test_dev_info_offline(self):
        r = self.parse({MAC: device(_dev_info={"online": False})})
        self.assertIs(r.has_light, False)
        self.assertIs(r.online, False)

    def test_missing_voltage_is_unknown(self):
        r = self.parse({MAC: {"sys": {}}})
        self.assertIsNone(r.has_light)
        self.assertIsNotNone(r.error)

    def test_first_device_when_no_target_mac(self):
        checker, _ = make_checker(mac=None)
        r = checker.parse_reading({"devices_status": {"abc": device(220)}}, NOW)
        self.assertTrue(r.has_light)

    def test_updated_is_parsed_as_utc(self):
        updated = datetime.fromtimestamp(NOW - 300, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        r = self.parse({MAC: device(_updated=updated)})
        self.assertEqual(r.device_time, NOW - 300)

    def test_updated_in_future_is_ignored(self):
        updated = datetime.fromtimestamp(NOW + 3600, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.assertIsNone(self.parse({MAC: device(_updated=updated)}).device_time)

    def test_boot_time_from_gen2_sys(self):
        r = self.parse({MAC: device(sys={"unixtime": NOW - 60, "uptime": 3600})})
        self.assertEqual(r.boot_time, NOW - 60 - 3600)

    def test_boot_time_from_gen1_fields(self):
        r = self.parse({MAC: device(unixtime=NOW - 30, uptime=100)})
        self.assertEqual(r.boot_time, NOW - 130)

    def test_boot_time_falls_back_to_updated_when_clock_not_synced(self):
        updated = datetime.fromtimestamp(NOW - 10, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        r = self.parse({MAC: device(_updated=updated, sys={"unixtime": None, "uptime": 50})})
        self.assertEqual(r.boot_time, NOW - 60)

    def test_boot_time_unknown_without_uptime(self):
        self.assertIsNone(self.parse({MAC: device(sys={"unixtime": NOW})}).boot_time)


    def test_mac_with_colons(self):
        checker, _ = make_checker(mac="48:F6:EE:B6:EC:00")
        self.assertTrue(checker.parse_reading({"devices_status": {MAC: device()}}, NOW).has_light)

    def test_relay_output(self):
        r = self.parse({MAC: {"switch:0": {"voltage": 230, "output": True}}})
        self.assertIs(r.output, True)
        self.assertIsNone(self.parse({MAC: device()}).output)


PLUG = "dcda0cdfce99"


class ParsePlugTest(unittest.TestCase):
    def checker(self, plug_mac=PLUG):
        return LightChecker(auth_key="key", base_url="https://shelly.test", target_mac=MAC,
                            session=FakeSession(), router_host=None, plug_mac=plug_mac)

    def test_plug_is_parsed_from_same_response(self):
        plug_status = {"switch:0": {"voltage": 228.4, "freq": 50.0, "output": False},
                       "sys": {"unixtime": NOW - 5, "uptime": 600}}
        r = self.checker().parse_reading({"devices_status": {MAC: device(), PLUG: plug_status}}, NOW)
        self.assertTrue(r.has_light)  # стан модуля міста не змінюється
        self.assertIsNotNone(r.plug)
        self.assertIs(r.plug.has_light, True)
        self.assertIs(r.plug.online, True)
        self.assertIs(r.plug.output, False)
        self.assertEqual(r.plug.voltage, 228.4)
        self.assertEqual(r.plug.boot_time, NOW - 605)

    def test_plug_missing_or_offline(self):
        r = self.checker().parse_reading({"devices_status": {MAC: device()}}, NOW)
        self.assertIs(r.plug.online, False)
        self.assertIs(r.plug.has_light, False)
        offline = device(_dev_info={"online": False})
        r = self.checker().parse_reading({"devices_status": {MAC: device(), PLUG: offline}}, NOW)
        self.assertIs(r.plug.online, False)

    def test_routine_log_lines_only_on_change(self):
        # Перевірки йдуть часто: однаковий стан не пишеться в лог на кожному читанні
        checker = self.checker()
        with self.assertLogs("light_checker", "INFO") as logs:
            checker.parse_reading({"devices_status": {MAC: device(230.1), PLUG: device(229.0)}}, NOW)
            checker.parse_reading({"devices_status": {MAC: device(229.4), PLUG: device(228.7)}}, NOW)
            checker.parse_reading({"devices_status": {MAC: device(12.0), PLUG: device(228.7)}}, NOW)
            checker.parse_reading({"devices_status": {MAC: device(_dev_info={"online": False}),
                                                      PLUG: device(_dev_info={"online": False})}}, NOW)
            checker.parse_reading({"devices_status": {MAC: device(_dev_info={"online": False}),
                                                      PLUG: device(_dev_info={"online": False})}}, NOW)
        voltage_lines = [m for m in logs.output if "Напруга" in m]
        self.assertEqual(len(voltage_lines), 2)  # 230.1 (світло є) і 12.0 (світла немає)
        self.assertIn("НЕМАЄ", voltage_lines[1])
        self.assertEqual(sum("пристрій офлайн" in m for m in logs.output), 1)
        self.assertEqual(sum("Розетка після перемикача" in m for m in logs.output), 2)

    def test_city_offline_plug_online(self):
        r = self.checker().parse_reading(
            {"devices_status": {MAC: device(_dev_info={"online": False}), PLUG: device(229)}}, NOW)
        self.assertIs(r.has_light, False)
        self.assertIs(r.online, False)
        self.assertIs(r.plug.has_light, True)

    def test_no_plug_mac(self):
        r = self.checker(plug_mac=None).parse_reading(
            {"devices_status": {MAC: device(), PLUG: device()}}, NOW)
        self.assertIsNone(r.plug)

    def test_plug_survives_router_check(self):
        checker = self.checker()
        checker.router_host = "203.0.113.1"
        response = FakeResponse(json_data=payload({MAC: device(_dev_info={"online": False}),
                                                   PLUG: device(229)}))
        checker._session = FakeSession(response)
        with mock.patch.object(light_checker, "probe_router", return_value=light_checker.ROUTER_OPEN):
            r = checker.get_reading()
        self.assertIs(r.internet, True)
        self.assertIs(r.plug.has_light, True)


@mock.patch.object(light_checker.time, "sleep")
class FetchTest(unittest.TestCase):
    def test_retries_after_429(self, sleep):
        checker, session = make_checker(FakeResponse(429), FakeResponse(200, payload({MAC: device()})))
        data = checker.fetch_all_status(attempts=3)
        self.assertIn(MAC, data["devices_status"])
        self.assertEqual(session.calls, 2)
        sleep.assert_called_once()

    def test_retries_after_max_req(self, sleep):
        limited = {"isok": False, "errors": {"max_req": "Request limit reached!"}}
        checker, session = make_checker(FakeResponse(200, limited),
                                        FakeResponse(200, payload({MAC: device()})))
        checker.fetch_all_status(attempts=3)
        self.assertEqual(session.calls, 2)

    def test_retries_after_http_500(self, sleep):
        checker, session = make_checker(FakeResponse(500), FakeResponse(200, payload({MAC: device()})))
        checker.fetch_all_status(attempts=3)
        self.assertEqual(session.calls, 2)

    def test_other_api_error_is_not_retried(self, sleep):
        bad = {"isok": False, "errors": {"wrong_auth_key": "bad key"}}
        checker, session = make_checker(FakeResponse(200, bad))
        with self.assertRaises(ShellyApiError):
            checker.fetch_all_status(attempts=3)
        self.assertEqual(session.calls, 1)

    def test_network_error_gives_unknown_reading_not_outage(self, sleep):
        errors = [requests.ConnectionError("boom") for _ in range(3)]
        checker, session = make_checker(*errors)
        r = checker.get_reading(attempts=3)
        self.assertIsNone(r.has_light)
        self.assertIn("boom", r.error)
        self.assertEqual(session.calls, 3)


class CacheTest(unittest.TestCase):
    def test_cached_reading_is_reused(self):
        checker, session = make_checker(FakeResponse(200, payload({MAC: device()})),
                                        FakeResponse(200, payload({MAC: device()})))
        first = checker.get_reading(max_age=30)
        second = checker.get_reading(max_age=30)
        self.assertIs(first, second)
        self.assertEqual(session.calls, 1)
        checker.get_reading(max_age=0)
        self.assertEqual(session.calls, 2)

    def test_unknown_reading_is_not_cached(self):
        bad = {"isok": False, "errors": {"x": "y"}}
        checker, session = make_checker(FakeResponse(200, bad), FakeResponse(200, payload({MAC: device()})))
        self.assertIsNone(checker.get_reading(max_age=30, attempts=1).has_light)
        self.assertTrue(checker.get_reading(max_age=30, attempts=1).has_light)
        self.assertEqual(session.calls, 2)


@mock.patch.object(light_checker.time, "sleep")
@mock.patch.object(light_checker.socket, "create_connection")
class MeasureLatencyTest(unittest.TestCase):
    def test_answers_and_losses(self, connect, sleep):
        # 1-ша — з'єднання, 2-га — відмова (теж відповідь), 3-тя — тайм-аут (втрата)
        connect.side_effect = [mock.MagicMock(), ConnectionRefusedError(), TimeoutError()]
        times = iter([0.0, 0.020, 1.0, 1.035, 2.0])
        with mock.patch.object(light_checker.time, "monotonic", lambda: next(times)):
            latencies, lost = light_checker.measure_router_latency("1.2.3.4", 80, count=3)
        self.assertEqual([round(x) for x in latencies], [20, 35])
        self.assertEqual(lost, 1)
        self.assertEqual(sleep.call_count, 2)  # пауза між спробами

    def test_all_lost(self, connect, sleep):
        connect.side_effect = OSError("unreachable")
        self.assertEqual(light_checker.measure_router_latency("1.2.3.4", 80, count=4), ([], 4))


@mock.patch.object(light_checker.socket, "create_connection")
class ProbeRouterTest(unittest.TestCase):
    def test_connected(self, connect):
        self.assertEqual(light_checker.probe_router("1.2.3.4", 80), light_checker.ROUTER_OPEN)
        connect.assert_called_once_with(("1.2.3.4", 80), timeout=5)

    def test_refused(self, connect):
        connect.side_effect = ConnectionRefusedError()
        self.assertEqual(light_checker.probe_router("1.2.3.4", 80), light_checker.ROUTER_REFUSED)

    def test_timeout_in_all_attempts_means_silent(self, connect):
        connect.side_effect = TimeoutError()
        self.assertEqual(light_checker.probe_router("1.2.3.4", 80, attempts=2),
                         light_checker.ROUTER_SILENT)
        self.assertEqual(connect.call_count, 2)

    def test_second_attempt_succeeds(self, connect):
        connect.side_effect = [OSError("unreachable"), mock.MagicMock()]
        self.assertEqual(light_checker.probe_router("1.2.3.4", 80), light_checker.ROUTER_OPEN)


class RouterCheckTest(unittest.TestCase):
    def offline_checker(self, router_host="home.example"):
        return make_checker(FakeResponse(200, payload({})), router_host=router_host)[0]

    def test_offline_shelly_with_router_online_means_no_light(self):
        for result in (light_checker.ROUTER_OPEN, light_checker.ROUTER_REFUSED):
            with mock.patch.object(light_checker, "probe_router", return_value=result) as probe:
                r = self.offline_checker().get_reading()
            probe.assert_called_once_with("home.example", 8080)
            self.assertIs(r.has_light, False)
            self.assertIs(r.internet, True)

    def test_router_result_is_reused_within_max_age(self):
        checker = self.offline_checker()
        with mock.patch.object(light_checker, "probe_router",
                               return_value=light_checker.ROUTER_REFUSED) as probe:
            checker.check_router()          # незалежна перевірка інтернету в run_check
            r = checker.get_reading()       # Shelly офлайн — бере той самий результат
            self.assertEqual(probe.call_count, 1)
            checker.check_router()          # max_age=0 — завжди нова перевірка
            self.assertEqual(probe.call_count, 2)
        self.assertIs(r.internet, True)

    def test_refused_is_not_trusted_once_open_port_was_seen(self):
        checker = self.offline_checker()
        with mock.patch.object(light_checker, "probe_router",
                               side_effect=[light_checker.ROUTER_OPEN, light_checker.ROUTER_REFUSED]):
            self.assertTrue(checker.check_router()[1])
            # Порт відомий як відкритий, тож відмова — від обладнання провайдера, а не від роутера
            self.assertEqual(checker.check_router(), (light_checker.ROUTER_REFUSED, False))

    def test_offline_shelly_with_router_offline_is_unknown(self):
        checker = self.offline_checker()
        with mock.patch.object(light_checker, "probe_router",
                               side_effect=[light_checker.ROUTER_REFUSED, light_checker.ROUTER_SILENT]):
            checker.check_router()  # під час старту роутер відповів
            checker.check_router()  # свіжа перевірка в run_check: роутер мовчить
            r = checker.get_reading(max_age=30)
        self.assertIsNone(r.has_light)
        self.assertIs(r.internet, False)
        self.assertEqual(r.error, "Немає інтернету в будинку")
        self.assertIsNone(checker._last)  # невідомий стан не кешується

    def test_silence_of_router_that_never_answered_is_not_trusted(self):
        checker = self.offline_checker()
        with mock.patch.object(light_checker, "probe_router", return_value=light_checker.ROUTER_SILENT):
            self.assertEqual(checker.check_router(), (light_checker.ROUTER_SILENT, False))
            r = checker.get_reading()
        self.assertFalse(checker.router_trusted)
        # Працює як без ROUTER_HOST: офлайн-пристрій означає «світла немає» (з 3-хвилинним очікуванням)
        self.assertIs(r.has_light, False)
        self.assertIsNone(r.internet)

    def test_router_log_only_on_change(self):
        checker = self.offline_checker()
        offline = light_checker.Reading(has_light=False, fetched_at=0, online=False)
        with mock.patch.object(light_checker, "probe_router", return_value=light_checker.ROUTER_OPEN), \
                self.assertLogs("light_checker", level="INFO") as logs:
            for _ in range(3):  # відключення триває, перевірки щоп'ятнадцять секунд
                checker._check_router(offline)
            checker.parse_reading(payload({MAC: device()})["data"], 0)  # світло повернулося
            checker._check_router(offline)  # нове відключення — знову в лог
        router_lines = [m for m in logs.output if "роутер відповідає" in m]
        self.assertEqual(len(router_lines), 2, logs.output)

    def test_router_not_probed_when_shelly_online(self):
        checker = make_checker(FakeResponse(200, payload({MAC: device()})), router_host="home.example")[0]
        with mock.patch.object(light_checker, "probe_router") as probe:
            self.assertTrue(checker.get_reading().has_light)
        probe.assert_not_called()

    def test_router_not_probed_when_not_configured(self):
        with mock.patch.object(light_checker, "probe_router") as probe:
            r = self.offline_checker(router_host=None).get_reading()
        probe.assert_not_called()
        self.assertIs(r.has_light, False)
        self.assertIsNone(r.internet)


def light(boot_time=None):
    return Reading(has_light=True, fetched_at=0, online=True, voltage=230, boot_time=boot_time)


def dark():
    return Reading(has_light=False, fetched_at=0, online=True, voltage=20)


def offline():
    return Reading(has_light=False, fetched_at=0, online=False)


def offline_with_internet():
    """Shelly офлайн, а роутер відповідає — світла немає точно."""
    return Reading(has_light=False, fetched_at=0, online=False, internet=True)


UNKNOWN = Reading(has_light=None, fetched_at=0)


class StateTrackerTest(unittest.TestCase):
    def test_first_reading_initialises_without_alert(self):
        t = StateTracker()
        change = t.observe(light(), 100)
        self.assertEqual(change.kind, INITIAL)
        self.assertTrue(change.initial)
        self.assertEqual((t.has_light, t.since), (True, 100))

    def test_unknown_readings_are_ignored(self):
        t = StateTracker()
        self.assertIsNone(t.observe(UNKNOWN, 100))
        self.assertFalse(t.known)

    def test_low_voltage_needs_two_readings(self):
        t = StateTracker(True, 1000)
        self.assertIsNone(t.observe(light(), 1090))
        self.assertIsNone(t.observe(dark(), 1180))
        self.assertTrue(t.pending)
        change = t.observe(dark(), 1200)
        self.assertEqual(change, StateChange(LOST, False, since=1180, noticed_at=1200,
                                             previous_duration=180))
        self.assertFalse(t.offline)
        self.assertEqual((t.has_light, t.since), (False, 1180))

    def test_single_glitch_is_discarded(self):
        t = StateTracker(True, 1000)
        t.observe(dark(), 1100)
        self.assertIsNone(t.observe(light(), 1120))
        self.assertFalse(t.pending)
        self.assertIsNone(t.observe(dark(), 1210))  # лічильник почався заново
        self.assertTrue(t.has_light)

    def test_unknown_between_confirmations_keeps_pending(self):
        t = StateTracker(False, 1000)
        t.observe(light(), 1100)
        self.assertIsNone(t.observe(UNKNOWN, 1120))
        change = t.observe(light(), 1140)
        self.assertEqual((change.kind, change.previous_duration), (RESTORED, 100))

    def test_short_offline_is_not_reported(self):
        t = StateTracker(True, 0)
        for now in range(1000, 1180, 20):  # 160 с офлайн
            self.assertIsNone(t.observe(offline(), now))
        self.assertIsNone(t.observe(light(), 1180))
        self.assertTrue(t.has_light)
        self.assertEqual(t.since, 0)

    def test_offline_for_three_minutes_is_reported(self):
        t = StateTracker(True, 0)
        changes = [t.observe(offline(), now) for now in range(1000, 1200, 20)]
        lost = [c for c in changes if c]
        self.assertEqual(len(lost), 1)
        self.assertEqual((lost[0].kind, lost[0].since, lost[0].noticed_at), (LOST, 1000, 1180))
        self.assertTrue(t.offline)
        self.assertEqual(t.light_since, 0)

    def test_return_without_reboot_means_internet_outage(self):
        t = StateTracker(False, 5000, offline=True, light_since=100)
        self.assertIsNone(t.observe(light(boot_time=50), 6000))
        change = t.observe(light(boot_time=50), 6020)
        self.assertEqual(change.kind, INTERNET)
        self.assertEqual(change.previous_duration, 1000)
        self.assertEqual((t.has_light, t.since, t.offline, t.light_since), (True, 100, False, None))

    def test_return_with_reboot_means_power_outage(self):
        t = StateTracker(False, 5000, offline=True, light_since=100)
        t.observe(light(boot_time=5900), 6000)
        change = t.observe(light(boot_time=5900), 6020)
        self.assertEqual(change.kind, RESTORED)
        self.assertEqual((change.since, change.returned_at, change.previous_duration), (5900, 5900, 900))
        self.assertEqual((t.has_light, t.since, t.offline), (True, 5900, False))

    def test_return_with_unknown_uptime_is_power_return(self):
        t = StateTracker(False, 5000, offline=True, light_since=100)
        t.observe(light(), 6000)
        change = t.observe(light(), 6020)
        self.assertEqual((change.kind, change.since, change.returned_at), (RESTORED, 6000, None))

    def test_voltage_confirms_offline_outage(self):
        t = StateTracker(False, 5000, offline=True, light_since=100)
        t.observe(offline_with_internet(), 5050)
        self.assertTrue(t.offline)
        t.observe(dark(), 5100)  # пристрій на зв'язку, напруги немає — відключення справжнє
        self.assertFalse(t.offline)
        t.observe(light(boot_time=50), 6000)
        self.assertEqual(t.observe(light(boot_time=50), 6020).kind, RESTORED)

    def test_dict_roundtrip(self):
        t = StateTracker(False, 5000, offline=True, light_since=100)
        restored = StateTracker.from_dict(t.to_dict())
        self.assertEqual(restored.to_dict(), t.to_dict())
        self.assertFalse(StateTracker.from_dict(None).known)

    def test_outage_confirmed_by_router_needs_no_three_minutes(self):
        t = StateTracker(True, 0)
        self.assertIsNone(t.observe(offline_with_internet(), 1000))
        change = t.observe(offline_with_internet(), 1020)
        self.assertEqual((change.kind, change.since, change.noticed_at), (LOST, 1000, 1020))
        # Відключення визначене за зникненням пристрою: на поверненні перевіримо uptime
        self.assertTrue(t.offline)
        self.assertEqual(t.light_since, 0)

    def test_router_answer_does_not_rule_out_internet_outage(self):
        t = StateTracker(False, 5000, offline=True, light_since=100)
        t.observe(offline_with_internet(), 5100)
        self.assertTrue(t.offline)

    def test_router_confirmed_outage_without_reboot_is_internet(self):
        # Провайдер заблокував інтернет (несплата), а роутер з інтернету відповідав
        t = StateTracker(True, 100)
        t.observe(offline_with_internet(), 5000)
        self.assertEqual(t.observe(offline_with_internet(), 5020).kind, LOST)
        t.observe(light(boot_time=50), 5200)
        change = t.observe(light(boot_time=50), 5220)
        self.assertEqual((change.kind, change.since, change.previous_duration), (INTERNET, 100, 200))
        self.assertEqual((t.has_light, t.since, t.offline, t.light_since), (True, 100, False, None))

    def test_router_confirmed_outage_with_reboot_is_power_outage(self):
        t = StateTracker(True, 100)
        t.observe(offline_with_internet(), 5000)
        t.observe(offline_with_internet(), 5020)
        t.observe(light(boot_time=5900), 6000)
        change = t.observe(light(boot_time=5900), 6020)
        self.assertEqual((change.kind, change.since, change.returned_at, change.previous_duration),
                         (RESTORED, 5900, 5900, 900))

    def test_return_after_certain_outage_uses_boot_time(self):
        t = StateTracker(False, 5000)
        t.observe(light(boot_time=5900), 6000)
        change = t.observe(light(boot_time=5900), 6020)
        self.assertEqual((change.kind, change.returned_at, change.previous_duration),
                         (RESTORED, 5900, 900))

    def test_certain_outage_is_never_reported_as_internet(self):
        t = StateTracker(False, 5000)  # offline=False: відключення підтверджене напругою
        t.observe(light(boot_time=50), 6000)
        change = t.observe(light(boot_time=50), 6020)
        self.assertEqual((change.kind, change.returned_at), (RESTORED, None))

    def test_single_confirmation_mode(self):
        t = StateTracker(True, 0, confirmations=1)
        self.assertEqual(t.observe(dark(), 50).since, 50)


class FormattingTest(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(format_duration(5), "5 сек")
        self.assertEqual(format_duration(125), "2 хв 5 сек")
        self.assertEqual(format_duration(3 * 3600 + 120), "3 год 2 хв")
        self.assertEqual(format_duration(2 * 86400 + 3600), "2 дн 1 год")
        self.assertEqual(format_duration(-10), "0 сек")

    def test_format_moment(self):
        tz = ZoneInfo(light_checker.TIMEZONE)
        now = int(datetime(2026, 11, 6, 12, 0, tzinfo=tz).timestamp())
        self.assertEqual(format_moment(now - 3600, now), "сьогодні о 11:00")
        self.assertEqual(format_moment(now - 86400, now), "вчора о 12:00")
        self.assertEqual(format_moment(now - 3 * 86400, now), "03.11 о 12:00")

    def test_status_light_confirmed(self):
        r = Reading(has_light=True, fetched_at=NOW, voltage=230.46, frequency=50.0)
        text = format_status_message(r, StateTracker(True, NOW - 7200), NOW)
        self.assertIn("✅ СВІТЛО Є", text)
        self.assertIn("230.5 В", text)
        self.assertIn("Світло є вже: 2 год 0 хв", text)
        self.assertIn("(щойно)", text)

    def test_status_no_duration_when_reading_differs_from_confirmed(self):
        r = Reading(has_light=False, fetched_at=NOW, online=False)
        text = format_status_message(r, StateTracker(True, NOW - 7200), NOW)
        self.assertIn("❌ СВІТЛА НЕМАЄ", text)
        self.assertNotIn("Час відключення", text)

    def test_status_outage_duration(self):
        r = Reading(has_light=False, fetched_at=NOW, online=True, voltage=12)
        text = format_status_message(r, StateTracker(False, NOW - 600), NOW)
        self.assertIn("Час відключення: 10 хв 0 сек", text)

    def test_status_unknown(self):
        r = Reading(has_light=None, fetched_at=NOW, error="boom")
        text = format_status_message(r, StateTracker(False, NOW - 600), NOW, detailed=True)
        self.assertIn("Не вдалося отримати дані від датчика світла", text)
        self.assertIn("Останній відомий стан: світла немає", text)
        self.assertNotIn("boom", text)
        self.assertNotIn("Shelly", text)

    def test_status_offline_with_internet(self):
        r = Reading(has_light=False, fetched_at=NOW, online=False, internet=True)
        text = format_status_message(r, StateTracker(False, NOW - 600), NOW, detailed=True)
        self.assertTrue(text.startswith("❌ СВІТЛА НЕМАЄ\n"))
        self.assertNotIn("ймовірно", text)
        self.assertIn("інтернет у будинку працює", text)
        self.assertIn("Час відключення: 10 хв 0 сек", text)

    def test_status_no_internet_at_home(self):
        r = Reading(has_light=None, fetched_at=NOW, online=False, internet=False,
                    error="Немає інтернету в будинку")
        text = format_status_message(r, StateTracker(True, NOW - 600), NOW, detailed=True)
        self.assertIn("У будинку зараз немає інтернету", text)
        self.assertIn("Останній відомий стан: світло є", text)

    def test_status_offline(self):
        r = Reading(has_light=False, fetched_at=NOW, online=False)
        text = format_status_message(r, StateTracker(False, NOW - 600, offline=True), NOW,
                                     detailed=True)
        self.assertIn("СВІТЛА НЕМАЄ (ймовірно)", text)
        self.assertIn("Пристрій не на зв'язку", text)
        self.assertIn("Не на зв'язку: 10 хв 0 сек", text)

    # Звичайним користувачам — лише світло, напруга й тривалість, без внутрішньої будови

    SIMPLE_FORBIDDEN = ("інтернет", "пристрій", "датчик", "роутер", "зв'язку")

    def assert_simple(self, text):
        for word in self.SIMPLE_FORBIDDEN:
            self.assertNotIn(word, text.lower())

    def test_simple_status_unknown(self):
        for r in (Reading(has_light=None, fetched_at=NOW, error="boom"),
                  Reading(has_light=None, fetched_at=NOW, online=False, internet=False)):
            text = format_status_message(r, StateTracker(True, NOW - 600), NOW)
            self.assertTrue(text.startswith("⚠️ Зараз не вдається перевірити світло. Спробуйте пізніше."))
            self.assertIn("Останній відомий стан: світло є", text)
            self.assert_simple(text)

    def test_simple_status_offline(self):
        with_internet = Reading(has_light=False, fetched_at=NOW, online=False, internet=True)
        text = format_status_message(with_internet, StateTracker(False, NOW - 600), NOW)
        self.assertTrue(text.startswith("❌ СВІТЛА НЕМАЄ\n"))
        self.assertIn("⏱️ Час відключення: 10 хв 0 сек", text)
        self.assert_simple(text)

        unknown_cause = Reading(has_light=False, fetched_at=NOW, online=False)
        text = format_status_message(unknown_cause, StateTracker(False, NOW - 600, offline=True), NOW)
        self.assertTrue(text.startswith("❌ СВІТЛА НЕМАЄ (ймовірно)\n"))
        self.assertIn("⏱️ Час відключення: 10 хв 0 сек", text)
        self.assert_simple(text)

    def test_simple_status_with_light_and_low_voltage(self):
        light = Reading(has_light=True, fetched_at=NOW, voltage=230.0, frequency=50.0, online=True,
                        device_time=NOW - 3600)
        text = format_status_message(light, StateTracker(True, NOW - 600), NOW)
        self.assertIn("🔌 Напруга: 230.0 В", text)
        self.assertIn("🕒 Перевірено: ", text)
        self.assertIn("(щойно)", text)  # час перевірки, а не останнього оновлення пристрою
        self.assert_simple(text)
        low = Reading(has_light=False, fetched_at=NOW, voltage=12.0, online=True)
        text = format_status_message(low, StateTracker(False, NOW - 600), NOW)
        self.assertIn("🔌 Напруга: 12.0 В", text)
        self.assert_simple(text)

    def test_alerts(self):
        self.assertEqual(format_alert(StateChange(LOST, False, NOW, NOW, 100)), "🔴 СВІТЛО ПРОПАЛО!")
        self.assertEqual(format_alert(StateChange(RESTORED, True, NOW, NOW, 3700)),
                         "🟢 СВІТЛО ПОВЕРНУЛОСЬ!\n\n⏱️ Час відключення: 1 год 1 хв")
        self.assertEqual(format_alert(StateChange(RESTORED, True, NOW, NOW)), "🟢 СВІТЛО ПОВЕРНУЛОСЬ!")
        self.assertEqual(format_alert(StateChange(INTERNET, True, 0, NOW, 600), detailed=True),
                         "ℹ️ Світло не зникало — у будинку пропадав інтернет (10 хв 0 сек).\n"
                         "Попереднє сповіщення про відключення було помилковим.")
        # Звичайним користувачам — без згадки про інтернет
        self.assertEqual(format_alert(StateChange(INTERNET, True, 0, NOW, 600)),
                         "ℹ️ Світло не зникало.\n"
                         "Попереднє сповіщення про відключення було помилковим.")
        for kind in (LOST, RESTORED):
            change = StateChange(kind, kind == RESTORED, NOW, NOW, 100)
            self.assertEqual(format_alert(change), format_alert(change, detailed=True))

    def test_restored_alert_mentions_late_internet(self):
        tz = ZoneInfo(light_checker.TIMEZONE)
        returned = int(datetime(2026, 11, 6, 14, 5, tzinfo=tz).timestamp())
        late = StateChange(RESTORED, True, returned, returned + 1800, 3600, returned_at=returned)
        self.assertIn("💡 Світло з'явилося сьогодні о 14:05, інтернет у будинку — пізніше.",
                      format_alert(late, detailed=True))
        simple = format_alert(late)
        self.assertIn("💡 Світло з'явилося сьогодні о 14:05.", simple)
        self.assertNotIn("інтернет", simple)
        soon = StateChange(RESTORED, True, returned, returned + 120, 3600, returned_at=returned)
        self.assertNotIn("💡", format_alert(soon))
        self.assertNotIn("💡", format_alert(soon, detailed=True))


if __name__ == "__main__":
    unittest.main()
