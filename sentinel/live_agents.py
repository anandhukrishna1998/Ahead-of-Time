"""Cooperative local agents that inspect bounded batches of operational telemetry."""
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from threading import Event, Lock, Thread
from uuid import uuid4
from zipfile import BadZipFile, ZipFile


BATCH_SIZE = 96
PARALLEL_WORKLOADS = 2
DEFAULT_BUNDLE = Path(__file__).resolve().parents[1] / "build" / "sentinel-dataset.zip"


@dataclass(frozen=True, slots=True)
class SourceRow:
    event_id: str
    event_type: str
    denied: bool
    error: bool


@dataclass(frozen=True, slots=True)
class Batch:
    batch_id: str
    workload: str
    source: str
    rows: tuple


def load_batches(path):
    """Read the operational event table and verify its release checksum."""
    groups = defaultdict(list)
    with ZipFile(path) as archive:
        if archive.getinfo("manifest.json").file_size > 1024 * 1024:
            raise ValueError("Unexpected manifest size")
        manifest = json.loads(archive.read("manifest.json"))
        declared_id = manifest.pop("dataset_id")
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if manifest["format"] != 1 or sha256(encoded).hexdigest() != declared_id:
            raise ValueError("Dataset manifest checksum mismatch")
        spec = manifest["tables"]["agent_events"]
        info = archive.getinfo("agent_events.jsonl")
        if info.file_size > 128 * 1024 * 1024 or not 1 <= spec["rows"] <= 250_000:
            raise ValueError("Unsupported operational event volume")
        digest, total = sha256(), 0
        with archive.open(info) as stream:
            for line in stream:
                total += 1
                if total > spec["rows"]:
                    raise ValueError("Operational event row count mismatch")
                digest.update(line)
                row = json.loads(line)
                groups[row["workload_id"], row["source"]].append(SourceRow(
                    row["event_id"], row["event_type"], row["policy_status"] == "denied",
                    row["outcome"] == "error",
                ))
        if total != spec["rows"] or digest.hexdigest() != spec["sha256"]:
            raise ValueError("Operational event file does not match the manifest")
    # Round-robin workload batches without repeating any source row in a pass.
    batches = []
    pending = deque((key, 0) for key in sorted(groups))
    while pending:
        key, offset = pending.popleft()
        workload, source = key
        rows = groups[key]
        batch_id = f"{declared_id[:16]}/{workload}/{source}/{offset}"
        batches.append(Batch(batch_id, workload, source, tuple(rows[offset:offset + BATCH_SIZE])))
        if offset + BATCH_SIZE < len(rows):
            pending.append((key, offset + BATCH_SIZE))
    return batches


class LiveAgents:
    """One coordinator and at most two concurrent worker threads, stopped cooperatively."""

    def __init__(self, emit, bundle_path=None, *, interval=2.0):
        if interval <= 0:
            raise ValueError("The live agent interval must be positive")
        self.emit = emit
        self.path = Path(bundle_path) if bundle_path is not None else DEFAULT_BUNDLE
        self.interval = interval
        self._stop = Event()
        self._lifecycle = Lock()
        self._events = Lock()
        self._thread = None
        self._priority_lock = Lock()
        self._workloads = set()
        self._requested = {}

    def start(self):
        with self._lifecycle:
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = Thread(target=self._run, name="sentinel-coordinator", daemon=True)
                self._thread.start()

    def stop(self):
        with self._lifecycle:
            self._stop.set()
            if self._thread is not None:
                self._thread.join()

    def prioritize(self, workload):
        """Move one upcoming batch forward. Duplicate pending requests share one slot."""
        with self._priority_lock:
            if self._stop.is_set() or workload not in self._workloads:
                return False
            self._requested[workload] = None
            return True

    def _next_batch(self, remaining):
        with self._priority_lock:
            for requested in tuple(self._requested):
                for item in remaining:
                    if item[1].workload == requested:
                        remaining.remove(item)
                        del self._requested[requested]
                        number, batch = item
                        return number, batch, True
        number, batch = remaining.popleft()
        return number, batch, False

    def _send(self, kind, actor, parent, group, message, **data):
        with self._events:
            self.emit({"type": kind, "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                       "agent_id": actor, "parent_id": parent, "workload": group,
                       "message": message, "data": data})

    def _work(self, role, actor, parent, batch, pass_number, previous=None, prioritized=False):
        name = f"{batch.workload.title()} {role}"
        metadata = {"role": role, "name": name, "batch_id": batch.batch_id,
                    "source": batch.source, "source_pass": pass_number}

        def send(kind, message, **data):
            self._send(kind, actor, parent, batch.workload, message, **metadata, **data)

        send("agent_started", f"{name} joined the run")
        try:
            if role == "analyst":
                if prioritized:
                    send("agent_message", "Started the read-only batch review prioritized by the operator",
                         to=parent, operator_priority=True)
                counts = Counter()
                # Read two chunks. At each poll, publish a real progress checkpoint.
                chunk_size = (len(batch.rows) + 1) // 2
                for offset in range(0, len(batch.rows), chunk_size):
                    if self._stop.is_set():
                        return None
                    chunk = batch.rows[offset:offset + chunk_size]
                    for row in chunk:
                        counts["records"] += 1
                        counts["source_calls"] += row.event_type == "tool_call"
                        counts["source_denied"] += row.denied
                        counts["source_errors"] += row.error
                        counts["review_items"] += row.denied or row.error
                    send("tool_call", f"Counted {len(chunk)} source records", operation="count_records",
                         records=len(chunk), outcome="ok", policy_status="allowed")
                    send("heartbeat", f"Read {counts['records']} of {len(batch.rows)} records")
                    if self._stop.wait(self.interval):
                        return None
                send("agent_message", "Sent batch counts to the coordinator for verification", to=parent)
                send("task_completed", "Source counts ready for verification", records=counts["records"])
                return dict(counts)

            # Independently re-read the source rows before accepting an analyst's counts.
            rows = batch.rows
            checked = {"records": len(rows), "source_calls": sum(r.event_type == "tool_call" for r in rows),
                       "source_denied": sum(r.denied for r in rows), "source_errors": sum(r.error for r in rows),
                       "review_items": sum(r.denied or r.error for r in rows)}
            if checked != previous or len({r.event_id for r in rows}) != len(rows):
                raise ValueError("Independent batch verification failed")
            send("tool_call", f"Cross-checked {len(rows)} source records", operation="verify_counts",
                 records=len(rows), outcome="ok", policy_status="allowed")
            send("heartbeat", "Verified counts and checked for duplicate records")
            if self._stop.wait(self.interval):
                return None

            needs_review = checked["review_items"] > 0
            disposition = "needs_review" if needs_review else "auto_closed"
            message = (f"Auto-close blocked: {checked['review_items']} source records need review"
                       if needs_review else "Closed a verified batch with no source findings")
            send("tool_call", message, operation="auto_close", records=len(rows),
                 outcome="blocked" if needs_review else "ok",
                 policy_status="denied" if needs_review else "allowed")
            send("agent_message", message, to=parent)
            send("task_completed", message, disposition=disposition, **checked)
            return disposition
        finally:
            send("agent_stopped", f"{name} released its worker slot")

    def _run(self):
        run = uuid4().hex[:8]
        parent = f"coordinator-{run}"

        def coordinator(kind, message, **data):
            self._send(kind, parent, None, "control", message, role="coordinator",
                       name="Coordinator", **data)

        coordinator("agent_started", "Coordinator is loading the operational dataset")
        try:
            batches = load_batches(self.path)
            with self._priority_lock:
                self._workloads = {batch.workload for batch in batches}
            coordinator("heartbeat", f"Loaded {len(batches)} checksum-verified source batches")
            with ThreadPoolExecutor(max_workers=PARALLEL_WORKLOADS, thread_name_prefix="sentinel-agent") as pool:
                pass_number = 0
                while not self._stop.is_set():
                    pass_number += 1
                    remaining = deque(enumerate(batches, start=1))
                    while remaining and not self._stop.is_set():
                        work = []
                        for _ in range(min(len(remaining), PARALLEL_WORKLOADS)):
                            number, batch, prioritized = self._next_batch(remaining)
                            work.append((number, batch, None, prioritized))
                        dispositions = Counter()
                        for role in ("analyst", "verifier"):
                            pending = {}
                            for number, batch, previous, prioritized in work:
                                actor = f"{role}-{run}-{pass_number}-{number}"
                                coordinator("task_assigned", f"Assigned {batch.workload} batch to {role}",
                                            to=actor, assigned_workload=batch.workload,
                                            batch_id=batch.batch_id, source_pass=pass_number)
                                f = pool.submit(self._work, role, actor, parent, batch, pass_number,
                                                previous, prioritized)
                                pending[f] = number, batch
                            work = []
                            for future in as_completed(pending):
                                number, batch = pending[future]
                                result = future.result()
                                if result is None:
                                    continue
                                if role == "analyst":
                                    work.append((number, batch, result, False))
                                else:
                                    dispositions[result] += 1
                            if self._stop.is_set():
                                break
                        if dispositions:
                            coordinator("heartbeat", "Received verified reports from the workers",
                                        reports_closed=dispositions["auto_closed"],
                                        reports_for_review=dispositions["needs_review"])
                        self._stop.wait(self.interval)
        except FileNotFoundError:
            coordinator("runtime_error", "Prepare the Sentinel dataset or provide its ZIP to start the agents")
        except (OSError, ValueError, TypeError, KeyError, BadZipFile) as exc:
            coordinator("runtime_error", f"Could not process the operational dataset ({type(exc).__name__})")
        finally:
            with self._priority_lock:
                self._workloads.clear()
                self._requested.clear()
            coordinator("agent_stopped", "Coordinator stopped")
