import contextlib
import io
import json
import sys
from unittest.mock import patch

from helpers import CrossfeedCase, load_crossfeed, run_crossfeed


SPAWN = {"type": "spawn", "session": "session", "origin": "workflow", "outcome": "refused",
         "run_id": "wf_one", "agent_index": 2, "model": None}
BREAKER = {"type": "breaker", "session": "session", "task_id": "task", "run_id": "wf_one",
           "outcome": "denied", "reason": "permission rule"}
DECISION = {"type": "decision", "eligible": True, "handed_off": False}
NUDGE = {"type": "nudge", "session": "s", "kind": "stretch", "calls": 12, "reasons": ["limit"]}


class RecordTests(CrossfeedCase):
    def test_052_hook_record_byte_limits(self):
        # Match JSON.stringify({type, ...payload}) in the hook, including UTF-8.
        def wire(row):
            return json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()

        for kind, field, size, written in [
            ("decision", "description", 16384, 1), ("decision", "description", 16385, 0),
            ("nudge", "session", 16384, 1), ("nudge", "session", 16385, 0),
            ("spawn", "model", 16454, 1), ("breaker", "reason", 16454, 1),
        ]:
            with self.subTest(kind=kind, size=size):
                row = dict({"decision": DECISION, "nudge": NUDGE, "spawn": SPAWN, "breaker": BREAKER}[kind])
                if kind in ("decision", "nudge"):
                    del row["type"]  # These two commands originally received untyped JSON.
                row[field] = "检"
                row[field] += "x" * (size - len(wire(row)))
                self.assertEqual(len(wire(row)), size)
                saved = self.record(wire({"type": kind, **row}), written, 1 - written)
                if written:
                    self.assertEqual(saved[-1][field], row[field])

    def record(self, payload, written, skipped):
        result = run_crossfeed(["record"], stdin=payload, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"written": written, "skipped": skipped})
        return load_crossfeed().read_ledger()

    def test_json_lines_accept_each_type_and_preserve_order(self):
        unconfirmed = dict(SPAWN, outcome="unconfirmed")
        expected = [SPAWN, BREAKER, DECISION, NUDGE, unconfirmed]
        data = [dict(SPAWN, v=99, ts="forged", extra="ignored"), BREAKER, DECISION, NUDGE, unconfirmed]
        payload = "\n".join(map(json.dumps, data)).encode()
        records = self.record(payload, len(expected), 0)
        self.assertEqual(len(records), len(expected))
        for record, row in zip(records, expected):
            self.assertEqual(record.pop("v"), 1)
            self.assertTrue(record.pop("ts").endswith("Z"))
            self.assertEqual(record, row)

    def test_skips_bad_json_encoding_and_fields_and_keeps_valid_lines(self):
        invalid = [
            b"bad JSON", b"\xff", b"[]", b"", b'{"type":"decision"}',
            json.dumps(dict(SPAWN, origin="unknown")).encode(),
            json.dumps(dict(SPAWN, agent_index=True)).encode(),
            json.dumps(dict(BREAKER, task_id="")).encode(),
            json.dumps(dict(BREAKER, reason="\ud800")).encode(),
            json.dumps(dict(NUDGE, kind="invalid")).encode(),
            b'{"type":"nudge","extra":NaN}',
        ]
        valid = json.dumps(NUDGE).encode()
        records = self.record(b"\n".join([valid, *invalid, valid]), 2, len(invalid))
        self.assertEqual([record["type"] for record in records], ["nudge", "nudge"])

    def test_oversized_line_is_skipped_once_and_next_record_is_written(self):
        row = json.dumps(DECISION).encode()
        records = self.record(row.ljust(50000) + b"\n" + row.ljust(16384) + b"\r\n", 1, 1)
        self.assertEqual([record["type"] for record in records], ["decision"])

    def test_empty_input_is_success_and_writes_no_ledger(self):
        self.assertEqual(self.record(b"", 0, 0), [])
        self.assertFalse((self.home / "ledger.jsonl").exists())

    def test_crlf_and_a_leading_utf8_bom(self):
        payload = ("\ufeff" + json.dumps(SPAWN) + "\r\n" + json.dumps(NUDGE) + "\r\n").encode()
        self.assertEqual([row["type"] for row in self.record(payload, 2, 0)], ["spawn", "nudge"])

    def test_bounded_read_before_decode(self):
        cf = load_crossfeed()

        class BoundedInput(io.BytesIO):
            def readline(self, size=-1):
                if not 0 < size <= 17000:
                    raise AssertionError("expected a bounded read")
                return super().readline(size)

            def __iter__(self):
                raise AssertionError("unbounded line iteration")

        for kind in ("decision", "nudge"):
            for row in ({"type": kind, "extra": "x" * 100000},
                        {"extra": {"type": "spawn", "value": "x" * 100000}, "type": kind}):
                payload = json.dumps(row).encode() + b"\n"
                output = io.StringIO()
                with patch.object(sys, "stdin", io.TextIOWrapper(BoundedInput(payload))), \
                        patch.object(cf.json, "loads", side_effect=AssertionError("decoded oversized row")), \
                        contextlib.redirect_stdout(output):
                    self.assertEqual(cf.main(["record"]), 0)
                self.assertEqual(json.loads(output.getvalue()), {"written": 0, "skipped": 1})
        for row in (SPAWN, BREAKER):
            payload = {"extra": "x" * 100000, **row}
            self.assertEqual(self.record(json.dumps(payload).encode(), 1, 0)[-1]["type"], row["type"])
