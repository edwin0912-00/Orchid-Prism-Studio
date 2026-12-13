import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT=Path(__file__).resolve().parent
SPEC=importlib.util.spec_from_file_location('orchid_packaging',ROOT/'packaging/install-local-service.py')
packaging=importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(packaging)


class PackagingAcceptance(unittest.TestCase):
    def test_symlinked_existing_plist_is_never_backed_up_or_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();target=root/'target';target.write_text('do not read')
            plist=root/'agent.plist';plist.symlink_to(target)
            with self.assertRaises(ValueError):packaging.write_plist_atomic(plist,b'<plist/>',root/'backups')
            self.assertEqual(target.read_text(),'do not read')

    def test_source_ancestor_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();real=root/'real';real.mkdir();(real/'service.py').write_text('pass')
            linked=root/'linked';linked.symlink_to(real,target_is_directory=True)
            with self.assertRaises(ValueError):packaging.validate_source_root(linked)

    def test_activation_commands_quote_spaces(self):
        text=packaging.format_next_commands(Path('/tmp/orchid space.plist'),Path('/tmp/orchid state'),Path('/tmp/orchid state/policy.json'),None)
        self.assertIn("'/tmp/orchid space.plist'",text)


if __name__=='__main__':unittest.main()
