import runpy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


module_path = Path(__file__).resolve().parents[1] / "scripts" / "install_skill.py"
mod_ns = runpy.run_path(str(module_path))
install_skill = mod_ns["install_skill"]
install_main = mod_ns["main"]


class SkillInstallTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.source = self.root / "repo" / "skills" / "claude-subagent"
        self.source.mkdir(parents=True)
        (self.source / "SKILL.md").write_text("new skill")
        self.destination = self.root / "installed"
        self.target = self.destination / self.source.name

    def test_source_and_overlapping_paths(self):
        install_skill(self.source, self.source.parent)
        for directory in [self.source / "subdir", self.root]:
            if directory == self.root:
                (directory / self.source.name).symlink_to(self.source.parents[1])
            with self.assertRaises(ValueError):
                install_skill(self.source, directory)
        self.assertEqual((self.source / "SKILL.md").read_text(), "new skill")
        self.assertFalse((self.source / "subdir").exists())

    def test_fresh_install_and_update(self):
        install_skill(self.source, self.destination)
        (self.target / "obsolete").touch()
        (self.source / "SKILL.md").write_text("updated")
        install_skill(self.source, self.destination)
        self.assertEqual((self.target / "SKILL.md").read_text(), "updated")
        self.assertFalse((self.target / "obsolete").exists())

    def test_failed_replacement_restores_previous_tree(self):
        self.target.mkdir(parents=True)
        (self.target / "SKILL.md").write_text("previous")
        rename = Path.rename

        def fail_replacement(path, destination):
            if path.name == "new":
                raise OSError("cannot publish staged copy")
            return rename(path, destination)

        with patch.object(Path, "rename", fail_replacement), self.assertRaises(OSError):
            install_skill(self.source, self.destination)
        self.assertEqual((self.target / "SKILL.md").read_text(), "previous")
        self.assertEqual(list(self.destination.iterdir()), [self.target])

    def test_cli_main_validates_args_and_deduplicates_destinations(self):
        with self.assertRaises(SystemExit) as missing:
            install_main([str(self.source)])
        self.assertIn("Usage:", str(missing.exception))

        alias = self.root / "installed_alias"
        self.destination.mkdir(parents=True)
        alias.symlink_to(self.destination)
        rc = install_main([str(self.source), str(self.destination), str(alias)])
        self.assertEqual(rc, 0)
        self.assertEqual((self.target / "SKILL.md").read_text(), "new skill")


if __name__ == "__main__":
    unittest.main()
