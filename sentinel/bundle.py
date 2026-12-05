import json
import os
import tempfile
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .agentlogs import add_agentlogs
from .model import TABLES
from .replay import add_scenarios


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def archive_member(archive, name, data):
    member = ZipInfo(name, date_time=(2026, 10, 8, 0, 0, 0))
    member.compress_type = ZIP_DEFLATED
    member.create_system = 3
    member.external_attr = 0o600 << 16
    archive.writestr(member, data)


def prepare(path: Path, calibration: Path | None = None):
    tables = {name: [] for name in TABLES}
    upstream = add_agentlogs(tables)
    profile = upstream["calibration"]
    if calibration is not None:
        # Optional real-scale replay profile (sentinel/history/calibrate.py). Without it the
        # bundle, and its dataset ID, are identical to the sample-calibrated default.
        profile = json.loads(calibration.read_text(encoding="utf-8"))
    add_scenarios(tables, profile)
    tables["agent_events"].sort(key=lambda row: (row["scenario_id"], row["event_ts"], row["event_id"]))
    manifest = {"format": 1, "agentlogs": upstream, "tables": {}}
    if calibration is not None:
        manifest["replay_calibration"] = profile
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".zip") as tmp:
        temp = Path(tmp.name)
    try:
        with ZipFile(temp, "w") as archive:
            for name, rows in tables.items():
                data = b"".join(encoded(row) + b"\n" for row in rows)
                archive_member(archive, name + ".jsonl", data)
                manifest["tables"][name] = {"rows": len(rows), "sha256": sha256(data).hexdigest()}
            manifest["dataset_id"] = sha256(encoded(manifest)).hexdigest()
            archive_member(archive, "manifest.json", encoded(manifest))
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return manifest


def read_bundle(path: Path):
    tables = {}
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        declared = manifest.pop("dataset_id")
        if (manifest["format"] != 1 or set(manifest["tables"]) != set(TABLES)
                or sha256(encoded(manifest)).hexdigest() != declared):
            raise ValueError("Invalid dataset manifest")
        manifest["dataset_id"] = declared
        for name in TABLES:
            data = archive.read(name + ".jsonl")
            spec = manifest["tables"][name]
            if sha256(data).hexdigest() != spec["sha256"]:
                raise ValueError(f"{name} checksum mismatch")
            rows = [json.loads(line) for line in data.splitlines()]
            if len(rows) != spec["rows"]:
                raise ValueError(f"{name} row count mismatch")
            tables[name] = rows
    return manifest, tables
