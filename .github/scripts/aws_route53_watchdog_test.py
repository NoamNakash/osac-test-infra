"""Unit tests for scripts/aws-route53-watchdog.py: which records the watchdog may delete."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/aws-route53-watchdog.py"
spec = importlib.util.spec_from_file_location("aws_route53_watchdog", SCRIPT)
watchdog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watchdog)

ZONE = "ci.example.com"


def record(name: str, kind: str = "A") -> dict:
    return {"Name": f"{name}.{ZONE}.", "Type": kind, "TTL": 300, "ResourceRecords": [{"Value": "198.51.100.2"}]}


OLD = [record("api.ocp-sno.ci-100-vmaas"), record("\\052.apps.ocp-sno.ci-100-bmaas"), record("api.ocp-sno.ci-90")]
KEPT = [
    record("api.ocp-sno.jsmith"),
    record("api.ocp-sno.ci-jsmith"),
    record("autopilot-test"),
    record("api.e2e-ci-100"),
    record("api.ocp-sno.ci-100-vmaas", "TXT"),
    record("api.ocp-sno.ci-201-vmaas"),
    record("api.ocp-sno.ci-150-vmaas"),
    {"Name": f"{ZONE}.", "Type": "NS", "TTL": 300, "ResourceRecords": []},
    {"Name": f"api.ci-100.other-{ZONE}.", "Type": "A", "TTL": 300, "ResourceRecords": []},
]


class WatchdogTest(unittest.TestCase):
    def test_only_records_of_old_finished_labs(self) -> None:
        self.assertEqual(watchdog.leftovers(OLD + KEPT, ZONE, 200, {150}), OLD)

    def test_the_shape_hides_ids(self) -> None:
        self.assertEqual(watchdog.shape(f"api.order-q7wbb.{ZONE}.", ZONE), "api.order-#")
        self.assertEqual(watchdog.shape(f"api.e2e-ci-100.{ZONE}.", ZONE), "api.#-ci-#")

    def run_main(self, *extra: str) -> list[tuple[str, ...]]:
        calls = []

        def call(*command: str) -> str:
            calls.append(command)
            if "list-hosted-zones-by-name" in command:
                return json.dumps({"HostedZones": [{"Id": "Z1", "Name": f"{ZONE}."}]})
            if "list-resource-record-sets" in command:
                return json.dumps({"ResourceRecordSets": OLD + KEPT})
            if command[0] == "gh":
                return "200" if "created=" in command[2] else "150\n"
            return ""

        with (
            mock.patch.object(watchdog, "call", call),
            mock.patch.object(sys, "argv", ["watchdog", "--zone", ZONE, "--repo", "o/r", *extra]),
        ):
            watchdog.main()
        return [command for command in calls if "change-resource-record-sets" in command]

    def test_a_dry_run_changes_nothing(self) -> None:
        self.assertEqual(self.run_main(), [])

    def test_the_public_log_has_no_record_names(self) -> None:
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.run_main()
            self.run_main("--apply")
        self.assertNotIn(ZONE, log.getvalue())
        self.assertNotIn("ci-100", log.getvalue())

    def test_a_failed_command_names_no_record(self) -> None:
        script = f"echo 'An error occurred (InvalidChangeBatch): api.ci-100.{ZONE} not found' >&2; exit 254"
        with self.assertRaises(SystemExit) as failure:
            watchdog.call("sh", "-e", "-u", "-c", script)
        self.assertEqual(str(failure.exception), "sh -e -u failed: (InvalidChangeBatch)")

    def test_apply_deletes_in_batches(self) -> None:
        with mock.patch.object(watchdog, "BATCH", 2):
            batches = [json.loads(command[-1])["Changes"] for command in self.run_main("--apply")]
        self.assertEqual([len(batch) for batch in batches], [2, 1])
        self.assertEqual([change["ResourceRecordSet"] for batch in batches for change in batch], OLD)
        self.assertEqual({change["Action"] for batch in batches for change in batch}, {"DELETE"})

    def test_a_similar_zone_is_not_used(self) -> None:
        zones = json.dumps({"HostedZones": [{"Id": "Z2", "Name": "ci.example.community."}]})
        with (
            mock.patch.object(watchdog, "call", lambda *_: zones),
            mock.patch.object(sys, "argv", ["watchdog", "--zone", ZONE, "--repo", "o/r", "--apply"]),
            self.assertRaises(SystemExit),
        ):
            watchdog.main()


if __name__ == "__main__":
    unittest.main(verbosity=2)
