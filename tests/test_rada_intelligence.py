import unittest

from rada_intelligence.events import (
    build_bill_registration_event,
    event_digest,
    extract_plenary_events,
)
from rada_intelligence.state import (
    apply_observations,
    mark_notification_delivered,
)
from rada_intelligence.open_data import OpenDataClient


class PlenaryNormalizationTests(unittest.TestCase):
    def test_extracts_question_and_event(self):
        sample = {
            "date_agenda": "21.12.2026",
            "question": [
                {
                    "id_question": 202612211,
                    "date_question": "21.12.2026 10:00:00",
                    "event_question": [
                        {
                            "date_event": "21.12.2026 10:05:00",
                            "name_event": "Голова Верховної Ради України",
                            "type_event": 8,
                            "result_event": [
                                {
                                    "for": "250",
                                    "against": "10",
                                    "abstain": "5",
                                    "voting_result": "Рішення прийнято",
                                    "result_by_name": [{"id_mp": "1"}],
                                }
                            ],
                        }
                    ],
                }
            ],
        }

        events = extract_plenary_events(
            sample,
            "https://data.rada.gov.ua/ogd/zal/example.json",
        )

        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["kind"], "plenary_event")
        self.assertEqual(event["question_id"], "202612211")
        self.assertEqual(event["results"][0]["for"], "250")
        self.assertEqual(event["results"][0]["result_by_name_count"], "1")
        self.assertIn("result_by_name_hash", event["results"][0])
        self.assertTrue(event["source_url"].endswith("example.json"))

    def test_event_digest_is_stable(self):
        event = {
            "event_id": "test:1",
            "kind": "plenary_event",
            "title": "Test",
            "payload": {"b": 2, "a": 1},
        }
        reversed_event = {
            "payload": {"a": 1, "b": 2},
            "title": "Test",
            "kind": "plenary_event",
            "event_id": "test:1",
        }
        self.assertEqual(event_digest(event), event_digest(reversed_event))


class RegistrationNormalizationTests(unittest.TestCase):
    def test_law_and_other_documents_are_distinguished(self):
        bill = build_bill_registration_event(
            {"number": "12345", "card_url": "https://itd.rada.gov.ua/card"},
            {
                "number": "12345",
                "title": "Проєкт Закону про тест",
                "date": "21.12.2026",
            },
        )
        other = build_bill_registration_event(
            {"number": "12346", "card_url": "https://itd.rada.gov.ua/card2"},
            {
                "number": "12346",
                "title": "Проєкт Постанови про тест",
                "date": "21.12.2026",
            },
        )
        self.assertEqual(bill["kind"], "bill_registration")
        self.assertEqual(other["kind"], "document_registration")


class ChangeDetectionTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "records": {},
            "pending_notifications": [],
            "recent_changes": [],
        }
        self.event = {
            "event_id": "zpr:1",
            "kind": "bill_registration",
            "title": "Проєкт Закону",
            "number": "12345",
            "payload": {"number": "12345"},
            "source_url": "https://itd.rada.gov.ua/example",
        }

    def test_baseline_does_not_queue_notifications(self):
        new_count, changed_count = apply_observations(
            self.state,
            [self.event],
            emit_notifications=False,
        )
        self.assertEqual((new_count, changed_count), (1, 0))
        self.assertEqual(self.state["pending_notifications"], [])

    def test_unchanged_record_does_not_mutate_state(self):
        apply_observations(self.state, [self.event], emit_notifications=False)
        before = self.state["records"]["zpr:1"].copy()
        new_count, changed_count = apply_observations(
            self.state,
            [self.event],
            emit_notifications=True,
        )
        self.assertEqual((new_count, changed_count), (0, 0))
        self.assertEqual(self.state["records"]["zpr:1"], before)
        self.assertEqual(self.state["pending_notifications"], [])

    def test_new_and_changed_records_are_queued_once(self):
        apply_observations(self.state, [self.event], emit_notifications=False)
        updated = dict(self.event, title="Оновлена назва")
        new_count, changed_count = apply_observations(
            self.state,
            [updated],
            emit_notifications=True,
        )
        self.assertEqual((new_count, changed_count), (0, 1))
        self.assertEqual(len(self.state["pending_notifications"]), 1)

        apply_observations(self.state, [updated], emit_notifications=True)
        self.assertEqual(len(self.state["pending_notifications"]), 1)

        notification_id = self.state["pending_notifications"][0]["notification_id"]
        mark_notification_delivered(self.state, notification_id)
        self.assertEqual(self.state["pending_notifications"], [])

    def test_new_record_after_baseline_is_queued(self):
        new_count, changed_count = apply_observations(
            self.state,
            [self.event],
            emit_notifications=True,
        )
        self.assertEqual((new_count, changed_count), (1, 0))
        self.assertEqual(len(self.state["pending_notifications"]), 1)


class OpenDataUrlTests(unittest.TestCase):
    def test_builds_daily_chronology_url_from_metadata_template(self):
        from datetime import date

        metadata = {
            "item": [
                {
                    "type": "data",
                    "id": "chron_ppz-skl9",
                    "name": "chron",
                    "path": "/ogd/zal/ppz/skl9/",
                    "paramname": "json/[#DD#][#MM#][#YYYY#]",
                }
            ]
        }
        client = OpenDataClient()
        url = client.chronology_file_url(metadata, date(2026, 12, 21))
        self.assertEqual(
            url,
            "https://data.rada.gov.ua/ogd/zal/ppz/skl9/json/21122026.json",
        )
        client.close()


if __name__ == "__main__":
    unittest.main()
