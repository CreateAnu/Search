"""Settings precedence, auto-detection, mode choice, prompts - the 'fewer commands' logic."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from describe_lib import runner
from describe_lib.cli import parse_args
from describe_lib.config import PROPOSED
from describe_lib.detect import detect_describer, parse_remotes, pick_ollama_model
from describe_lib.errors import ConfigError, NoFolders
from describe_lib.folders import load_config, resolve_targets, save_folder
from describe_lib.planner import make_plan
from describe_lib.settings import SETTINGS, apply_settings
from describe_lib.state import Record, StateStore, rec_key

A = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"


def cfg_file(text: str, name: str = "settings.toml") -> Path:
    d = Path(tempfile.mkdtemp())
    (d / name).write_text(text, encoding="utf-8")
    return d / name


def targets(argv, script_dir=None):
    return resolve_targets(parse_args(argv), script_dir or Path(tempfile.mkdtemp()), detect=lambda a: "Ddrive")


class Precedence(unittest.TestCase):
    def test_flag_beats_file_beats_default(self):
        path = cfg_file('batch_size = 25\ntarget = "name"\nretry_errors = false\n')
        args = parse_args(["--config", str(path), "--batch-size", "7", "Ddrive:P"])
        resolve_targets(args, path.parent)
        self.assertEqual(args.batch_size, 7)            # flag
        self.assertEqual(args.target, "name")           # file
        self.assertFalse(args.retry_errors)             # file
        self.assertEqual(args.max_words, 8)             # built-in default
        self.assertEqual(args.describer, "auto")        # built-in default

    def test_bool_flags_can_turn_a_file_setting_off(self):
        path = cfg_file("recursive = true\nretry_errors = true\n")
        args = parse_args(["--config", str(path), "--no-retry-errors", "--no-recursive", "Ddrive:P"])
        resolve_targets(args, path.parent)
        self.assertFalse(args.recursive)
        self.assertFalse(args.retry_errors)

    def test_transfers_follow_the_batch_size(self):
        args = parse_args(["Ddrive:P", "--batch-size", "5"])
        apply_settings(args, {}, Path("."))
        self.assertEqual(args.transfers, 5)
        args = parse_args(["Ddrive:P", "--batch-size", "60"])
        apply_settings(args, {}, Path("."))
        self.assertEqual(args.transfers, 16)

    def test_workdir_is_stable_not_where_you_happened_to_run_it(self):
        home = Path(tempfile.mkdtemp())
        args = parse_args(["Ddrive:P"])
        with mock.patch("describe_lib.settings.Path.cwd", return_value=Path(tempfile.mkdtemp())):
            apply_settings(args, {}, home)
        self.assertEqual(Path(args.workdir), home / "describe_rename_work")

    def test_old_workdir_in_current_folder_still_wins(self):
        cwd = Path(tempfile.mkdtemp())
        (cwd / "describe_rename_work").mkdir()
        args = parse_args(["Ddrive:P"])
        with mock.patch("describe_lib.settings.Path.cwd", return_value=cwd):
            apply_settings(args, {}, Path(tempfile.mkdtemp()))
        self.assertEqual(Path(args.workdir), cwd / "describe_rename_work")

    def test_bad_values_are_one_clear_message(self):
        for text in ("batch_size = 500", 'batch_size = "ten"', 'describer = "gpt"', "recursive = 1", "timeout = 1",
                     "bogus = 1"):
            with self.subTest(text), self.assertRaises(ConfigError):
                load_config(cfg_file(text))

    def test_paths_in_the_file_are_relative_to_the_file(self):
        path = cfg_file('context_file = "rules.md"\nworkdir = "work"\n')
        s = load_config(path).settings
        self.assertEqual(Path(s["context_file"]), path.parent / "rules.md")
        self.assertEqual(Path(s["workdir"]), path.parent / "work")

    def test_context_md_next_to_the_settings_is_picked_up(self):
        path = cfg_file("")
        (path.parent / "context.md").write_text("rules")
        t = targets(["--config", str(path), "Ddrive:P"])
        self.assertEqual(Path(t[0].base_context), path.parent / "context.md")

    def test_old_folders_toml_name_is_still_found(self):
        d = Path(tempfile.mkdtemp())
        (d / "folders.toml").write_text(f'[[folders]]\nid="{A}"\nname="Old"\n')
        self.assertEqual(targets([], d)[0].label, "Old")

    def test_every_setting_is_documented_in_the_example(self):
        text = (Path(__file__).resolve().parent.parent / "settings.example.toml").read_text(encoding="utf-8")
        for name in SETTINGS:
            self.assertIn(f"# {name} = ", text, f"{name} missing from settings.example.toml")


class NothingConfigured(unittest.TestCase):
    def test_no_folders_is_its_own_error(self):
        with self.assertRaises(NoFolders):
            targets([])

    def test_saving_a_folder_creates_a_loadable_file(self):
        path = Path(tempfile.mkdtemp()) / "settings.toml"
        save_folder(path, A, 'Nani\'s "photos"', template="# my template\n# batch_size = 10\n")
        save_folder(path, "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654")
        cfg = load_config(path)
        self.assertEqual([(f.id, f.name) for f in cfg.folders],
                         [(A, 'Nani\'s "photos"'), ("1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654", "")])
        self.assertIn("# my template", path.read_text(encoding="utf-8"))


class Detection(unittest.TestCase):
    def test_parse_remotes(self):
        text = "Ddrive:         drive\nlocal:  alias\nwork: drive\n"
        self.assertEqual(parse_remotes(text), [("Ddrive", "drive"), ("local", "alias"), ("work", "drive")])

    def test_ollama_model_choice_prefers_vision_models(self):
        self.assertEqual(pick_ollama_model(["nomic-embed-text:latest", "llama3.1:8b", "llava:latest"]), "llava:latest")
        self.assertEqual(pick_ollama_model(["llava:latest", "gemma4:e4b"]), "gemma4:e4b")   # better guess first
        self.assertEqual(pick_ollama_model(["llama3.1:8b"]), "")

    def test_model_server_detection(self):
        from tests.test_folders_and_fixes import OpenAIDescriberTest
        OpenAIDescriberTest.setUpClass()
        try:
            up = OpenAIDescriberTest.url
            down = "http://127.0.0.1:9"
            args = parse_args(["Ddrive:P"])
            args.api_url, args.ollama_url = up, down
            self.assertEqual(detect_describer(args), "openai")
            args.api_url, args.ollama_url = down + "/v1", up.replace("/v1", "")
            self.assertEqual(detect_describer(args), "ollama")
            args.ollama_url = down
            with self.assertRaises(ConfigError):
                detect_describer(args)
        finally:
            OpenAIDescriberTest.tearDownClass()


class Prompts(unittest.TestCase):
    def test_mode_choice(self):
        def mode(argv, tty):
            with mock.patch.object(runner, "interactive", return_value=tty):
                return runner.choose_mode(parse_args(argv))
        self.assertEqual(mode([], True), "guided")
        self.assertEqual(mode([], False), "preview")          # nobody to ask -> never write
        self.assertEqual(mode(["--yes"], False), "auto")
        self.assertEqual(mode(["--dry-run"], True), "preview")
        self.assertEqual(mode(["--apply"], False), "apply")

    def test_only_an_explicit_answer_counts(self):
        with mock.patch("builtins.input", side_effect=["", "maybe", "Y"]):
            self.assertEqual(runner.ask_batch(3, "description"), "y")
        with mock.patch("builtins.input", side_effect=["a"]):
            self.assertEqual(runner.ask_batch(3, "name"), "a")
        with mock.patch("builtins.input", side_effect=["quit"]):
            self.assertEqual(runner.ask_batch(3, "name"), "n")
        with mock.patch("builtins.input", side_effect=EOFError):
            self.assertEqual(runner.ask_batch(3, "name"), "n")


class Planning(unittest.TestCase):
    def setUp(self):
        self.state = StateStore(Path(tempfile.mkdtemp()) / "s.jsonl")
        self.entries = [{"Path": f"{n}.jpg", "Name": f"{n}.jpg", "Size": 1, "ModTime": "t"} for n in "abc"]
        self.state.put(Record("b", "a.jpg", "a.jpg", 1, "t", PROPOSED, description="old"))
        self.args = parse_args(["Ddrive:P"])
        apply_settings(self.args, {}, Path("."))

    def plan(self, **kw):
        for k, v in kw.items():
            setattr(self.args, k, v)
        return make_plan(self.entries, self.state, self.args, set())

    def test_plain_dry_run_skips_earlier_proposals(self):
        batch, skipped, _ = self.plan(apply=False)
        self.assertEqual([e["Path"] for e, _, _ in batch], ["b.jpg", "c.jpg"])
        self.assertIn("already proposed", skipped)

    def test_guided_preview_describes_them_again_so_you_see_what_you_approve(self):
        batch, _, _ = self.plan(apply=False, redo_proposals=True)
        self.assertEqual([(e["Path"], act) for e, act, _ in batch],
                         [("a.jpg", "process"), ("b.jpg", "process"), ("c.jpg", "process")])

    def test_apply_step_touches_exactly_the_reviewed_images(self):
        keys = {rec_key(self.entries[0])}
        batch, _, _ = self.plan(apply=True, only_proposed=True, only_keys=keys)
        self.assertEqual([(e["Path"], act) for e, act, _ in batch], [("a.jpg", "apply-proposal")])
