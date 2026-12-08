"""Run from the project folder:   python -m unittest discover -s tests -t . -v"""
import hashlib
import tempfile
import unittest
from pathlib import Path

from describe_lib.cli import parse_args
from describe_lib.folders import ConfigError, extract_folder_id, load_config, resolve_targets
from describe_lib.naming import pick_name
from describe_lib.runner import apply_command
from describe_lib.smart import classify_error
from describe_lib.state import run_dir_for

A = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
B = "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654"


def write_config(text: str) -> str:
    fh = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8")
    fh.write(text)
    fh.close()
    return fh.name


class FolderIds(unittest.TestCase):
    def test_bare_id_and_links(self):
        self.assertEqual(extract_folder_id(A), A)
        self.assertEqual(extract_folder_id(f"https://drive.google.com/drive/folders/{A}?usp=sharing"), A)
        self.assertEqual(extract_folder_id(f"https://drive.google.com/drive/u/1/folders/{A}"), A)
        self.assertEqual(extract_folder_id(f"https://drive.google.com/open?id={A}"), A)
        self.assertEqual(extract_folder_id("root"), "root")

    def test_rejects_non_ids(self):
        for bad in ("gdrive:Photos", "short", "has space in it 12345", ""):
            with self.assertRaises(ConfigError):
                extract_folder_id(bad)


class ConfigFile(unittest.TestCase):
    def test_valid(self):
        path = write_config(f'drive_remote="mydrive"\n[[folders]]\nid="{A}"\nname="Photos"\nrecursive=true\n'
                            f'[[folders]]\nid="https://drive.google.com/drive/folders/{B}"\nremote="other"\n')
        remote, folders = load_config(Path(path))
        self.assertEqual(remote, "mydrive")
        self.assertEqual([f.id for f in folders], [A, B])
        self.assertTrue(folders[0].recursive)
        self.assertEqual(folders[1].remote, "other")

    def test_errors_are_one_clear_message(self):
        cases = {
            "unknown key": f'[[folders]]\nid="{A}"\nnmae="x"\n',
            "no id": '[[folders]]\nname="x"\n',
            "duplicate": f'[[folders]]\nid="{A}"\n[[folders]]\nid="{A}"\n',
            "bad remote": f'drive_remote="gdrive:"\n[[folders]]\nid="{A}"\n',
            "recursive type": f'[[folders]]\nid="{A}"\nrecursive="yes"\n',
            "unknown top-level": 'folderz = []\n',
            "broken toml": "[[folders]\n",
        }
        for label, text in cases.items():
            with self.subTest(label), self.assertRaises(ConfigError):
                load_config(Path(write_config(text)))


class Targets(unittest.TestCase):
    def targets(self, argv):
        return resolve_targets(parse_args(argv), Path(tempfile.gettempdir()))

    def test_config_folders_all_run_by_default(self):
        cfg = write_config(f'[[folders]]\nid="{A}"\nname="Photos"\nrecursive=true\n[[folders]]\nid="{B}"\n')
        t = self.targets(["--config", cfg])
        self.assertEqual([x.remote for x in t], [f"gdrive,root_folder_id={A}:", f"gdrive,root_folder_id={B}:"])
        self.assertEqual([x.recursive for x in t], [True, False])
        self.assertEqual(t[0].label, "Photos")

    def test_flag_is_a_one_off_but_reuses_config_name(self):
        cfg = write_config(f'[[folders]]\nid="{A}"\nname="Photos"\n[[folders]]\nid="{B}"\n')
        t = self.targets(["--config", cfg, "--folder-id", A])
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0].label, "Photos")

    def test_flag_works_without_any_config(self):
        t = self.targets(["--folder-id", A, "--folder-id", A, "--drive-remote", "work", "-R"])
        self.assertEqual([x.remote for x in t], [f"work,root_folder_id={A}:"])   # duplicate collapsed
        self.assertTrue(t[0].recursive)

    def test_plain_rclone_path_unchanged(self):
        t = self.targets(["gdrive:Photos"])
        self.assertEqual((t[0].remote, t[0].folder_id), ("gdrive:Photos", ""))

    def test_empty_config_is_an_error(self):
        with self.assertRaises(ConfigError):
            self.targets(["--config", write_config('drive_remote="gdrive"\n')])


class Fixes(unittest.TestCase):
    def test_file_does_not_collide_with_its_own_name(self):
        taken = {("p", "golden.jpg"): "<existing>"}
        self.assertEqual(pick_name("p", "golden", ".jpg", taken, owner="k", own_name="golden.jpg"), "golden.jpg")
        # ...but another file holding that name still forces a suffix
        self.assertEqual(pick_name("p", "golden", ".jpg", taken, owner="k", own_name="other.jpg"), "golden-2.jpg")

    def test_plain_path_work_folder_name_is_unchanged(self):   # existing saved progress must keep being found
        base = "gdrive:Photos"
        self.assertEqual(run_dir_for(Path("w"), base).name, f"gdrive_Photos-{hashlib.sha1(base.encode()).hexdigest()[:8]}")

    def test_id_work_folder_name_is_readable(self):
        self.assertTrue(run_dir_for(Path("w"), f"gdrive,root_folder_id={A}:").name.startswith(f"gdrive_id_{A[:12]}-"))

    def test_bad_folder_id_message_but_network_errors_stay_network(self):
        msg, net = classify_error("couldn't find root directory ID: googleapi: Error 404: File not found: x., notFound", "x")
        self.assertIn("folder ID not found", msg)
        msg, net = classify_error(f'Failed to create file system for "gdrive,root_folder_id={A}:": dial tcp: lookup x: no such host', "x")
        self.assertTrue(net)
        self.assertNotIn("folder ID", msg)

    def test_apply_hint_keeps_the_flags_that_change_what_it_acts_on(self):
        args = parse_args(["gdrive:Photos", "--target", "name", "-R", "--ext", "jpg"])
        cmd = apply_command(args, 7)
        for piece in ("gdrive:Photos", "--target name", "-R", "--ext jpg", "--apply", "--only-proposed", "--limit 7"):
            self.assertIn(piece, cmd)
        self.assertNotIn("--workdir", cmd)   # default values are left out

    def test_only_proposed_requires_apply(self):
        with self.assertRaises(SystemExit):
            parse_args(["gdrive:P", "--only-proposed"])


if __name__ == "__main__":
    unittest.main()
