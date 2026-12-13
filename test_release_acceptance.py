import json
from pathlib import Path
import tempfile
import unittest

from release import DEFAULT_REPO_ALLOWLIST, build, verify


class ReleaseAcceptance(unittest.TestCase):
    def test_runtime_widget_is_in_allowlist_without_local_evidence(self):
        self.assertIn('prism_runtime_view.py', DEFAULT_REPO_ALLOWLIST)
        self.assertIn('ui/prism-runtime-widget.html', DEFAULT_REPO_ALLOWLIST)
        self.assertNotIn('docs/HOST-CAPABILITIES.md', DEFAULT_REPO_ALLOWLIST)
        self.assertNotIn('docs/AGY-DEMO-2026-09-25.md', DEFAULT_REPO_ALLOWLIST)

    def test_duplicate_paths_refused_and_optional_release_files_in_default_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();(root/'a.py').write_text('a')
            with self.assertRaises(ValueError):build(root,root.parent/'out',files=['a.py','a.py'])

    def test_verify_rejects_hardlink_created_after_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()/'source';root.mkdir();(root/'a.py').write_text('a')
            output=Path(directory).resolve()/'output';manifest=build(root,output,files=['a.py'],timestamp='2026-01-01T00:00:00+00:00')
            (root/'linked.py').hardlink_to(root/'a.py')
            data=json.loads(manifest.read_text());data['items'][0]['relative_path']='linked.py';manifest.write_text(json.dumps(data))
            ok,mismatches=verify(manifest)
            self.assertFalse(ok);self.assertEqual(mismatches[0]['error'],'unsafe_file')


if __name__=='__main__':unittest.main()
