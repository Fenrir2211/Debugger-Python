"""Окно отладчика. Все вызовы Tk выполняются в основном потоке."""

import os
import shlex
import tkinter as tk
import tokenize
from pathlib import Path
from queue import Empty
from tkinter import filedialog, ttk

from debugger import DebugSession, FrameSnapshot


class DebuggerWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.session = DebugSession()
        self.main_file: str | None = None
        self.source_file: str | None = None
        self.state = "Idle"
        self.stop_pending = False
        self.closing = False
        self.points: set[tuple[str, int]] = set()
        self.marked_lines: set[int] = set()
        self.line_count = 0
        self.frames: tuple[FrameSnapshot, ...] = ()
        self.selected_frame: int | None = None

        root.title("Учебный отладчик Python")
        root.geometry("1120x760")
        root.minsize(850, 580)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        root.protocol("WM_DELETE_WINDOW", self.close)

        toolbar = ttk.Frame(root, padding=(10, 8))
        toolbar.grid(sticky="ew")
        toolbar.columnconfigure(2, weight=1)
        self.open_main = ttk.Button(toolbar, text="Open", command=self.choose_main)
        self.open_main.grid(row=0, column=0, padx=(0, 6))
        self.open_source = ttk.Button(
            toolbar, text="Открыть исходник…", command=self.choose_source
        )
        self.open_source.grid(row=0, column=1, padx=(0, 6))
        self.files = ttk.Combobox(toolbar, state="readonly")
        self.files.grid(row=0, column=2, sticky="ew")
        self.files.bind("<<ComboboxSelected>>", self.select_source)

        run_bar = ttk.Frame(toolbar)
        run_bar.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        ttk.Label(run_bar, text="Аргументы").pack(side="left", padx=(0, 6))
        self.arguments = ttk.Entry(run_bar)
        self.arguments.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.start_button = ttk.Button(run_bar, text="Start", command=self.start)
        self.start_button.pack(side="left", padx=(0, 4))
        self.step_buttons = []
        for label, command in (
            ("Continue", "continue"),
            ("Step Into", "step_into"),
            ("Step Over", "step_over"),
        ):
            button = ttk.Button(
                run_bar,
                text=label,
                command=lambda action=command: self.resume(action),
            )
            button.pack(side="left", padx=(0, 4))
            self.step_buttons.append(button)
        self.stop_button = ttk.Button(run_bar, text="Stop", command=self.stop)
        self.stop_button.pack(side="left")

        panes = ttk.Panedwindow(root, orient="vertical")
        panes.grid(row=1, column=0, sticky="nsew", padx=10)
        inspection = ttk.Panedwindow(panes, orient="horizontal")
        panes.add(inspection, weight=4)
        source_box = ttk.LabelFrame(inspection, text="Исходник", padding=4)
        inspection.add(source_box, weight=3)
        self.build_source(source_box)

        tables = ttk.Frame(inspection, padding=(6, 0, 0, 0))
        inspection.add(tables, weight=2)
        tables.columnconfigure(0, weight=1)
        for row in range(3):
            tables.rowconfigure(row, weight=1)
        stack_box = ttk.LabelFrame(tables, text="Стек вызовов", padding=4)
        stack_box.grid(row=0, column=0, sticky="nsew")
        self.stack = self.build_tree(
            stack_box,
            (
                ("function", "Функция", 125),
                ("file", "Файл", 270),
                ("line", "Строка", 65),
            ),
        )
        self.stack.bind("<<TreeviewSelect>>", self.select_frame)
        locals_box = ttk.LabelFrame(tables, text="Локальные переменные", padding=4)
        locals_box.grid(row=1, column=0, sticky="nsew", pady=4)
        self.locals = self.build_tree(
            locals_box,
            (
                ("name", "Имя", 130),
                ("value", "Значение", 330),
            ),
        )
        points_box = ttk.LabelFrame(tables, text="Точки останова", padding=4)
        points_box.grid(row=2, column=0, sticky="nsew")
        self.breakpoints = self.build_tree(
            points_box,
            (
                ("file", "Файл", 395),
                ("line", "Строка", 65),
            ),
        )
        self.breakpoints.bind("<<TreeviewSelect>>", self.update_controls)
        self.remove_button = ttk.Button(
            points_box,
            text="Удалить выбранную точку",
            command=self.remove_breakpoint,
        )
        self.remove_button.grid(row=2, column=0, sticky="w", pady=(4, 0))

        output_box = ttk.LabelFrame(
            panes, text="Вывод программы и сообщения", padding=4
        )
        panes.add(output_box, weight=1)
        output_box.columnconfigure(0, weight=1)
        output_box.rowconfigure(0, weight=1)
        self.output = tk.Text(
            output_box,
            font="TkFixedFont",
            height=6,
            wrap="word",
            state="disabled",
        )
        self.output.grid(row=0, column=0, sticky="nsew")
        output_scroll = ttk.Scrollbar(output_box, command=self.output.yview)
        output_scroll.grid(row=0, column=1, sticky="ns")
        self.output.configure(yscrollcommand=output_scroll.set)
        self.output.tag_configure("error", foreground="#a02020")
        self.output.tag_configure("stderr", foreground="#a02020")
        self.output.tag_configure("finished", foreground="#315a75")
        self.status = ttk.Label(root, padding=(10, 6))
        self.status.grid(row=2, column=0, sticky="ew")
        self.set_state("Idle", "Откройте главный файл .py")
        root.after(25, self.poll_events)

    # Создаёт область просмотра исходного кода,
    # нумерацию строк, подсветку и прокрутку.
    def build_source(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=1)
        options = {
            "font": "TkFixedFont",
            "state": "disabled",
            "wrap": "none",
            "borderwidth": 0,
            "highlightthickness": 0,
        }
        self.gutter = tk.Text(
            parent,
            width=5,
            padx=4,
            background="#edf2f7",
            takefocus=False,
            **options,
        )
        self.gutter.grid(row=0, column=0, sticky="ns")
        self.source = tk.Text(parent, width=55, padx=6, **options)
        self.source.grid(row=0, column=1, sticky="nsew")
        self.source.tag_configure("executing", background="#fff0b0")
        self.source.tag_configure("selected_frame", background="#e1efff")
        self.gutter.tag_configure("breakpoint", foreground="#b62424")
        self.gutter.tag_configure("executing", background="#ffe18a")
        vertical = ttk.Scrollbar(parent, command=self.source.yview)
        vertical.grid(row=0, column=2, sticky="ns")
        horizontal = ttk.Scrollbar(
            parent, orient="horizontal", command=self.source.xview
        )
        horizontal.grid(row=1, column=1, sticky="ew")
        self.source.configure(xscrollcommand=horizontal.set)

        def scroll(first, last):
            vertical.set(first, last)
            self.gutter.yview_moveto(first)

        self.source.configure(yscrollcommand=scroll)
        self.gutter.bind("<Button-1>", self.toggle_breakpoint)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.gutter.bind(sequence, self.scroll_gutter)

    # Создаёт таблицу с заданными столбцами
    # и полосами прокрутки.
    @staticmethod
    def build_tree(parent: ttk.Frame, columns: tuple) -> ttk.Treeview:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        tree = ttk.Treeview(
            parent,
            columns=[name for name, _, _ in columns],
            show="headings",
            height=4,
            selectmode="browse",
        )
        for name, title, width in columns:
            tree.heading(name, text=title)
            tree.column(name, width=width, stretch=False)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(parent, command=tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(parent, orient="horizontal", command=tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        return tree

    def choose_main(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self.root,
            title="Главный файл",
            filetypes=[("Python", "*.py")],
        )
        if filename and self.show_source(filename):
            self.main_file = self.source_file
            self.set_state("Idle", f"Главный файл: {self.main_file}")

    def choose_source(self) -> None:
        folder = Path(self.source_file).parent if self.source_file else Path.cwd()
        filename = filedialog.askopenfilename(
            parent=self.root,
            title="Исходник",
            initialdir=folder,
            filetypes=[("Python", "*.py")],
        )
        if filename:
            self.browse_source(filename)

    def select_source(self, _event=None) -> None:
        if not self.browse_source(self.files.get()):
            self.files.set(self.source_file or "")

    def browse_source(self, filename: str) -> bool:
        previous = self.source_file
        if not self.show_source(filename):
            return False
        if previous != self.source_file and self.selected_frame is not None:
            self.stack.selection_remove(*self.stack.selection())
            self.selected_frame = None
            self.locals.delete(*self.locals.get_children())
            self.redraw_markers()
        return True

    def show_source(self, filename: str, reload=False) -> bool:
        filename = os.path.normcase(os.path.abspath(filename))
        if filename != self.source_file or reload:
            try:
                with tokenize.open(filename) as file:
                    contents = file.read()
            except (OSError, SyntaxError, UnicodeError) as error:
                self.report_error(f"Не удалось открыть {filename}: {error}")
                return False
            displayed = contents.removesuffix("\n")
            self.line_count = displayed.count("\n") + 1 if contents else 0
            width = max(3, len(str(self.line_count)))
            numbers = "\n".join(
                f"  {line:>{width}}" for line in range(1, self.line_count + 1)
            )
            self.gutter.configure(width=width + 2)
            for widget, text in ((self.source, displayed), (self.gutter, numbers)):
                widget.configure(state="normal")
                widget.delete("1.0", "end")
                widget.insert("1.0", text)
                widget.configure(state="disabled")
                widget.yview_moveto(0)
            self.source.xview_moveto(0)
            self.source_file = filename
            self.marked_lines.clear()
            values = self.files["values"]
            if filename not in values:
                self.files.configure(values=(*values, filename))
        self.files.set(filename)
        self.redraw_markers()
        return True

    # Обрабатывает прокрутку колёсиком мыши
    # над панелью номеров строк
    def scroll_gutter(self, event) -> str:
        up = event.num == 4 or event.delta > 0
        self.source.yview_scroll(-3 if up else 3, "units")
        return "break"

    # Определяет номер строки по координатам нажатия
    # мыши и отправляет команду переключения точки останова
    def toggle_breakpoint(self, event) -> str:
        if self.source_file and not self.closing:
            index = self.gutter.index(f"@{event.x},{event.y}")
            line = int(index.split(".")[0])
            bounds = self.gutter.dlineinfo(index)
            if (
                bounds
                and bounds[1] <= event.y < bounds[1] + bounds[3]
                and 1 <= line <= self.line_count
            ):
                self.session.send("breakpoint", self.source_file, line, None)
        return "break"

    def remove_breakpoint(self) -> None:
        selected = self.breakpoints.selection()
        if selected:
            filename, line = self.breakpoints.item(selected[0], "values")
            self.session.send("breakpoint", filename, int(line), False)

    def show_breakpoints(self, points: tuple[tuple[str, int], ...]) -> None:
        self.points = set(points)
        self.breakpoints.delete(*self.breakpoints.get_children())
        for point in points:
            self.breakpoints.insert("", "end", values=point)
        self.redraw_markers()
        self.update_controls()

    def redraw_markers(self) -> None:
        marks = {
            line
            for file, line in self.points
            if file == self.source_file and 1 <= line <= self.line_count
        }
        self.gutter.configure(state="normal")
        for line in self.marked_lines ^ marks:
            start, end = f"{line}.0", f"{line}.1"
            text, tags = ("●", ("breakpoint",)) if line in marks else (" ", ())
            self.gutter.replace(start, end, text, tags)
        self.gutter.configure(state="disabled")
        self.marked_lines = marks
        for widget, tag in (
            (self.source, "executing"),
            (self.source, "selected_frame"),
            (self.gutter, "executing"),
        ):
            widget.tag_remove(tag, "1.0", "end")
        if self.selected_frame is not None:
            viewed = self.frames[self.selected_frame]
            if viewed.file == self.source_file:
                start, end = f"{viewed.line}.0", f"{viewed.line + 1}.0"
                self.source.tag_add("selected_frame", start, end)
        if self.frames:
            current = self.frames[0]
            if current.file == self.source_file:
                start, end = f"{current.line}.0", f"{current.line + 1}.0"
                for widget in (self.source, self.gutter):
                    widget.tag_add("executing", start, end)
                self.source.tag_raise("executing")
                self.gutter.tag_raise("breakpoint")

    def select_frame(self, _event=None) -> None:
        selected = self.stack.selection()
        if not selected or not self.frames:
            return
        index = int(selected[0])
        if index == self.selected_frame:
            return
        self.selected_frame = index
        frame = self.frames[index]
        self.locals.delete(*self.locals.get_children())
        for variable in frame.variables:
            self.locals.insert("", "end", values=variable)
        if self.show_source(frame.file):
            self.source.see(f"{frame.line}.0")

    def show_pause(self, frames: tuple[FrameSnapshot, ...]) -> None:
        self.clear_pause()
        self.frames = frames
        for index, frame in enumerate(frames):
            self.stack.insert(
                "",
                "end",
                iid=str(index),
                values=(frame.function, frame.file, frame.line),
            )
        self.stack.selection_set("0")
        self.select_frame()
        current = frames[0]
        self.set_state("Paused", f"{current.file}, строка {current.line}")

    def clear_pause(self) -> None:
        self.frames = ()
        self.selected_frame = None
        for tree in (self.stack, self.locals):
            tree.delete(*tree.get_children())
        self.redraw_markers()

    def start(self) -> None:
        if not self.main_file:
            return
        try:
            arguments = tuple(shlex.split(self.arguments.get()))
        except ValueError as error:
            self.report_error(f"Проверьте кавычки в аргументах: {error}")
            return
        if not self.show_source(self.main_file, reload=True):
            return
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")
        self.set_state("Running", self.main_file)
        self.session.send("start", self.main_file, arguments)

    def resume(self, command: str) -> None:
        self.clear_pause()
        self.set_state("Running", self.main_file or "")
        self.session.send(command)

    def stop(self) -> None:
        self.stop_pending = True
        self.set_state(self.state, "Запрошена остановка…")
        self.session.send("stop")

    def close(self) -> None:
        if not self.closing:
            self.closing = True
            self.set_state(self.state, "Остановка перед закрытием…")
            self.session.send("close")

    def set_state(self, state: str, message: str) -> None:
        self.state = state
        if self.closing:
            message = "Остановка перед закрытием…"
        elif self.stop_pending:
            message = "Запрошена остановка…"
        self.status.configure(text=f"{state}  |  {message}")
        self.update_controls()

    def update_controls(self, _event=None) -> None:
        idle = self.state in ("Idle", "Finished") and not self.closing
        active = not idle and not self.stop_pending and not self.closing
        can_step = active and self.state == "Paused"
        can_remove = bool(self.breakpoints.selection()) and not self.closing
        for widget, enabled in (
            (self.open_main, idle),
            (self.arguments, idle),
            (self.start_button, idle and self.main_file is not None),
            (self.stop_button, active),
            (self.remove_button, can_remove),
            (self.open_source, not self.closing),
            *((button, can_step) for button in self.step_buttons),
        ):
            widget.state(["!disabled"] if enabled else ["disabled"])
        self.files.configure(state="disabled" if self.closing else "readonly")

    def write_output(self, kind: str, text: str) -> None:
        follow = self.output.yview()[1] >= 0.999
        self.output.configure(state="normal")
        self.output.insert("end", text, kind)
        self.output.configure(state="disabled")
        if follow:
            self.output.see("end")

    def report_error(self, message: str) -> None:
        self.write_output("error", message.rstrip("\n") + "\n")
        self.set_state(self.state, "Ошибка. Подробности в панели вывода.")

    def poll_events(self) -> None:
        # Ограничиваем один проход, чтобы большой вывод не блокировал Tk.
        for _ in range(150):
            try:
                kind, payload = self.session.events.get_nowait()
            except Empty:
                break
            if kind == "running":
                self.set_state("Running", self.main_file or "")
            elif kind == "paused":
                self.show_pause(payload)
            elif kind == "breakpoints":
                self.show_breakpoints(payload)
            elif kind == "error":
                self.report_error(payload)
            elif kind == "finished":
                self.stop_pending = False
                self.clear_pause()
                self.write_output(kind, f"\n{payload}\n")
                self.set_state("Finished", payload)
            elif kind == "closed":
                self.root.destroy()
                return
            elif kind in ("stdout", "stderr"):
                self.write_output(kind, payload)
        self.root.after(25, self.poll_events)
