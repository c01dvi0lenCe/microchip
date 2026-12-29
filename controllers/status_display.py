"""Fixed-height, scrollable status text; observations never resize adjacent controls."""
import tkinter as tk


class StatusDisplay(tk.Text):
    def __init__(self, parent, variable, lines=2, **colors):
        super().__init__(parent, height=lines, width=1, wrap='char', font='TkDefaultFont',
                         borderwidth=0, highlightthickness=0, padx=0, pady=0,
                         takefocus=False, undo=False, state='disabled', **colors)
        self._variable = variable
        self._value = None
        self._trace = variable.trace_add('write', self._refresh)
        self._refresh()

    def _refresh(self, *_):
        value = self._variable.get()
        if self._value == value:
            return
        self._value = value
        top = self.yview()[0]
        self.configure(state='normal')
        self.replace('1.0', 'end-1c', value)
        self.configure(state='disabled')
        self.yview_moveto(top)

    def destroy(self):
        self._variable.trace_remove('write', self._trace)
        super().destroy()
