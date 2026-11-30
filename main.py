import tkinter as tk

from gui import DebuggerWindow


def main() -> None:
    root = tk.Tk()
    DebuggerWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
