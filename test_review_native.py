"""Native terminal-result review without Git or fabricated file artifacts."""

import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid

from board import Store
from prism_controller import PrismController
from prism_delivery_actions import PrismDeliveryActions
from prism_state import PrincipalStore


class NativeReviewTests(unittest.TestCase):
    def test_native_result_review_binds_attempt_command_and_returns_criteria_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            store = Store(root / "state.sqlite", schema_version=2)
            secret = "review-secret-" * 4
            helper = PrismDeliveryActions(store, root / "delivery", secret)
            controller = PrismController(store, state_dir=root / "controller", delivery_helper=helper)
            project = controller.create_project("Native review", workspace, "goal")
            owner = PrincipalStore(store).issue(
                "owner", project_id=project["id"], generation=1, session_id=project["owner_session_id"],
                allowed_actions=("project.read", "review.request", "review.decide"),
            )
            worker = PrincipalStore(store).issue(
                "worker", project_id=project["id"], generation=1, session_id="worker-session",
                allowed_actions=("task.start",),
            )
            job_id = str(uuid.uuid4())
            attempt_id = str(uuid.uuid4())
            command_id = str(uuid.uuid4())
            now = time.time()
            handle = {"runtime": "codex", "profile": "fixture", "workspace": str(workspace),
                      "native_session_id": "thread-native", "thread_id": "thread-native",
                      "turn_id": "turn-native"}
            output = "final native answer"
            with store.connect() as db:
                db.execute(
                    "INSERT INTO jobs (id,request_key,fingerprint,task,workspace,state,owner,token,version,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,'awaiting_review','worker',NULL,1,?,?)",
                    (job_id, "native-job", "job-hash", "native task", str(workspace), now, now),
                )
                db.execute(
                    "INSERT INTO prism_tasks (job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) "
                    "VALUES(?,?,NULL,'Native task',?,?,?,? ,NULL,1)",
                    (job_id, project["id"], json.dumps(["Check the answer"]), "[]", "[]", "criteria-hash"),
                )
                db.execute(
                    "INSERT INTO external_commands (id,project_id,request_key,payload_hash,action,principal_id,generation,expected_revision,target_id,state,handle_json,result_json,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'observed',?,?,?,?)",
                    (command_id, project["id"], "native-command", "command-hash", "task.start",
                     worker["principal"]["principal_id"], 1, 1, job_id, json.dumps(handle),
                     json.dumps({"status": "completed", "result": output}), now, now),
                )
                db.execute(
                    "INSERT INTO attempts (id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,state,created_at,updated_at,native_handle_json,command_id,generation) "
                    "VALUES(?,?,?,?,?,?,?,'thread-native','awaiting_review',?,?,?,?,?)",
                    (attempt_id, job_id, "native-attempt", "attempt-hash", "codex", "route-native", "worker-token",
                     now, now, json.dumps(handle), command_id, 1),
                )
            snapshot = controller.project_snapshot(project["id"], owner["token"])
            self.assertEqual(snapshot['data']['tasks'][0]['latest_result']['output'], output)
            self.assertEqual(snapshot['data']['tasks'][0]['latest_result']['operation_id'], command_id)
            request = {"request_id": "native-review-request",
                       "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                       "action_id": "review.request", "params": {"task_id": job_id},
                       "expected_revision": snapshot["revision"]}
            captured = controller.submit_action(request, owner["token"])
            self.assertEqual(captured["status"], "completed")
            capture = captured
            receipt = controller.result(captured["operation_id"], owner["token"])
            self.assertEqual(receipt["result"]["status"], "completed")
            fingerprint = receipt["result"]["review"]["fingerprint"]
            review_snapshot = controller.project_snapshot(project["id"], owner["token"])
            self.assertEqual(review_snapshot['data']['tasks'][0]['latest_review']['fingerprint'], fingerprint)
            self.assertEqual(review_snapshot['data']['tasks'][0]['latest_review']['state'], 'pending')
            decide = {"request_id": "native-review-decide",
                      "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                      "action_id": "review.decide",
                      "params": {"task_id": job_id, "fingerprint": fingerprint, "decision": "accepted"},
                      "expected_revision": review_snapshot["revision"]}
            verdict = controller.submit_action(decide, owner["token"])
            self.assertEqual(verdict["status"], "completed")
            self.assertEqual(receipt["result"]["review"]["output"], output)
            self.assertEqual(receipt["result"]["review"]["criteria"], ["Check the answer"])
            with store.connect() as db:
                evidence = db.execute(
                    "SELECT evidence_json FROM prism_worker_evidence WHERE project_id=? AND job_id=?",
                    (project["id"], job_id),
                ).fetchall()
            self.assertEqual(len(evidence), 1)
            self.assertEqual(json.loads(evidence[0]["evidence_json"])["evidence_layer"], "native_review")
            self.assertFalse((root / "delivery" / "review-captures").exists())


if __name__ == "__main__":
    unittest.main()
