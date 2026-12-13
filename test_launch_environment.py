import importlib.util
from pathlib import Path
import plistlib
import tempfile
import unittest

ROOT=Path(__file__).resolve().parent
SPEC=importlib.util.spec_from_file_location('orchid_packaging_env',ROOT/'packaging/install-local-service.py')
packaging=importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(packaging)


class LaunchEnvironmentTests(unittest.TestCase):
    def test_rendered_plist_has_only_home_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();(root/'service.py').write_text('pass')
            state=root.parent/'state';packaging.ensure_state_dir(state)
            policy,_=packaging.ensure_policy(state)
            rendered=packaging.render_plist(ROOT/'packaging/local-service.plist',root,state,policy,packaging.discover_python())
            self.assertEqual(plistlib.loads(rendered)['EnvironmentVariables'],{'HOME':str(Path.home())})


if __name__=='__main__':unittest.main()
