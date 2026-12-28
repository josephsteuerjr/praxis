"""The model sees a usable task-local contract; no authority or schema drift."""
import inspect
import json
import unittest
from unittest.mock import patch

import catalog_families
import editor
import forge
import forge_worker as worker
import hands
import workshop


class WorkerHandsContract(unittest.TestCase):
    def tools(self):
        return [worker.INSPECT_TOOL, worker.SIGNAL_TOOL, worker.DELEGATE_TOOL,
                worker.TRANSCRIPT_TOOL, worker.EDIT_TOOL, worker.RUN_TOOL,
                worker.PROCESS_TOOL, worker.VERIFY_TOOL, worker.CHECKPOINT_TOOL]

    def test_parameters_tell_worker_what_to_pass(self):
        for tool in self.tools():
            for name, param in tool['input_schema']['properties'].items():
                with self.subTest(tool=tool['name'], parameter=name):
                    self.assertTrue(param.get('description', '').strip())
                    self.assertFalse(any('\u0400' <= c <= '\u04ff' for c in param['description']))

    def test_edit_description_uses_only_worker_address_and_eyes(self):
        text = worker.EDIT_TOOL['description']
        for term in ('inspect(action=read)', 'praxis_hands', 'h.edit', 'snapshot',
                     'sequential', 'confirmed', 'refused', 'in_doubt', 'partial', 'rollback'):
            self.assertIn(term, text)
        for unavailable in ('proposal_id', 'fs_read', 'coding_inspect', 'overwrite', 'force', 'task_id'):
            self.assertNotIn(unavailable, text)
        self.assertEqual(worker.EDIT_TOOL['input_schema'], editor.schema(worker=True))

    def test_operating_contract_invites_python_with_the_same_editor(self):
        with patch.object(forge, 'inspect', return_value='orientation'):
            text = worker._system({'role':'worker', 'task_id':'t', 'id':'w'})
        for term in ('`edit`', 'inspect(action=read)', 'praxis_hands', 'h.edit'):
            self.assertIn(term, text)

    def test_replies_name_existing_project_hands(self):
        self.assertIn('shell/python', workshop.run('true', 'missing-project-for-contract'))
        with patch.object(workshop.selfdev, 'all_items', return_value=[]):
            self.assertIn('proposal(action=test)', workshop.run_tests('self'))

    def test_core_tests_require_exact_proposal_and_do_not_apply(self):
        selected = {"id": "chosen", "status": "proposed", "verification_id": "verify-chosen",
                    "reviewed_commit": "commit-chosen"}
        other = {"id": "newest", "status": "proposed"}
        receipts = {"chosen": selected, "newest": other}
        gate = {"status": "passed", "ok": True, "verification_id": "verify-chosen",
                "commit": "commit-chosen"}
        dev = workshop.selfdev
        with (patch.object(dev, "all_items", return_value=[selected, other]) as list_items,
              patch.object(dev, "get", side_effect=receipts.get) as get,
              patch.object(dev, "run_tests", return_value=gate) as run,
              patch.object(dev, "_update") as update,
              patch.object(dev, "submit") as submit,
              patch.object(dev, "_recover_merge") as recover,
              patch.object(dev, "apply") as apply):
            for name in ("self", " SELF "):
                with self.subTest(name=name):
                    self.assertIn("proposal(action=test)", workshop.run_tests(name))
                    with patch.object(workshop, "run_tests") as project_runner:
                        with self.assertRaisesRegex(catalog_families.PreflightRefusal, "id="):
                            catalog_families.project(action="test", name=name)
                        project_runner.assert_not_called()
            for args in ({}, {"id": "   "}):
                with self.assertRaisesRegex(catalog_families.PreflightRefusal, "id"):
                    catalog_families.proposal(action="test", **args)
            get.assert_not_called()
            run.assert_not_called()
            update.assert_not_called()
            receipt = json.loads(catalog_families.proposal(action="test", id="chosen"))
            self.assertEqual((receipt["status"], receipt["proposal_status"]), ("passed", "proposed"))
            run.assert_called_once_with("chosen")
            self.assertTrue(get.call_args_list)
            self.assertTrue(all(call.args == ("chosen",) for call in get.call_args_list))
            update.assert_not_called()  # run_tests records the observation; polling cannot rewrite the decision
            list_items.assert_not_called()
            submit.assert_not_called()
            recover.assert_not_called()
            apply.assert_not_called()

    def test_empty_batch_has_no_phantom_file_receipt(self):
        result={'status':'refused','message':'no files','files':[]}
        with patch.object(hands, 'receipt') as receipt:
            self.assertEqual(editor._receipted('edit','',result),result)
        receipt.assert_not_called()

    def test_process_schema_does_not_leak_batch_parameters(self):
        self.assertNotIn('files', inspect.signature(forge.process).parameters)
        self.assertNotIn('mode', inspect.signature(forge.process).parameters)


if __name__ == '__main__':
    unittest.main()
