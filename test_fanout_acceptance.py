from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import os

from fanout import build_fanout_manifest, validate_manifest


class FanoutAcceptance(unittest.TestCase):
    def setUp(self):
        self.model_env = patch.dict(os.environ, {"PRISM_ANTIGRAVITY_MODEL": "example-antigravity-model"})
        self.model_env.start()

    def tearDown(self):
        self.model_env.stop()

    def task(self, index):
        return {'id':f't{index:03d}','prompt':'fixture','owned_paths':[f'src/{index}.py'],'checks':[['python3','-m','unittest']],'depends_on':[]}

    def test_instruction_quotes_workspace_and_uses_batch_create_contract(self):
        with tempfile.TemporaryDirectory(prefix='fanout space ') as directory:
            manifest=build_fanout_manifest(Path(directory).resolve(),[self.task(i) for i in range(100)],5)
            text='\n'.join(manifest['launch_instructions'])
            self.assertIn('agy_batch create',text)
            self.assertNotIn('agy_batch launch',text)
            self.assertIn("'",text)

    def test_symlink_manifest_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();target=root/'manifest.json';target.write_text('{}');link=root/'link.json';link.symlink_to(target)
            with self.assertRaises(ValueError):validate_manifest(link)


if __name__=='__main__':unittest.main()
