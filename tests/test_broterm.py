"""Comprehensive unit tests and live GTK4/VTE4 smoke tests for BroTerm."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import tempfile
import unittest

SRC_PATH = Path(__file__).resolve().parent.parent / "src" / "broterm"


def load_broterm_module():
    loader = SourceFileLoader("broterm_mod", str(SRC_PATH))
    spec = spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = module_from_spec(spec)
    import sys
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


broterm = load_broterm_module()


class TestCwdTracking(unittest.TestCase):
    def test_cd_relative_quoted_and_chained(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "my folder"
            sub.mkdir()
            r1 = broterm.run_card_command_sync('cd "my folder" && pwd', tmp)
            self.assertEqual(r1.exit_code, 0)
            self.assertEqual(os.path.realpath(r1.cwd_after), os.path.realpath(str(sub)))

            # cd - returns to previous cwd
            r2 = broterm.run_card_command_sync("cd -", r1.cwd_after, prev_cwd=tmp)
            self.assertEqual(r2.exit_code, 0)
            self.assertEqual(os.path.realpath(r2.cwd_after), os.path.realpath(tmp))

    def test_cd_home(self) -> None:
        r = broterm.run_card_command_sync("cd ~", "/tmp")
        self.assertEqual(r.exit_code, 0)
        self.assertEqual(os.path.realpath(r.cwd_after), os.path.realpath(os.path.expanduser("~")))

    def test_nonzero_exit_still_preserves_cwd(self) -> None:
        r = broterm.run_card_command_sync("cd /tmp && false", os.path.expanduser("~"))
        self.assertEqual(r.exit_code, 1)
        self.assertEqual(os.path.realpath(r.cwd_after), os.path.realpath("/tmp"))


class TestInteractiveDetection(unittest.TestCase):
    def test_interactive_commands_detected(self) -> None:
        for cmd in (
            "sudo apt update",
            "nano /etc/hosts",
            "vim notes.txt",
            "htop",
            "ssh user@host",
            "LANG=C sudo dpkg -i foo.deb",
            "ls -la && less README.md",
            "man bash",
        ):
            self.assertTrue(broterm.needs_live_terminal(cmd), f"Expected interactive: {cmd}")

    def test_non_interactive_commands_stay_in_cards(self) -> None:
        for cmd in (
            "uname -a",
            "ls -la /tmp",
            "git status",
            "echo sudo is just text",
            "df -h",
        ):
            self.assertFalse(broterm.needs_live_terminal(cmd), f"Expected cards: {cmd}")


class TestAssistantBridge(unittest.TestCase):
    def test_write_last_run_and_cap_16kb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "last-run.json"
            big_output = "A" * 30000
            payload = broterm.write_last_run(
                command="echo big",
                cwd="/tmp",
                exit_code=0,
                elapsed_s=0.1234,
                output=big_output,
                path=out_path,
            )
            self.assertFalse(payload["redacted"])
            self.assertTrue(out_path.exists())
            saved = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["command"], "echo big")
            self.assertEqual(saved["exit_code"], 0)
            self.assertLessEqual(len(saved["output"].encode("utf-8")), broterm.MAX_LAST_RUN_BYTES)

    def test_redaction_for_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "last-run.json"
            for secret_cmd in (
                "passwd",
                "curl -H 'Authorization: Bearer supersecrettoken123'",
                "ANTHROPIC_API_KEY=sk-ant-123 ./run.sh",
                "export password=hunter2",
                "token=abc123 env",
            ):
                self.assertTrue(broterm.should_redact_command(secret_cmd))
                saved = broterm.write_last_run(
                    command=secret_cmd,
                    cwd="/tmp",
                    exit_code=0,
                    elapsed_s=0.01,
                    output="sensitive output",
                    path=out_path,
                )
                self.assertTrue(saved["redacted"])
                self.assertEqual(saved["command"], "[redacted]")
                self.assertEqual(saved["output"], "")


class TestQuickActionsAndSettings(unittest.TestCase):
    def test_quick_actions_parsing_and_malformed_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            self.assertEqual(broterm.load_quick_actions(missing), [])

            bad = Path(tmp) / "bad.json"
            bad.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(broterm.load_quick_actions(bad), [])

            good = Path(tmp) / "commands.json"
            good.write_text(
                json.dumps([
                    {"label": "Update", "command": "sudo apt update", "mode": "vte"},
                    {"label": "Disk", "command": "df -h", "mode": "cards"},
                    {"label": "BadMode", "command": "ls", "mode": "unknown"},
                    {"label": "", "command": "ignored"},
                ]),
                encoding="utf-8",
            )
            actions = broterm.load_quick_actions(good)
            self.assertEqual(len(actions), 3)
            self.assertEqual(actions[0].mode, "vte")
            self.assertEqual(actions[1].mode, "cards")
            self.assertEqual(actions[2].mode, "cards")

    def test_theme_settings_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "settings.json"
            self.assertEqual(broterm.load_settings(cfg)["theme"], "dark")
            self.assertTrue(broterm.save_settings({"theme": "light"}, cfg))
            self.assertEqual(broterm.load_settings(cfg)["theme"], "light")
            self.assertTrue(broterm.save_settings({"theme": "dark"}, cfg))
            self.assertEqual(broterm.load_settings(cfg)["theme"], "dark")


class TestSmartCtrlCAndHelpers(unittest.TestCase):
    def test_smart_ctrl_c_logic(self) -> None:
        self.assertEqual(broterm.decide_ctrl_c_action(has_selection=True, shift_held=False), "copy")
        self.assertEqual(broterm.decide_ctrl_c_action(has_selection=False, shift_held=False), "interrupt")
        self.assertEqual(broterm.decide_ctrl_c_action(has_selection=False, shift_held=True), "copy")
        self.assertEqual(broterm.decide_ctrl_c_action(has_selection=True, shift_held=True), "copy")

    def test_breadcrumbs_and_path_completion(self) -> None:
        crumbs = broterm.format_breadcrumbs("/home/demo/Stiahnuté/sub", home="/home/demo")
        self.assertEqual(
            crumbs,
            [
                ("Home", "/home/demo"),
                ("Stiahnuté", "/home/demo/Stiahnuté"),
                ("sub", "/home/demo/Stiahnuté/sub"),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "hello world.txt").write_text("hi", encoding="utf-8")
            completed = broterm.complete_path("cat hel", tmp)
            self.assertEqual(completed, "cat 'hello world.txt'")

    def test_linkify_output_markup(self) -> None:
        markup = broterm.linkify_output_markup("Visit https://github.com/tuxbros & check /tmp", "/")
        self.assertIn('<a href="https://github.com/tuxbros">https://github.com/tuxbros</a>', markup)
        self.assertIn('<a href="file:///tmp">/tmp</a>', markup)
        self.assertIn("&amp;", markup)


class TestLiveGtk4Vte4Smoke(unittest.TestCase):
    def test_live_window_theme_toggle_and_vte_tab(self) -> None:
        if not os.environ.get("DISPLAY"):
            self.skipTest("No DISPLAY available for live GTK4/VTE4 smoke test")
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        gi.require_version("Vte", "3.91")
        from gi.repository import GLib

        app = broterm.create_app(preview=True, theme_override="dark")
        checked = {"ok": False}

        def after_activate() -> bool:
            win = app.get_active_window()
            if win is not None:
                self.assertEqual(win.theme_key, "dark")
                self.assertGreaterEqual(win.tab_view.get_n_pages(), 2)
                win.apply_theme("light", persist=False)
                self.assertEqual(win.theme_key, "light")
                win.apply_theme("dark", persist=False)
                self.assertEqual(win.theme_key, "dark")
                checked["ok"] = True
                win.close()
            else:
                app.quit()
            return False

        GLib.timeout_add(450, after_activate)
        app.run([])
        self.assertTrue(checked["ok"])


class TestV101Features(unittest.TestCase):
    def test_relative_filename_linkify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "muscle.png").write_text("x", encoding="utf-8")
            abs_p = os.path.abspath(os.path.join(tmp, "muscle.png"))
            m = broterm.linkify_output_markup("muscle.png\ngrep: muscle.png: binary file matches", tmp)
            self.assertEqual(m.count('href="file://' + abs_p + '"'), 2)
            m2 = broterm.linkify_output_markup("ghost.png . .. total 48", tmp)
            self.assertNotIn("<a", m2)
            m3 = broterm.linkify_output_markup("see https://example.com/muscle.png", tmp)
            self.assertEqual(m3.count("<a"), 1)
            self.assertIn('href="https://example.com/muscle.png"', m3)
            m4 = broterm.linkify_output_markup("ends muscle.png.", tmp)
            self.assertIn(">muscle.png</a>.", m4)

    def test_builtins(self) -> None:
        self.assertEqual(broterm.parse_builtin("exit"), ("exit", 0))
        self.assertEqual(broterm.parse_builtin("exit 3"), ("exit", 3))
        self.assertEqual(broterm.parse_builtin(" clear "), ("clear", 0))
        self.assertIsNone(broterm.parse_builtin("exiting now"))
        self.assertIsNone(broterm.parse_builtin("clear && ls"))

    def test_pin_toggle_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "commands.json"
            self.assertTrue(broterm.toggle_pinned_action("df -h", path))
            self.assertTrue(broterm.toggle_pinned_action("sudo apt update", path))
            acts = broterm.load_quick_actions(path)
            self.assertEqual([(a.label, a.mode) for a in acts], [("df -h", "cards"), ("apt update", "vte")])
            self.assertTrue(broterm.is_pinned("df -h", path))
            self.assertFalse(broterm.toggle_pinned_action("df -h", path))
            self.assertEqual(len(broterm.load_quick_actions(path)), 1)

    def test_desktop_and_metainfo(self) -> None:
        root = SRC_PATH.parent.parent
        desk = (root / "data" / "broterm.desktop").read_text(encoding="utf-8")
        self.assertIn("StartupWMClass=" + broterm.APP_ID, desk)
        import xml.etree.ElementTree as ET
        tree = ET.parse(root / "data" / "org.tuxbros.BroTerm.metainfo.xml")
        self.assertEqual(tree.getroot().findtext("id"), broterm.APP_ID)
        self.assertEqual(tree.getroot().find("releases/release").get("version"), broterm.__version__)

    def test_live_clear_exit_and_pin_refresh(self) -> None:
        if not os.environ.get("DISPLAY"):
            self.skipTest("No DISPLAY")
        from gi.repository import GLib
        with tempfile.TemporaryDirectory() as tmp:
            old = broterm.QUICK_ACTIONS_PATH
            broterm.QUICK_ACTIONS_PATH = Path(tmp) / "commands.json"
            app = broterm.create_app(preview=False, theme_override="dark")
            res = {}

            def step() -> bool:
                win = app.get_active_window()
                tab = win.tab_view.get_nth_page(0).get_child()
                res["bar_before"] = tab.quick_bar.get_visible()
                tab._toggle_pin("uname -a")
                res["bar_pinned"] = tab.quick_bar.get_visible()
                tab._toggle_pin("uname -a")
                res["bar_unpinned"] = tab.quick_bar.get_visible()
                tab.empty_box.set_visible(False)
                tab.run_command("clear")
                res["cards_after_clear"] = tab.card_count()
                win.open_cards_tab()
                n = win.tab_view.get_n_pages()
                win.tab_view.get_nth_page(n - 1).get_child().run_command("exit")
                res["pages_after_exit"] = win.tab_view.get_n_pages()
                win.tab_view.get_nth_page(0).get_child().run_command("exit 0")
                return False

            GLib.timeout_add(400, step)
            app.run([])
            broterm.QUICK_ACTIONS_PATH = old
            self.assertEqual(res, {"bar_before": False, "bar_pinned": True, "bar_unpinned": False,
                                   "cards_after_clear": 0, "pages_after_exit": n_expected(res)})


def n_expected(res):
    return 1


if __name__ == "__main__":
    unittest.main()
