import os
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import ModuleType

from debugger import DebugSession


class DebuggerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sync = ModuleType("_pytask3_test_sync")
        self.sync.entered = threading.Event()
        self.sync.release = threading.Event()
        sys.modules[self.sync.__name__] = self.sync
        self.addCleanup(sys.modules.pop, self.sync.__name__, None)
        self.session = DebugSession()
        self.addCleanup(self.close_session)

    def close_session(self):
        self.sync.release.set()
        self.session.send("close")
        while self.session.events.get(timeout=5)[0] != "closed":
            pass

    def script(self, contents, name="program.py"):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(dedent(contents).lstrip("\n"), encoding="utf-8")
        return os.path.normcase(str(file))

    def event(self, expected):
        kind, payload = self.session.events.get(timeout=5)
        self.assertEqual(kind, expected, payload)
        return payload

    def pause(self, file, line):
        frames = self.event("paused")
        self.assertEqual((frames[0].file, frames[0].line), (file, line))
        return frames

    def start(self, file, *arguments):
        self.session.send("start", file, arguments)
        self.event("running")

    def resume(self, command="continue"):
        self.session.send(command)
        self.event("running")

    def breakpoint(self, file, line, enabled=True):
        self.session.send("breakpoint", file, line, enabled)
        points = self.event("breakpoints")
        self.assertEqual((file, line) in points, enabled)
        return points

    def finish(self, reason="Программа завершена."):
        messages = {}
        while True:
            event, payload = self.session.events.get(timeout=5)
            if event == "finished":
                self.assertEqual(payload, reason)
                return messages
            self.assertIn(event, ("stdout", "stderr", "error"), payload)
            messages[event] = messages.get(event, "") + payload

    def gated_script(self):
        return self.script("""
            from _pytask3_test_sync import entered, release
            def calculate():
                entered.set()
                release.wait()
                value = 42
                print(value)
            calculate()
        """)

    def test_first_line_multiple_breakpoints_and_removal_while_paused(self):
        file = self.script("value = 1\nvalue += 2\nvalue += 3\nprint(value)\n")
        self.breakpoint(file, 3)
        self.assertEqual(self.breakpoint(file, 4), ((file, 3), (file, 4)))
        self.start(file)
        self.pause(file, 1)
        self.resume()
        frames = self.pause(file, 3)
        self.assertEqual(dict(frames[0].variables)["value"], "3")
        self.breakpoint(file, 4, False)
        self.resume()
        self.assertEqual(self.finish(), {"stdout": "6\n"})

    def test_add_breakpoint_inside_running_frame_after_empty_continue(self):
        file = self.gated_script()
        self.start(file)
        self.pause(file, 1)
        self.resume()
        self.assertTrue(self.sync.entered.wait(timeout=5))
        self.session.send("breakpoint", file, 5, True)
        self.sync.release.set()
        self.assertEqual(self.event("breakpoints"), ((file, 5),))
        self.pause(file, 5)
        self.resume()
        self.assertEqual(self.finish(), {"stdout": "42\n"})

    def test_remove_last_breakpoint_during_execution(self):
        file = self.gated_script()
        self.breakpoint(file, 5)
        self.start(file)
        self.pause(file, 1)
        self.resume()
        self.assertTrue(self.sync.entered.wait(timeout=5))
        self.session.send("breakpoint", file, 5, False)
        self.sync.release.set()
        self.assertEqual(self.event("breakpoints"), ())
        self.assertEqual(self.finish(), {"stdout": "42\n"})

    def test_steps_and_snapshots_for_both_frames(self):
        file = self.script("""
            def double(number):
                doubled = number * 2
                return doubled
            base = 7
            first = double(base)
            second = double(first)
            print(second)
        """)
        self.breakpoint(file, 5)
        self.start(file)
        self.pause(file, 1)
        self.resume()
        self.pause(file, 5)
        self.resume("step_into")
        current, caller = self.pause(file, 2)
        self.assertEqual(current.function, "double")
        self.assertEqual(dict(current.variables), {"number": "7"})
        self.assertEqual(
            (caller.function, caller.file, caller.line), ("<module>", file, 5)
        )
        self.assertEqual(dict(caller.variables)["base"], "7")
        self.resume("step_over")
        self.pause(file, 3)
        self.resume("step_over")
        self.pause(file, 6)
        self.resume("step_over")
        self.pause(file, 7)
        self.resume()
        self.assertEqual(self.finish(), {"stdout": "28\n"})

    def test_imported_package_breakpoint_and_step_into(self):
        self.script("", "demo_package/__init__.py")
        helper = self.script("""
            def increment(value):
                result = value + 1
                return result
        """, "demo_package/helper.py")
        file = self.script("""
            from demo_package.helper import increment
            first = increment(1)
            second = increment(first)
            print(second)
        """)
        self.breakpoint(file, 2)
        self.breakpoint(helper, 3)
        self.start(file)
        self.pause(file, 1)
        self.resume()
        self.pause(file, 2)
        self.resume("step_into")
        self.pause(helper, 2)
        self.resume()
        self.pause(helper, 3)
        self.resume("step_over")
        self.pause(file, 3)
        self.resume("step_over")
        self.pause(helper, 3)
        self.resume()
        self.assertEqual(self.finish(), {"stdout": "3\n"})

    def test_argv_streams_and_fresh_local_import_on_restart(self):
        self.script("""
            count = 0
        """, "pytask3_counter.py")
        file = self.script("""
            import sys
            import __main__
            import pytask3_counter
            assert __main__.__dict__ is globals()
            assert __file__ == sys.argv[0]
            assert __cached__ is None
            pytask3_counter.count += 1
            print(sys.argv[1], pytask3_counter.count)
            print("stderr", file=sys.stderr)
        """)
        initial = (
            sys.argv, sys.path, sys.stdout, sys.stderr, sys.modules["__main__"]
        )
        for argument in ("two words", "again"):
            self.start(file, argument)
            self.pause(file, 1)
            self.resume()
            self.assertEqual(
                self.finish(),
                {"stdout": f"{argument} 1\n", "stderr": "stderr\n"},
            )
            restored = (
                sys.argv, sys.path, sys.stdout, sys.stderr,
                sys.modules["__main__"],
            )
            for before, after in zip(initial, restored):
                self.assertIs(before, after)
            self.assertNotIn("pytask3_counter", sys.modules)
        self.assertIn("debugger", sys.modules)

    def test_errors_and_system_exit(self):
        invalid = self.script("if True print('oops')\n", "syntax.py")
        self.start(invalid)
        messages = self.finish("Программа завершена с ошибкой.")
        self.assertIn("SyntaxError", messages["error"])
        self.assertIn(invalid, messages["error"])

        file = self.script("raise ValueError('example')\n")
        self.start(file)
        self.pause(file, 1)
        self.resume()
        messages = self.finish("Программа завершена с ошибкой.")
        self.assertIn("ValueError: example", messages["error"])
        self.assertIn(file, messages["error"])
        self.assertNotIn("in run_script", messages["error"])

        file = self.script("raise SystemExit(7)\n")
        self.start(file)
        self.pause(file, 1)
        self.resume()
        messages = self.finish("Программа завершена (SystemExit 7).")
        self.assertEqual(messages, {})

    def test_stop_while_paused_and_while_running(self):
        file = self.gated_script()
        self.start(file)
        self.pause(file, 1)
        self.session.send("stop")
        self.assertEqual(self.finish("Сессия остановлена."), {})

        self.start(file)
        self.pause(file, 1)
        self.resume()
        self.assertTrue(self.sync.entered.wait(timeout=5))
        self.session.send("stop")
        self.sync.release.set()
        self.assertEqual(self.finish("Сессия остановлена."), {})

    def test_validation_and_bounded_repr(self):
        file = self.script("""
            class Broken:
                def __repr__(self):
                    raise RuntimeError("broken")
            broken = Broken()
            large = "a" * 1000
            print("done")
        """)
        for line in (0, 1.5, 100):
            self.session.send("breakpoint", file, line, True)
            self.event("error")
            self.assertEqual(self.event("breakpoints"), ())
        self.session.send("breakpoint", str(self.root / "missing.py"), 1, True)
        self.event("error")
        self.assertEqual(self.event("breakpoints"), ())
        self.breakpoint(file, 6)
        self.start(file)
        self.pause(file, 1)
        self.resume()
        variables = dict(self.pause(file, 6)[0].variables)
        self.assertEqual(variables["broken"], "<ошибка repr>")
        self.assertEqual(len(variables["large"]), 240)
        self.resume()
        self.assertEqual(self.finish(), {"stdout": "done\n"})

    def test_script_without_executable_lines(self):
        file = self.script("# only a comment\n")
        self.start(file)
        self.assertEqual(self.finish(), {})
