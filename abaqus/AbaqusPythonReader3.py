import tkinter as tk
from tkinter import ttk, filedialog, messagebox, colorchooser
from PIL import ImageTk, Image
from tkinter.scrolledtext import ScrolledText
import os
from typing import cast

class AbaqusPythonReader:
    def __init__(self, file_path=r"F:\CAE\tmp\abaqus.rpy", refresh_interval=100):
        self.file_path = file_path
        self.refresh_interval = refresh_interval

        self.font_name = "Times New Roman"
        self.font_size = 18
        self.font_weight = "normal"
        self.font_color = "black"
        self.highlight_color = "lightgray"

        self.last_size = 0
        self.old_highlight_start = None
        self.old_highlight_end = None

        # 创建主窗口
        self.root = tk.Tk()
        self.root.title("abaqus.rpy文件读取")

        # 图标路径
        icon_path = "../../gui/ico/ico2.png"
        if os.path.exists(icon_path):
            try:
                original_icon = Image.open(icon_path)
                resized_icon = original_icon.resize((32, 32), Image.Resampling.LANCZOS)
                icon = cast("_PhotoImageLike", ImageTk.PhotoImage(resized_icon))
                self.root.iconphoto(True, icon)
            except Exception:
                pass

        # 使用BooleanVar记录选项状态
        self.topmost_var = tk.BooleanVar(value=False)
        self.font_weight_var = tk.BooleanVar(value=False)
        self.paused_var = tk.BooleanVar(value=False)
        self.highlight_var = tk.BooleanVar(value=True)

        self.create_widgets()
        self.create_menu()
        self.bind_events()
        self.load_initial_file()
        self.text_widget.see('end')

        self.update_text()
        self.root.mainloop()

    def create_widgets(self):
        self.main_frame = ttk.Frame(self.root)
        self.main_frame.pack(fill='both', expand=True)

        self.text_widget = ScrolledText(
            self.main_frame,
            wrap='word',
            font=(self.font_name, self.font_size, self.font_weight),
            fg=self.font_color
        )
        self.text_widget.pack(fill='both', expand=True)
        self.text_widget.tag_config('highlight', background=self.highlight_color)

    def create_menu(self):
        self.menubar = tk.Menu(self.root)
        self.root.config(menu=self.menubar)

        file_menu = tk.Menu(self.menubar, tearoff=0)
        file_menu.add_command(label="选择rpy文件地址", command=self.open_rpy_file)
        self.menubar.add_cascade(label="文件", menu=file_menu)

        font_menu = tk.Menu(self.menubar, tearoff=0)
        self.font_size_var = tk.IntVar(value=self.font_size)
        font_size_menu = tk.Menu(font_menu, tearoff=0)
        for size in [12, 14, 16, 18, 20]:
            font_size_menu.add_radiobutton(
                label=str(size),
                variable=self.font_size_var,
                value=size,
                command=lambda: self.set_font_size(self.font_size_var.get())
            )
        font_menu.add_cascade(label="字体大小", menu=font_size_menu)

        self.font_family_var = tk.StringVar(value=self.font_name)
        font_family_menu = tk.Menu(font_menu, tearoff=0)
        for family in ["Times New Roman", "Arial", "Courier New"]:
            font_family_menu.add_radiobutton(
                label=family,
                variable=self.font_family_var,
                value=family,
                command=lambda: self.set_font_family(self.font_family_var.get())
            )
        font_menu.add_cascade(label="字体样式", menu=font_family_menu)

        font_menu.add_checkbutton(
            label="字体加粗",
            variable=self.font_weight_var,
            command=self.toggle_font_weight
        )
        font_menu.add_command(label="字体颜色", command=self.choose_font_color)
        font_menu.add_command(label="恢复默认", command=self.restore_defaults)
        self.menubar.add_cascade(label="字体", menu=font_menu)

        options_menu = tk.Menu(self.menubar, tearoff=0)
        options_menu.add_checkbutton(
            label="保持在最前",
            variable=self.topmost_var,
            command=self.toggle_topmost
        )
        options_menu.add_checkbutton(
            label="暂停刷新",
            variable=self.paused_var,
            command=self.toggle_pause
        )
        self.menubar.add_cascade(label="选项", menu=options_menu)

        highlight_menu = tk.Menu(self.menubar, tearoff=0)
        highlight_menu.add_checkbutton(
            label="启用高亮",
            variable=self.highlight_var,
            command=self.toggle_highlight
        )
        highlight_menu.add_command(label="设置高亮颜色", command=self.choose_highlight_color)
        self.menubar.add_cascade(label="高亮设置", menu=highlight_menu)

    def bind_events(self):
        tw = self.text_widget
        tw.bind('<Key>', self.on_key_press)
        tw.bind('<Control-v>', self.disable_event)
        tw.bind('<Button-2>', self.disable_event)
        tw.bind('<Button-1>', lambda e: tw.focus_set())
        tw.bind('<Control-c>', self.copy_selection)
        tw.bind('<<Copy>>', self.copy_selection)
        tw.bind('<Button-3>', self.show_context_menu)

        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="复制", command=lambda: tw.event_generate('<<Copy>>'))

    def load_initial_file(self):
        if os.path.exists(self.file_path):
            with open(self.file_path, 'r', encoding='mbcs', errors='replace') as f:
                content = f.read()
            self.text_widget.insert('end', content)
            self.last_size = os.path.getsize(self.file_path)

    def update_text(self):
        if self.paused_var.get():
            self.root.after(self.refresh_interval, self.update_text)
            return
        try:
            if os.path.exists(self.file_path):
                current_size = os.path.getsize(self.file_path)
                if current_size > self.last_size:
                    with open(self.file_path, 'rb') as f:
                        f.seek(self.last_size)
                        new_data = f.read()
                    new_content = new_data.decode('mbcs', errors='replace')
                    start = self.text_widget.index('end-1c')
                    self.text_widget.insert('end', new_content)
                    end = self.text_widget.index('end-1c')
                    if self.old_highlight_start and self.old_highlight_end:
                        self.text_widget.tag_remove('highlight', self.old_highlight_start, self.old_highlight_end)
                    if self.highlight_var.get():
                        self.text_widget.tag_add('highlight', start, end)
                        self.old_highlight_start, self.old_highlight_end = start, end
                    else:
                        self.old_highlight_start, self.old_highlight_end = None, None
                    self.text_widget.see('end')
                    self.last_size = current_size
                elif current_size < self.last_size:
                    with open(self.file_path, 'r', encoding='mbcs', errors='replace') as f:
                        content = f.read()
                    self.text_widget.delete('1.0', 'end')
                    self.text_widget.insert('end', content)
                    self.text_widget.tag_remove('highlight', '1.0', 'end')
                    self.old_highlight_start, self.old_highlight_end = None, None
                    self.last_size = current_size
        except Exception as e:
            print(f"读取文件出错: {e}")
        self.root.after(self.refresh_interval, self.update_text)

    def restore_defaults(self):
        self.font_name = "Times New Roman"
        self.font_size = 18
        self.font_weight = "normal"
        self.font_color = "black"
        self.font_family_var.set(self.font_name)
        self.font_size_var.set(self.font_size)
        self.font_weight_var.set(False)
        self.update_text_widget_font()

    def on_key_press(self, event):
        if (event.state & 0x4) and event.keysym.lower() == 'c':
            return
        return "break"

    def disable_event(self, event):
        return "break"

    def copy_selection(self, event=None):
        try:
            selection = self.text_widget.get(tk.SEL_FIRST, tk.SEL_LAST)
            self.root.clipboard_clear()
            self.root.clipboard_append(selection)
        except tk.TclError:
            pass

    def show_context_menu(self, event):
        self.context_menu.tk_popup(event.x_root, event.y_root)

    def open_rpy_file(self):
        path = filedialog.askopenfilename(
            title="选择rpy文件地址",
            filetypes=[("rpy文件","*.rpy"),("所有文件","*.*")]
        )
        if path:
            self.file_path = path
            self.last_size = 0
            if os.path.exists(path):
                with open(path, 'r', encoding='mbcs', errors='replace') as f:
                    content = f.read()
                self.text_widget.delete('1.0', 'end')
                self.text_widget.insert('end', content)
                self.old_highlight_start, self.old_highlight_end = None, None
                self.last_size = os.path.getsize(path)
            else:
                messagebox.showerror("错误", "选择的文件不存在！")

    def set_font_family(self, family):
        self.font_name = family
        self.update_text_widget_font()

    def set_font_size(self, size):
        self.font_size = size
        self.update_text_widget_font()

    def set_font_weight_mode(self, mode):
        self.font_weight = mode
        if mode == "normal":
            self.font_weight_var.set(False)
        self.update_text_widget_font()

    def choose_font_color(self):
        color = colorchooser.askcolor(title="选择字体颜色")
        if color[1]:
            self.font_color = color[1]
            self.update_text_widget_font()

    def update_text_widget_font(self):
        self.text_widget.configure(
            font=(self.font_name, self.font_size, self.font_weight),
            foreground=self.font_color
        )

    def toggle_topmost(self):
        self.root.attributes("-topmost", self.topmost_var.get())

    def toggle_pause(self):
        pass

    def toggle_font_weight(self):
        if self.font_weight_var.get():
            self.set_font_weight_mode("bold")
        else:
            self.set_font_weight_mode("normal")

    def toggle_highlight(self):
        if not self.highlight_var.get():
            self.text_widget.tag_remove('highlight', '1.0', 'end')
            self.old_highlight_start, self.old_highlight_end = None, None

    def choose_highlight_color(self):
        color = colorchooser.askcolor(title="选择高亮颜色")
        if color[1]:
            self.highlight_color = color[1]
            self.text_widget.tag_config('highlight', background=self.highlight_color)

if __name__ == "__main__":
    AbaqusPythonReader()
