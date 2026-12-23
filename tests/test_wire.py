"""Offline A2A v1 checks. The core mailbox has no SDK dependency."""

import unittest
from importlib.util import find_spec
from uuid import UUID

if find_spec("a2a") is None:
    raise unittest.SkipTest("Optional a2a-sdk >=1,<2 not installed")

from a2a import types as sdk
from google.protobuf.json_format import ParseDict

from a2a_wire import from_response, to_request, to_wire


SCOPE = UUID("4c5275e3-dccf-44c6-9c7e-abde42164a43")
NOTE = dict(
    id=42, source="writer", to=["reviewer", "ops"], text="通过了吗？", reply_to=8
)


class WireTests(unittest.TestCase):
    def test_wire_is_an_sdk_request_with_only_the_intended_text(self):
        request = to_request(NOTE, peer="reviewer", scope=SCOPE)
        self.assertIsInstance(request, sdk.SendMessageRequest)
        data = to_wire(NOTE, peer="reviewer", scope=str(SCOPE))
        self.assertEqual(ParseDict(data, sdk.SendMessageRequest()), request)
        self.assertEqual(
            data,
            {
                "message": {
                    "messageId": request.message.message_id,
                    "contextId": request.message.context_id,
                    "role": "ROLE_USER",
                    "parts": [{"text": NOTE["text"]}],
                },
                "configuration": {
                    "acceptedOutputModes": ["text/plain"],
                    "historyLength": 0,
                },
            },
        )
        self.assertNotIn(str(SCOPE), str(data))

    def test_peer_room_and_retry_scoping(self):
        def ids(note=NOTE, peer="reviewer", scope=SCOPE):
            msg = to_request(note, peer=peer, scope=scope).message
            return UUID(msg.context_id), UUID(msg.message_id)

        first = ids()
        self.assertEqual(first, ids())
        self.assertEqual(first, ids(dict(NOTE, to=["reviewer"])))
        for other in [ids(peer="ops"), ids(scope=UUID(int=2))]:
            self.assertNotEqual(first[0], other[0])
            self.assertNotEqual(first[1], other[1])
        second = ids(dict(NOTE, id=43))
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])

    def test_wrong_destination_and_invalid_input(self):
        for note in [
            dict(NOTE, to=["another"]),
            dict(NOTE, to="reviewer"),
            dict(NOTE, source="reviewer"),
            dict(NOTE, text=" "),
            dict(NOTE, id=True),
        ]:
            with self.assertRaises(ValueError):
                to_request(note, peer="reviewer", scope=SCOPE)

    def test_agent_reply_or_non_text_message(self):
        agent = sdk.Message(
            message_id="response",
            role=sdk.Role.ROLE_AGENT,
            context_id="ctx",
            parts=[sdk.Part(text="A"), sdk.Part(raw=b"B"), sdk.Part(text="C")],
        )
        wrapper = sdk.SendMessageResponse(message=agent)
        self.assertEqual(
            from_response(wrapper, context_id="ctx"),
            {"status": "answered", "reply": "A\nC"},
        )
        agent.ClearField("parts")
        agent.parts.add(url="urn:sample")
        self.assertEqual(
            from_response(agent, context_id="ctx"), {"status": "unconfirmed"}
        )
        agent.role = sdk.Role.ROLE_USER
        with self.assertRaises(ValueError):
            from_response(agent, context_id="ctx")

    def test_task_states_are_not_answers_or_approvals(self):
        task = sdk.Task(id="job", context_id="ctx")
        task.history.add(role=sdk.Role.ROLE_AGENT, parts=[sdk.Part(text="stale reply")])
        task.status.message.parts.add(text="status note")
        for status in (
            "completed",
            "submitted",
            "working",
            "input_required",
            "auth_required",
            "rejected",
            "failed",
            "canceled",
            "unspecified",
        ):
            task.status.state = sdk.TaskState.Value("TASK_STATE_" + status.upper())
            self.assertEqual(
                from_response(task, context_id="ctx", task_id="job"),
                {
                    "task_id": "job",
                    "status": "unconfirmed" if status == "unspecified" else status,
                },
            )

    def test_only_completed_text_artifacts_count_as_task_answers(self):
        task = sdk.Task(id="job", context_id="ctx")
        artifact = task.artifacts.add(artifact_id="report")
        artifact.parts.add(text="Final report")
        task.status.state = sdk.TaskState.TASK_STATE_WORKING
        self.assertNotIn("reply", from_response(task, context_id="ctx"))
        task.status.state = sdk.TaskState.TASK_STATE_COMPLETED
        result = from_response(sdk.SendMessageResponse(task=task), context_id="ctx")
        self.assertEqual(
            result, {"task_id": "job", "status": "answered", "reply": "Final report"}
        )

    def test_missing_or_unrelated_responses_rejected(self):
        for obj in (
            sdk.SendMessageResponse(),
            sdk.Task(id="job"),
            sdk.Task(context_id="ctx"),
            sdk.Task(id="job", context_id="other"),
            sdk.Task(id="other", context_id="ctx"),
        ):
            with self.assertRaises(ValueError):
                from_response(obj, context_id="ctx", task_id="job")
