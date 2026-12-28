#!/usr/bin/env python3
"""Delete the DNS records that finished CI labs left in the shared Route 53 zone.

Each Netris lab adds records under ci-<run id>[-<suite>].<zone> and removes them at the end of its job. A job that
is killed leaves them, and a full zone (10,000 records) stops every new lab. Only names of that form are touched,
only when the run is older than a day and not running again. A dry run unless --apply is given.

CaaS clusters named directly under the zone (order-<random>.<zone>) have no run id, and Route 53 keeps no creation
time. The first run that sees such a record writes the hour into its TTL, and a run at least 12 hours later deletes it.
Publishing the record again resets the TTL, so the wait starts over.

Needs the aws CLI with the zone's credentials, and the gh CLI.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta

UNFINISHED = ("queued", "in_progress", "waiting", "pending", "requested")
BATCH = 300
CLUSTER_RECORD = r"(?:api|api-int|\\052\.apps)\.order-[a-z0-9]{5}"
CLUSTER_HOURS = 12  # longer than any job that creates clusters
SEEN = 2000  # TTLs from 2000 to 2999 hold the hour a record was first seen, modulo 1000; OSAC writes 1800 or less


def call(*command: str) -> str:
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode:
        # The arguments and AWS's message can hold record names, and the log is public.
        reason = re.search(r"\((\w+)\)|HTTP \d+", result.stderr)
        raise SystemExit(f"{' '.join(command[:3])} failed: {reason[0] if reason else f'exit code {result.returncode}'}")
    return result.stdout


def lab_run_id(name: str, zone: str) -> int | None:
    """The run id in a CI lab's record name, or None for every other record."""
    match = re.fullmatch(rf"(?:.+\.)?ci-(\d+)(?:-[a-z]+)?\.{re.escape(zone)}\.?", name)
    return int(match[1]) if match else None


def leftovers(records: list[dict], zone: str, newest: int, unfinished: set[int]) -> list[dict]:
    """The A records of CI labs whose run is not newer than `newest` and not in `unfinished`."""
    found = []
    for record in records:
        run_id = lab_run_id(record["Name"], zone)
        if record["Type"] == "A" and run_id is not None and run_id <= newest and run_id not in unfinished:
            found.append(record)
    return found


def cluster_leftovers(records: list[dict], zone: str, hour: int) -> tuple[list[dict], list[dict]]:
    """The records of clusters without a run id: those seen long enough ago to delete, and those seen first now."""
    old, new = [], []
    for record in records:
        if record["Type"] != "A" or not re.fullmatch(rf"{CLUSTER_RECORD}\.{re.escape(zone)}\.", record["Name"]):
            continue
        if not SEEN <= record.get("TTL", 0) < SEEN + 1000:
            new.append(record)
        elif (hour - (record["TTL"] - SEEN)) % 1000 > CLUSTER_HOURS:  # both hours are rounded down
            old.append(record)
    return old, new


def change(zone_id: str, records: list[dict], ttl: int | None = None) -> None:
    """Delete the records, or with `ttl` give them that TTL.

    Route 53 applies a batch as a whole and deletes only an exact match. If a record changed since it was listed, the
    batch fails and the newer record stays; the next run handles it.
    """
    for start in range(0, len(records), BATCH):
        changes = []
        for record in records[start : start + BATCH]:
            changes.append({"Action": "DELETE", "ResourceRecordSet": record})
            if ttl is not None:
                changes.append({"Action": "CREATE", "ResourceRecordSet": record | {"TTL": ttl}})
        call(
            "aws", "route53", "change-resource-record-sets", "--hosted-zone-id", zone_id,
            "--change-batch", json.dumps({"Changes": changes}),
        )  # fmt: skip
        done = min(start + BATCH, len(records))
        print(f"{'deleted' if ttl is None else 'marked'} {done} of {len(records)}")


def shape(name: str, zone: str) -> str:
    """The name without the zone and with ids and random parts replaced, to count records of one kind."""
    name = re.sub(r"\d{10,}", "RUN", name)
    labels = name.rstrip(".").removesuffix(zone).rstrip(".").split(".")
    return ".".join(re.sub(r"[a-z0-9]*\d[a-z0-9]*|(?<=-)[a-z0-9]{5}$", "#", label) for label in labels)


def newest_old_run(repo: str) -> int:
    """The latest run created more than a day ago. Run ids grow over time in all of GitHub, not per repository."""
    before = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = f"repos/{repo}/actions/runs?created=%3C{before}&per_page=1"
    return int(call("gh", "api", path, "-q", ".workflow_runs[0].id"))


def unfinished_runs(repos: list[str]) -> set[int]:
    ids: set[int] = set()
    for repo in repos:
        for status in UNFINISHED:
            path = f"repos/{repo}/actions/runs?status={status}&per_page=100"
            ids.update(int(line) for line in call("gh", "api", "--paginate", path, "-q", ".workflow_runs[].id").split())
    return ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zone", required=True)
    parser.add_argument("--repo", action="append", required=True, help="a repository whose runs create labs")
    parser.add_argument("--apply", action="store_true", help="delete; without it only report")
    args = parser.parse_args()

    zones = json.loads(call("aws", "route53", "list-hosted-zones-by-name", "--dns-name", args.zone))["HostedZones"]
    zone_id = next((zone["Id"] for zone in zones if zone["Name"] == f"{args.zone}."), None)
    if zone_id is None:
        raise SystemExit(f"no hosted zone named {args.zone}")
    # The records first: a run that starts after this has no record in the list.
    records = json.loads(call("aws", "route53", "list-resource-record-sets", "--hosted-zone-id", zone_id))
    records = records["ResourceRecordSets"]
    old = leftovers(records, args.zone, newest_old_run(args.repo[0]), unfinished_runs(args.repo))

    hour = int(datetime.now(UTC).timestamp()) // 3600
    old_clusters, new_clusters = cluster_leftovers(records, args.zone, hour)

    labs = {lab_run_id(record["Name"], args.zone) for record in old}
    others = Counter(record["Type"] for record in records if lab_run_id(record["Name"], args.zone) is None)
    print(f"{len(records)} records in the zone, {len(old)} of them left by {len(labs)} finished CI labs")
    print(f"not from CI labs: {sum(others.values())} {dict(others)}")
    print(
        f"of clusters without a run id: {len(old_clusters)} first seen over {CLUSTER_HOURS} hours ago, "
        f"{len(new_clusters)} seen for the first time"
    )
    shapes = Counter(
        shape(record["Name"], args.zone) for record in records if lab_run_id(record["Name"], args.zone) is None
    )
    for name, count in shapes.most_common():
        if count >= 10:  # the log is public, so no single names
            print(f"  {count} x {name}")
    if labs:
        print(f"the labs' runs: {min(labs)} to {max(labs)}")
    if not args.apply:
        print("dry run: nothing was deleted")
        return
    change(zone_id, old + old_clusters)
    change(zone_id, new_clusters, ttl=SEEN + hour % 1000)


if __name__ == "__main__":
    main()
