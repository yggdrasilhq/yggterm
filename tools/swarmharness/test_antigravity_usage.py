import json
import unittest

from .antigravity_usage import MAX_PAYLOAD_BYTES, parse_headless_usage


def _zero_usage() -> dict[str, int]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "cache_read_tokens": 0,
        "total_tokens": 0,
    }


def _make_payload(groups=None, **overrides) -> bytes:
    doc = {
        "conversation_id": "",
        "status": "SUCCESS",
        "response": "",
        "duration_seconds": 0.25,
        "num_turns": 0,
        "usage": _zero_usage(),
        "command": {
            "name": "usage",
            "data": {"groups": groups if groups is not None else []},
        },
    }
    doc.update(overrides)
    return json.dumps(doc).encode("utf-8")


class TestAntigravityUsage(unittest.TestCase):
    def test_valid_real_command_and_closed_result(self) -> None:
        groups = [
            {
                "buckets": [
                    {
                        "id": "gemini-5h",
                        "name": "Gemini 5h",
                        "window": "5h",
                        "remaining_fraction": 0.75,
                        "reset_time": "2026-11-29T12:00:00Z",
                    },
                    {
                        "id": "paid-extra",
                        "name": "Extra",
                        "window": "1m",
                        "remaining_fraction": 0.5,
                        "reset_time": "2026-12-01T00:00:00Z",
                    },
                ]
            },
            {
                "buckets": [
                    {
                        "id": "3p-weekly",
                        "name": "3P Weekly",
                        "remaining_fraction": 1,
                        "reset_time": "2026-12-06T00:00:00+00:00",
                    }
                ]
            },
        ]
        for conv_id in ("", None):
            out = parse_headless_usage(_make_payload(groups, conversation_id=conv_id))
            self.assertEqual(set(out.keys()), {"source", "freshness", "buckets"})
            self.assertEqual(out["source"], "antigravity_headless_usage")
            self.assertEqual(out["freshness"], "unverified")
            self.assertNotIn("observed_at", out)
            self.assertEqual(set(out["buckets"].keys()), {"gemini-5h", "3p-weekly"})
            self.assertEqual(
                out["buckets"]["gemini-5h"],
                {"remaining_fraction": 0.75, "reset_time": "2026-11-29T12:00:00Z"},
            )
            self.assertEqual(
                out["buckets"]["3p-weekly"],
                {
                    "remaining_fraction": 1.0,
                    "reset_time": "2026-12-06T00:00:00+00:00",
                },
            )

    def test_strict_zero_and_command_identity(self) -> None:
        bad_cases = [
            {"num_turns": 1},
            {"num_turns": False},
            {"num_turns": 0.0},
            {"status": "FAILED"},
            {"conversation_id": "conv-123"},
            {"usage": {**_zero_usage(), "total_tokens": False}},
            {"usage": {**_zero_usage(), "input_tokens": 0.0}},
            {"usage": {"input_tokens": 0}},
            {"command": {"name": "status", "data": {"groups": []}}},
        ]
        for case in bad_cases:
            with self.assertRaises(ValueError):
                parse_headless_usage(_make_payload(**case))

    def test_duplicate_keys_and_duplicate_known_buckets(self) -> None:
        dup_root = (
            b'{"conversation_id":"","status":"SUCCESS","status":"SUCCESS",'
            b'"num_turns":0,"usage":{"input_tokens":0,"output_tokens":0,'
            b'"thinking_tokens":0,"cache_read_tokens":0,"total_tokens":0},'
            b'"command":{"name":"usage","data":{"groups":[]}}}'
        )
        with self.assertRaises(ValueError):
            parse_headless_usage(dup_root)

        dup_nested = _make_payload().replace(
            b'"total_tokens": 0', b'"total_tokens": 0, "total_tokens": 0'
        )
        with self.assertRaises(ValueError):
            parse_headless_usage(dup_nested)

        dup_bucket = _make_payload(
            groups=[
                {
                    "buckets": [
                        {
                            "id": "gemini-5h",
                            "remaining_fraction": 0.5,
                            "reset_time": "2026-11-29T12:00:00Z",
                        },
                        {
                            "id": "gemini-5h",
                            "remaining_fraction": 0.6,
                            "reset_time": "2026-11-29T13:00:00Z",
                        },
                    ]
                }
            ]
        )
        with self.assertRaises(ValueError):
            parse_headless_usage(dup_bucket)

    def test_unknown_malformed_disabled_and_bounds(self) -> None:
        groups = [
            {
                "buckets": [
                    {
                        "id": "gemini-5h",
                        "disabled": True,
                        "remaining_fraction": 0.9,
                        "reset_time": "2026-11-29T12:00:00Z",
                    },
                    {
                        "id": "gemini-weekly",
                        "remaining_fraction": True,
                        "reset_time": "2026-11-29T12:00:00Z",
                    },
                    {
                        "id": "3p-5h",
                        "remaining_fraction": 1.2,
                        "reset_time": "2026-11-29T12:00:00Z",
                    },
                    {
                        "id": "3p-weekly",
                        "remaining_fraction": 0.4,
                        "reset_time": "2026-11-29T12:00:00+05:30",
                    },
                ]
            }
        ]
        out = parse_headless_usage(_make_payload(groups))
        self.assertEqual(out["buckets"], {})

        with self.assertRaises(ValueError):
            parse_headless_usage(b" " * (MAX_PAYLOAD_BYTES + 1))
        with self.assertRaises(ValueError):
            parse_headless_usage(b"\xff\xfe")

    def test_conflicting_units_and_huge_fraction_are_unknown(self) -> None:
        buckets = [
            {"id": "gemini-5h", "remaining_fraction": 0.8,
             "remaining_amount": 99, "reset_time": "2026-11-29T12:00:00Z"},
            {"id": "gemini-weekly", "remaining_fraction": 10 ** 400,
             "reset_time": "2026-11-29T12:00:00Z"},
        ]
        self.assertEqual(parse_headless_usage(_make_payload([{"buckets": buckets}]))["buckets"], {})

    def test_json_errors_omit_input_identifiers(self) -> None:
        with self.assertRaises(ValueError) as error:
            parse_headless_usage(b'{"private@example.com":1,"private@example.com":2}')
        self.assertNotIn("private@example.com", str(error.exception))

    def test_native_table_required_when_response_is_nonempty(self) -> None:
        groups = [{"name": "Example Models", "buckets": [{
            "id": "gemini-5h", "name": "Five Hour Limit Remaining",
            "remaining_fraction": .8, "reset_time": "2026-11-29T12:00:00Z",
        }]}]
        table = "Example Models\tFive Hour Limit Remaining\t80%\t2026-11-29T12:00:00Z"
        view = parse_headless_usage(_make_payload(groups, response=table))
        self.assertEqual(view["buckets"]["gemini-5h"]["remaining_fraction"], .8)
        for wrong in ("unstructured response", table + "\nextra text",
                      table.replace("80%", "20%"), table.replace("2026-11-29T12:00:00Z", "2026-11-30T12:00:00Z")):
            with self.assertRaises(ValueError):
                parse_headless_usage(_make_payload(groups, response=wrong))

    def test_json_fractions_cannot_round_to_a_fabricated_endpoint(self) -> None:
        groups = [{"buckets": [{
            "id": "gemini-5h", "remaining_fraction": 0.1251,
            "reset_time": "2026-11-29T12:00:00Z",
        }]}]
        template = _make_payload(groups)
        for number in (b"1.00000000000000001", b"0.99999999999999999", b"1e-1000"):
            self.assertEqual(
                parse_headless_usage(template.replace(b"0.1251", number))["buckets"], {},
            )

    def test_rounded_away_bucket_still_requires_consistent_table(self) -> None:
        reset = "2026-11-29T12:00:00Z"
        groups = [{"name": "Example Models", "buckets": [
            {"id": "gemini-5h", "name": "Short", "remaining_fraction": .1251, "reset_time": reset},
            {"id": "gemini-weekly", "name": "Weekly", "remaining_fraction": .75, "reset_time": reset},
        ]}]
        rendered = f"Example Models\tShort\t25%\t{reset}\nExample Models\tWeekly\t75%\t{reset}"
        raw = _make_payload(groups, response=rendered).replace(b"0.1251", b"0.99999999999999999")
        with self.assertRaises(ValueError):
            parse_headless_usage(raw)

    def test_privacy_no_leaked_fields(self) -> None:
        raw = _make_payload(
            extra_note="SECRET_RESPONSE_TEXT",
            account="user@example.com",
            transcript="SECRET_TRANSCRIPT",
            credentials="SECRET_TOKEN",
            groups=[
                {
                    "buckets": [
                        {
                            "id": "gemini-5h",
                            "name": "SECRET_LABEL",
                            "description": "SECRET_DESC",
                            "remaining_fraction": 0.5,
                            "reset_time": "2026-11-29T12:00:00Z",
                        }
                    ]
                }
            ],
        )
        serialized = json.dumps(parse_headless_usage(raw))
        for secret in ("SECRET_", "user@example.com", "account", "transcript", "credentials"):
            self.assertNotIn(secret, serialized)
