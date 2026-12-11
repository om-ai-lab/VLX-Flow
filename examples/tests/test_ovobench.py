"""Offline checks for the OVO-Bench runner's clip boundaries and inquiries."""

import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.eval.ovobench import run as ovo


def event(name, *, category="algorithm.analysis", rid="analysis", **data):
    return {
        "event": name, "type": category, "session_id": "vrs_ovo_test",
        "data": {"response_id": rid, **data},
    }


class ClipSocket:
    def __init__(self, *, inquiry_status="completed"):
        self.events = [
            event("session.ready", category="session"),
            event("response.text.done", text="A continuous description"),
            event("response.done", response={"status": "completed"}),
            event("source.status", category="source", status="completed"),
        ]
        self.sent = []
        self.source_completed = False
        self.inquiry_status = inquiry_status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        if message["type"] == "response.create":
            if not self.source_completed:
                raise AssertionError("Inquiry sent before clip completion")
            self.events.extend([
                event("response.text.done", category="algorithm.inquiry", rid="answer", text="B"),
                event("response.done", category="algorithm.inquiry", rid="answer",
                      response={"status": self.inquiry_status}),
                {**event("command.result", category="command", rid="answer"),
                 "request_id": message["request_id"]},
            ])
        elif message["type"] == "session.close":
            self.events.append(event("session.closed", category="session"))

    async def recv(self):
        if self.events:
            await asyncio.sleep(0)
            message = self.events.pop(0)
            if message["event"] == "source.status":
                self.source_completed = True
            return json.dumps(message)
        await asyncio.sleep(30)


class InferenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_clip_end_and_returns_only_the_matching_inquiry(self):
        socket = ClipSocket()
        with patch("flow_api.connect", return_value=socket), patch.object(
            ovo, "upload_video", new=AsyncMock(return_value="https://example.invalid/video.mp4"),
        ):
            answer = await asyncio.wait_for(ovo.infer_clip(
                Path("34.mp4"), "Official question", endpoint="https://example.invalid",
                api_key="test-key", model="test-model", timeout=3600, use_proxy=False,
            ), timeout=3)
        self.assertEqual(answer, "B")
        inquiries = [message for message in socket.sent if message["type"] == "response.create"]
        self.assertEqual(len(inquiries), 1)
        self.assertEqual(inquiries[0]["data"]["prompt"], "Official question")
        self.assertNotIn("max_duration_seconds", socket.sent[0]["data"])
        self.assertNotIn("duration_seconds", socket.sent[0]["data"])
        self.assertEqual(socket.sent[-1]["type"], "session.close")

    async def test_failed_inquiry_stops_and_closes_the_session(self):
        socket = ClipSocket(inquiry_status="failed")
        with patch("flow_api.connect", return_value=socket), patch.object(
            ovo, "upload_video", new=AsyncMock(return_value="https://example.invalid/video.mp4"),
        ):
            with self.assertRaisesRegex(RuntimeError, "inquiry failed"):
                await asyncio.wait_for(ovo.infer_clip(
                    Path("34.mp4"), "Official question", endpoint="https://example.invalid",
                    api_key="test-key", model="test-model", timeout=5, use_proxy=False,
                ), timeout=3)
        self.assertEqual(socket.sent[-1]["type"], "session.close")

    async def test_forward_preserves_all_checkpoints_and_does_not_mutate_annotations(self):
        record = {"id": 12, "task": "REC", "test_info": [
            {"realtime": 1, "count": 1}, {"realtime": 2, "count": 2},
        ]}
        results = {group: [] for group in ("backward", "realtime", "forward")}
        with patch.object(ovo, "infer_clip", new=AsyncMock(side_effect=["1", "2"])):
            await ovo.evaluate(
                [(record, ovo.checkpoints(record, Path("clips")))], results,
                lambda *args: "Count actions",
            )
        self.assertEqual([c["response"] for c in results["forward"][0]["test_info"]], ["1", "2"])
        self.assertNotIn("response", record["test_info"][0])

    async def test_endpoint_closing_at_eof_reports_the_incompatible_lifecycle(self):
        socket = ClipSocket()
        socket.events.append(event("session.closed", category="session"))
        with patch("flow_api.connect", return_value=socket), patch.object(
            ovo, "upload_video", new=AsyncMock(return_value="https://example.invalid/video.mp4"),
        ):
            with self.assertRaisesRegex(RuntimeError, "follow-up questions after video EOF"):
                await asyncio.wait_for(ovo.infer_clip(
                    Path("34.mp4"), "Official question", endpoint="https://example.invalid",
                    api_key="test-key", model="test-model", timeout=5, use_proxy=False,
                ), timeout=3)


class SelectionTest(unittest.TestCase):
    def test_limits_apply_per_task_and_forward_uses_indexed_clip_names(self):
        records = [{"id": index, "task": task} for index, task in enumerate(("EPM", "EPM", "ATR"))]
        self.assertEqual([row["id"] for row in ovo.select_records(records, ["EPM", "ATR"], None, 1)], [0, 2])
        record = {"id": 4, "task": "SSR", "test_info": [{}, {}]}
        self.assertEqual(ovo.checkpoints(record, Path("clips")), [
            (0, Path("clips/4_0.mp4")), (1, Path("clips/4_1.mp4")),
        ])
