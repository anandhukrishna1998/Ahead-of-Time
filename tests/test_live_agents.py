import json
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from threading import Event
from zipfile import ZipFile

from sentinel.live_agents import LiveAgents, load_batches


def write_fixture(path, *, corrupt=False):
    rows = []
    for workload in ("a", "b", "c", "d"):
        rows.append({"event_id": f"{workload}-event", "event_type": "tool_call",
                     "workload_id": workload, "source": "digital_twin", "outcome": "ok",
                     "policy_status": "denied" if workload == "d" else "allowed"})
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    spec = {"sha256": sha256(data).hexdigest(), "rows": len(rows)}
    manifest = {"format": 1, "tables": {"agent_events": spec}}
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    manifest["dataset_id"] = sha256(encoded).hexdigest()
    with ZipFile(path, "w") as archive:
        archive.writestr("agent_events.jsonl", data.replace(b'"denied"', b'"allowed"') if corrupt else data)
        archive.writestr("manifest.json", json.dumps(manifest))


class LiveAgentsTest(unittest.TestCase):
    def test_priority_verification_and_gate_on_real_findings(self):
        events = []
        complete = Event()
        priority_responses = []

        def capture(event):
            events.append(event)
            if event["type"] == "heartbeat" and event["message"].startswith("Loaded "):
                priority_responses.extend(agents.prioritize(group) for group in ("missing", "d", "d"))
            if event["type"] == "heartbeat" and "reports_closed" in event["data"]:
                complete.set()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dataset.zip"
            write_fixture(path)
            agents = LiveAgents(capture, path, interval=0.01)
            agents.start()
            try:
                self.assertTrue(complete.wait(4))
            finally:
                agents.stop()
        self.assertEqual(priority_responses, [False, True, True])
        first = next(event for event in events if event["type"] == "task_assigned")
        self.assertEqual(first["data"]["assigned_workload"], "d")
        priorities = [event for event in events if event["data"].get("operator_priority")]
        self.assertEqual([event["workload"] for event in priorities], ["d"])
        results = {event["workload"]: event["data"] for event in events
                   if event["type"] == "task_completed" and event["data"]["role"] == "verifier"}
        self.assertEqual(results["d"]["disposition"], "needs_review")
        self.assertEqual(results["d"]["source_denied"], 1)
        self.assertEqual(results["d"]["review_items"], 1)
        self.assertEqual(results["a"]["disposition"], "auto_closed")
        gate = next(e for e in events if e["workload"] == "d" and e["data"].get("operation") == "auto_close")
        self.assertEqual(gate["data"]["policy_status"], "denied")
        started = {e["agent_id"] for e in events if e["type"] == "agent_started"}
        for kind in ("heartbeat", "agent_stopped"):
            self.assertEqual(started, {e["agent_id"] for e in events if e["type"] == kind})
        self.assertFalse(agents.prioritize("a"))

    def test_corrupt_source_cannot_emit_live_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dataset.zip"
            write_fixture(path, corrupt=True)
            with self.assertRaisesRegex(ValueError, "manifest"):
                load_batches(path)
