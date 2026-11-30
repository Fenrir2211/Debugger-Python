"""Ядро отладчика и обмен сообщениями с рабочим потоком."""

import bdb
import importlib
import io
import linecache
import os
import sys
import sysconfig
import threading
import tokenize
import traceback
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path
from queue import Queue
from types import FrameType, ModuleType


@dataclass(frozen=True)
class FrameSnapshot:
    file: str
    line: int
    function: str
    variables: tuple[tuple[str, str], ...]


def short_repr(value: object) -> str:
    try:
        result = repr(value)
    except BaseException:
        return "<ошибка repr>"
    return result if len(result) <= 240 else result[:239] + "…"


class Output(io.TextIOBase):
    encoding = "utf-8"
    errors = "strict"

    def __init__(self, events: Queue, kind: str):
        super().__init__()
        self.events = events
        self.kind = kind

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if self.closed:
            raise ValueError("Поток вывода закрыт")
        if not isinstance(text, str):
            raise TypeError("Поток вывода принимает только строки")
        if text:
            self.events.put((self.kind, text))
        return len(text)


class DebugSession:
    """Команды принимает только рабочий поток, события читает GUI."""

    def __init__(self):
        self.events = Queue()
        self._commands = Queue()
        worker = threading.Thread(
            target=self._work, name="Debugger", daemon=True
        )
        worker.start()

    def send(self, command: str, *args) -> None:
        self._commands.put((command, args))

    def _work(self) -> None:
        ScriptDebugger(self._commands, self.events).serve()


class ScriptDebugger(bdb.Bdb):
    def __init__(self, commands: Queue, events: Queue):
        super().__init__()
        self.commands = commands
        self.events = events
        self.breakpoints: set[tuple[str, int]] = set()
        self.closing = False
        self.project: Path | None = None
        self.user_files: dict[str, bool] = {}
        self.internal_files = {
            self.canonic(str(Path(__file__).with_name(name)))
            for name in ("debugger.py", "gui.py", "main.py")
        }
        self.library_dirs = {
            Path(self.canonic(sysconfig.get_path(name)))
            for name in ("stdlib", "platstdlib", "purelib", "platlib")
        }

    def serve(self) -> None:
        try:
            while not self.closing:
                command, args = self.commands.get()
                if command == "start":
                    self.run_script(*args)
                elif command == "breakpoint":
                    self.change_breakpoint(*args)
                elif command == "close":
                    self.closing = True
        finally:
            # Реестр bdb общий для процесса. Убираем только свои точки.
            for filename, line in self.breakpoints:
                self.clear_break(filename, line)
            self.events.put(("closed", None))

    def change_breakpoint(
        self, file: str, line: int, enabled: bool | None
    ) -> None:
        try:
            filename = self.canonic(os.fspath(file))
            is_python_file = Path(filename).suffix.lower() == ".py"
            if type(line) is not int or line < 1 or not is_python_file:
                raise ValueError("Нужен положительный номер строки файла .py.")
            point = (filename, line)
            if enabled is None:
                enabled = point not in self.breakpoints
            if enabled and point not in self.breakpoints:
                if not Path(filename).is_file():
                    raise ValueError(f"Файл не найден: {filename}")
                linecache.checkcache(filename)
                error = self.set_break(filename, line)
                if error:
                    raise ValueError(f"Нет строки {line} в файле {filename}.")
                self.breakpoints.add(point)
            elif not enabled and point in self.breakpoints:
                self.clear_break(filename, line)
                self.breakpoints.remove(point)
        except (OSError, TypeError, ValueError) as error:
            self.events.put(("error", str(error)))
        finally:
            self.events.put(("breakpoints", tuple(sorted(self.breakpoints))))

    def is_user_file(self, filename: str) -> bool:
        if filename not in self.user_files:
            canonical = self.canonic(filename)
            path = Path(canonical)
            self.user_files[filename] = (
                self.project is not None
                and path.is_absolute()
                and canonical not in self.internal_files
                and path.is_relative_to(self.project)
                and not any(
                    path.is_relative_to(folder) for folder in self.library_dirs
                )
            )
        return self.user_files[filename]

    def trace_dispatch(self, frame: FrameType, event: str, arg):
        while not self.commands.empty():
            command, args = self.commands.get_nowait()
            self.handle_command(command, args)
        if (event != "line" or frame.f_lineno > 0) and self.is_user_file(
            frame.f_code.co_filename
        ):
            super().trace_dispatch(frame, event, arg)
        # bdb может отказаться трассировать новый кадр без точек. Сохраняем
        # события, чтобы принимать команды даже при пустом списке точек.
        return self.trace_dispatch

    def handle_command(self, command: str, args: tuple) -> None:
        if command == "breakpoint":
            self.change_breakpoint(*args)
        elif command in ("stop", "close"):
            self.closing = command == "close"
            self.set_quit()
            raise bdb.BdbQuit

    def user_line(self, frame: FrameType) -> None:
        stack, _ = self.get_stack(frame, None)
        # Во внешний поток уходят только строки и числа, без живых кадров.
        snapshots = tuple(
            FrameSnapshot(
                self.canonic(item.f_code.co_filename),
                line,
                item.f_code.co_name,
                tuple(
                    (name, short_repr(value))
                    for name, value in tuple(item.f_locals.items())
                    if name != "__builtins__"
                ),
            )
            for item, line in reversed(stack)
            if self.is_user_file(item.f_code.co_filename)
        )
        self.events.put(("paused", snapshots))
        while True:
            command, args = self.commands.get()
            if command == "continue":
                # Нижний кадр принадлежит ядру и исключён из шагов.
                # set_next на нём оставляет трассировку и точки активными.
                assert self.botframe is not None
                self.set_next(self.botframe)
            elif command == "step_into":
                self.set_step()
            elif command == "step_over":
                self.set_next(frame)
            else:
                self.handle_command(command, args)
                continue
            self.events.put(("running", None))
            return

    def run_script(self, file: str, arguments: tuple[str, ...]) -> None:
        self.events.put(("running", None))
        argv, path = sys.argv, sys.path
        stdout, stderr = sys.stdout, sys.stderr
        modules = sys.modules
        previous_modules = modules.copy()
        previous_trace = sys.gettrace()
        reason = "Программа завершена."
        try:
            filename = self.canonic(os.fspath(file))
            self.project = Path(filename).parent
            self.user_files.clear()
            with tokenize.open(filename) as source:
                code = compile(
                    source.read(), filename, "exec", dont_inherit=True
                )
            script = ModuleType("__main__")
            script.__file__ = filename
            script.__dict__["__cached__"] = None
            script.__loader__ = SourceFileLoader("__main__", filename)
            sys.argv = [filename, *arguments]
            sys.path = [str(self.project), *path]
            modules["__main__"] = script
            sys.stdout = Output(self.events, "stdout")
            sys.stderr = Output(self.events, "stderr")
            importlib.invalidate_caches()
            self.reset()
            sys.settrace(self.trace_dispatch)
            exec(code, script.__dict__)
        except bdb.BdbQuit:
            reason = "Сессия остановлена."
        except SystemExit as error:
            code_repr = short_repr(error.code)
            reason = f"Программа завершена (SystemExit {code_repr})."
        except BaseException as error:
            reason = "Программа завершена с ошибкой."
            script_traceback = error.__traceback__
            if script_traceback is not None:
                script_traceback = script_traceback.tb_next
            details = traceback.format_exception(
                type(error), error, script_traceback
            )
            self.events.put(("error", "".join(details)))
        finally:
            sys.settrace(previous_trace)
            sys.stdout, sys.stderr = stdout, stderr
            sys.argv, sys.path = argv, path
            sys.modules = modules
            # shortcut: общие модули в кэше, изоляция требует процесса.
            for name, module in modules.copy().items():
                if name == "__main__" or previous_modules.get(name) is module:
                    continue
                if isinstance(module, ModuleType):
                    location = vars(module).get("__file__")
                    if isinstance(location, str) and self.is_user_file(
                        location
                    ):
                        modules.pop(name, None)
                        if name in previous_modules:
                            modules[name] = previous_modules[name]
            if "__main__" in previous_modules:
                modules["__main__"] = previous_modules["__main__"]
            else:
                modules.pop("__main__", None)
            # bdb хранит ссылки на кадры до следующей команды или reset().
            self.reset()
            self.events.put(("finished", reason))
