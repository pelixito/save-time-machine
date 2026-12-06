from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import msvcrt
import os
import shutil
import stat
import tempfile
import tkinter as tk
import xml.etree.ElementTree as ET
from xml.parsers.expat import ExpatError
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from farm_editor import FarmEditor
from silksong_editor import SLOTS, SilksongEditor

SEASONS = {"spring": "Весна", "summer": "Лето", "fall": "Осень", "winter": "Зима"}
ARCHIVE = Path(os.environ["LOCALAPPDATA"]) / "SaveTimeMachine" / "Archive"
SDV_BASE = Path(os.environ["APPDATA"]) / "StardewValley" / "Saves"
SILK_BASE = Path.home() / "AppData/LocalLow/Team Cherry/Hollow Knight Silksong"
BACKGROUND = "#10151D"
PANEL = "#171F2A"
CONTROL = "#202C3A"
TEXT = "#EEF3FA"
MUTED = "#A6B7CC"
ACCENTS = {
    True: ("#B9E790", "#CFF3B1", "#334837"),
    False: ("#9FCBFF", "#C1DFFF", "#2B4563"),
}


@dataclass(frozen=True)
class Profile:
    title: str
    base: Path
    processes: tuple[str, ...]

    def valid(self, folder: Path) -> bool:
        if self.base == SDV_BASE:
            return (folder / folder.name).is_file() and (folder / "SaveGameInfo").is_file()
        return any((folder / f"user{slot}.dat").is_file() for slot in range(1, 5))

    def folder_label(self, data: Path, source_name: str) -> str:
        if self.base != SDV_BASE:
            return ""
        root = ET.parse(data / source_name).getroot()
        info = ET.parse(data / "SaveGameInfo").getroot()
        try:
            year = int(root.findtext("year", ""))
            season = root.findtext("currentSeason", "")
            season_name = SEASONS[season]
            day = int(root.findtext("dayOfMonth", ""))
        except (ValueError, KeyError):
            return "Игровая дата неизвестна"
        info_date = (
            info.findtext("yearForSaveGame"), info.findtext("seasonForSaveGame"),
            info.findtext("dayOfMonthForSaveGame"),
        )
        if all(value is not None for value in info_date):
            expected_date = (year, list(SEASONS).index(season), day)
            if tuple(int(value) for value in info_date) != expected_date:
                raise OSError("Файлы фермы пока относятся к разным игровым дням.")
        if year >= 1 and 1 <= day <= 28:
            return f"Год {year:02d} - {season_name} - День {day:02d}"
        return "Игровая дата неизвестна"


PROFILES = (
    Profile("Stardew Valley", SDV_BASE, ("stardew valley.exe", "stardewmoddingapi.exe")),
    Profile("Hollow Knight Silksong", SILK_BASE, ("hollow knight silksong.exe",)),
)


def plain_entry(path: Path) -> os.stat_result:
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Ссылка или точка подключения в папке: {path}")
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Ссылка в папке: {path}")
    return info


def files_at(folder: Path) -> dict[str, tuple[int, int]]:
    if not stat.S_ISDIR(plain_entry(folder).st_mode):
        raise ValueError("Выбранный путь должен быть папкой.")
    files = {}

    def visit(directory: Path) -> None:
        for path in directory.iterdir():
            if directory == folder and path.name.casefold() == "steam_autocloud.vdf":
                continue
            info = plain_entry(path)
            if stat.S_ISDIR(info.st_mode):
                visit(path)
            elif stat.S_ISREG(info.st_mode):
                files[path.relative_to(folder).as_posix()] = (info.st_size, info.st_mtime_ns)

    visit(folder)
    return files


def fingerprint(folder: Path, files: dict[str, tuple[int, int]]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8") + b"\0")
        with (folder / name).open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def copy_files(source: Path, target: Path, files: dict[str, tuple[int, int]]) -> None:
    target.mkdir()
    for name in files:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, dest)


def archive_for(profile: Profile, source: Path) -> Path:
    key = hashlib.sha256(os.path.normcase(str(source)).encode("utf-8")).hexdigest()[:12]
    return ARCHIVE / profile.title / f"{source.name}-{key}"


def versions_at(archive: Path) -> list[tuple[Path, dict]]:
    if not archive.is_dir():
        return []
    entries = []
    for path in archive.iterdir():
        if path.name.startswith(".") or not path.is_dir():
            continue
        try:
            metadata = json.loads((path / "version.json").read_text(encoding="utf-8"))
            entries.append((path, metadata))
        except (OSError, ValueError):
            continue
    return sorted(entries, key=lambda entry: entry[1]["created"], reverse=True)


def save_version_metadata(version: Path, metadata: dict) -> None:
    target = version / "version.json"
    temporary = version / ".version.tmp"
    temporary.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)


def farm_stats(version: Path, farm: str) -> tuple[int | None, int | None]:
    root = ET.parse(version / "files" / farm).getroot()

    def number(field: str) -> int | None:
        try:
            return int(root.findtext(field, ""))
        except ValueError:
            return None

    return number("player/money"), number("player/millisecondsPlayed")


def format_gold(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " з."


def format_playtime(milliseconds: int) -> str:
    hours, minutes = divmod(milliseconds // 60_000, 60)
    return f"{hours} ч {minutes:02d} мин"


def snapshot(profile: Profile, source: Path, expected: dict, reason: str, label: str = "") -> Path:
    archive = archive_for(profile, source)
    archive.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".copy-", dir=archive, ignore_cleanup_errors=True) as temp:
        staging = Path(temp) / "version"
        staging.mkdir()
        data = staging / "files"
        copy_files(source, data, expected)
        copied = fingerprint(data, files_at(data))
        if files_at(source) != expected or fingerprint(source, expected) != copied or files_at(source) != expected:
            raise OSError("Игра ещё записывает сейв. Копия будет сделана после окончания записи.")
        now = datetime.now().astimezone()
        day = profile.folder_label(data, source.name)
        timestamp = now.strftime("%Y-%m-%d_%H-%M-%S-%f")
        version = archive / (f"{day} [{timestamp}]" if day else timestamp)
        metadata = {"created": now.isoformat(), "day": day, "sha256": copied, "reason": reason, "label": label}
        save_version_metadata(staging, metadata)
        staging.rename(version)
    return version


def create_edited_version(
    profile: Profile, source: Path, original: Path, metadata: dict, changes: dict[str, int],
    slot: str | None = None,
) -> Path:
    if not changes:
        raise ValueError("Выбери изменения для копии.")
    if profile.base == SILK_BASE and slot not in SLOTS:
        raise ValueError("Выбери слот Silksong.")
    if profile.base == SDV_BASE and slot is not None:
        raise ValueError("У сохранения Stardew Valley нет слота Silksong.")
    archive = archive_for(profile, source)
    if original.parent != archive:
        raise ValueError("Копия принадлежит другому профилю.")
    original_data = original / "files"
    with tempfile.TemporaryDirectory(prefix=".edit-", dir=archive, ignore_cleanup_errors=True) as temp:
        staging = Path(temp) / "version"
        staging.mkdir()
        data = staging / "files"
        copy_files(original_data, data, files_at(original_data))
        if fingerprint(data, files_at(data)) != metadata["sha256"]:
            raise ValueError("Контрольная сумма исходной копии не совпадает.")
        editor = FarmEditor(data, source.name) if slot is None else SilksongEditor(data, slot)
        if changes.keys() - editor.fields.keys():
            raise ValueError("В копии нет выбранного поля.")
        if all(editor.fields[key].original == amount for key, amount in changes.items()):
            raise ValueError("Значения не изменились.")
        editor.write(data, changes)
        day = profile.folder_label(data, source.name)
        now = datetime.now().astimezone()
        timestamp = now.strftime("%Y-%m-%d_%H-%M-%S-%f")
        version = archive / (f"{day} [{timestamp}]" if day else timestamp)
        edited_metadata = {
            "created": now.isoformat(),
            "day": day,
            "sha256": fingerprint(data, files_at(data)),
            "reason": "Редактор",
            "label": "Изменено вручную",
            "edited_from": original.name,
        }
        if slot is not None:
            edited_metadata["silksong_slot"] = slot
            edited_metadata["label"] = f"Изменено вручную · слот {slot}"
        save_version_metadata(staging, edited_metadata)
        staging.rename(version)
    return version


def game_running(profile: Profile) -> bool:
    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD),
            ("process_id", wintypes.DWORD), ("default_heap_id", ctypes.c_size_t),
            ("module_id", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent_id", wintypes.DWORD), ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD), ("exe", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    first, following = kernel.Process32FirstW, kernel.Process32NextW
    for read in (first, following):
        read.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        read.restype = wintypes.BOOL

    snapshot_handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot_handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
    try:
        found = first(snapshot_handle, ctypes.byref(entry))
        while found:
            if entry.exe.casefold() in profile.processes:
                return True
            found = following(snapshot_handle, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
        return False
    finally:
        kernel.CloseHandle(snapshot_handle)


def restore(profile: Profile, source: Path, version: Path, metadata: dict) -> None:
    if game_running(profile):
        raise ValueError("Закрой игру перед восстановлением.")
    data = version / "files"
    archived_files = files_at(data)
    if not archived_files or fingerprint(data, archived_files) != metadata["sha256"]:
        raise ValueError("Архив повреждён. Текущий сейв остался на месте.")

    slot = metadata.get("silksong_slot") if profile.base == SILK_BASE else None
    slot_file = None
    if slot is not None:
        slot_file = SLOTS.get(slot)
        if slot_file not in archived_files or not (source / slot_file).is_file():
            raise ValueError("Для восстановления нужен существующий слот Silksong.")
    previous = files_at(source)
    recovery = snapshot(profile, source, previous, "Перед откатом")
    if slot_file:
        recovery_metadata = json.loads((recovery / "version.json").read_text(encoding="utf-8"))
        save_version_metadata(recovery, {**recovery_metadata, "silksong_slot": slot, "label": f"Слот {slot}"})
    staging = Path(tempfile.mkdtemp(prefix=".save-time-machine-", dir=source.parent))
    old = staging / "original"
    keep_staging = False
    try:
        replacement = staging / "replacement"
        copy_files(data, replacement, archived_files)
        if fingerprint(replacement, files_at(replacement)) != metadata["sha256"]:
            raise OSError("Не удалось проверить подготовленную копию.")
        cloud_metadata = source / "steam_autocloud.vdf"
        if not slot_file and cloud_metadata.is_file():
            plain_entry(cloud_metadata)
            shutil.copy2(cloud_metadata, replacement / cloud_metadata.name)
        if game_running(profile) or files_at(source) != previous:
            raise ValueError("Игра или синхронизация изменила сейв. Повтори после её завершения.")
        if slot_file:
            (replacement / slot_file).replace(source / slot_file)
            return
        source.rename(old)
        try:
            replacement.rename(source)
        except OSError:
            try:
                old.rename(source)
            except OSError as error:
                keep_staging = True
                raise OSError(f"Исходная папка: {old}\nКопия перед откатом: {recovery}") from error
            raise
    finally:
        if not keep_staging:
            shutil.rmtree(staging, ignore_errors=True)


class App:
    def __init__(self, window: tk.Tk) -> None:
        self.window = window
        self.sources: dict[str, Path] = {}
        self.source: Path | None = None
        self.observed: dict | None = None
        self.archived: dict | None = None
        self.versions: dict[str, tuple[Path, dict]] = {}
        self.game = tk.StringVar(value=PROFILES[0].title)
        self.selection = tk.StringVar()
        self.status = tk.StringVar()
        self.profile_title = tk.StringVar()
        self.version_count = tk.StringVar()
        self.auto = tk.BooleanVar(value=True)
        window.title("Машина времени для сейвов")
        window.geometry("1060x655")
        window.minsize(900, 520)
        window.configure(background=BACKGROUND)
        self.style = ttk.Style(window)
        self.style.theme_use("clam")
        self.configure_styles()

        sidebar = ttk.Frame(window, style="Panel.TFrame", padding=(22, 26))
        sidebar.pack(side="left", fill="y")
        ttk.Label(sidebar, text="Машина времени\nдля сейвов", style="Brand.TLabel").pack(anchor="w", pady=(0, 30))
        ttk.Label(sidebar, text="Игра", style="Field.TLabel").pack(anchor="w", pady=(0, 5))
        game = ttk.Combobox(sidebar, textvariable=self.game, values=[p.title for p in PROFILES], state="readonly", width=23)
        game.pack(fill="x")
        game.bind("<<ComboboxSelected>>", self.scan)
        ttk.Label(sidebar, textvariable=self.profile_title, style="Field.TLabel").pack(anchor="w", pady=(18, 5))
        self.selector = ttk.Combobox(sidebar, textvariable=self.selection, state="readonly", width=23)
        self.selector.pack(fill="x")
        self.selector.bind("<<ComboboxSelected>>", self.select)
        ttk.Button(sidebar, text="Найти сейвы", command=self.scan).pack(fill="x", pady=(10, 4))
        ttk.Button(sidebar, text="Выбрать папку…", command=self.browse).pack(fill="x")
        ttk.Checkbutton(sidebar, text="Автокопии", variable=self.auto).pack(anchor="w", pady=(22, 3))
        ttk.Label(sidebar, text="Пока открыто приложение", style="Field.TLabel").pack(anchor="w")
        self.open_button = ttk.Button(sidebar, text="Открыть архив", command=self.open_archive)
        self.open_button.pack(side="bottom", fill="x")

        content = ttk.Frame(window, padding=(28, 26, 28, 20))
        content.pack(fill="both", expand=True)
        header = ttk.Frame(content)
        header.pack(fill="x", pady=(0, 18))
        ttk.Label(header, text="История сохранений", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, textvariable=self.version_count, style="Muted.TLabel").pack(side="left", pady=(8, 0))
        self.copy_button = ttk.Button(header, text="＋  Сделать копию…", style="Accent.TButton", command=self.manual)
        self.copy_button.pack(side="right")
        table = ttk.Frame(content, style="Panel.TFrame")
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            table, columns=("label", "day", "created", "reason"),
            show="headings", selectmode="extended", height=5,
        )
        for key, title, width in (
            ("label", "Метка", 133), ("day", "Игровой день", 158),
            ("created", "Дата и время", 138), ("reason", "Как создана", 112),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=width, anchor="w")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.empty_state = ttk.Label(table, style="Field.TLabel", justify="center")
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())

        actions = ttk.Frame(content)
        actions.pack(fill="x", pady=(12, 4))
        self.restore_button = ttk.Button(actions, text="Восстановить", command=self.rollback)
        self.restore_button.pack(side="right")
        self.label_button = ttk.Button(actions, text="Изменить метку…", command=self.edit_label)
        self.label_button.pack(side="left")
        self.pin_button = ttk.Button(actions, text="Закрепить", command=self.toggle_pin)
        self.pin_button.pack(side="left", padx=8)
        self.compare_button = ttk.Button(actions, text="Сравнить две копии", command=self.compare)
        self.compare_button.pack(side="left")
        self.edit_button = ttk.Button(header, text="Редактировать копию", command=self.edit_copy)
        self.edit_button.pack(side="right", padx=(0, 8))
        self.compare_hint = ttk.Label(content, text="Для сравнения выбери две строки через Ctrl", style="Muted.TLabel")
        self.compare_hint.pack(anchor="w", pady=(3, 0))
        self.status_separator = ttk.Separator(content)
        self.status_separator.pack(fill="x", pady=(12, 9))
        ttk.Label(content, textvariable=self.status, style="Muted.TLabel", wraplength=565).pack(anchor="w")
        self.scan()
        window.after(1500, self.poll)

    def configure_styles(self) -> None:
        style = self.style
        style.configure(".", font=("Segoe UI", 10), background=BACKGROUND, foreground=TEXT, bordercolor=CONTROL)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Title.TLabel", font=("Segoe UI", 26, "bold"))
        style.configure("Brand.TLabel", background=PANEL, font=("Segoe UI", 18, "bold"))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Field.TLabel", background=PANEL, foreground=MUTED)
        style.configure("TButton", background=CONTROL, foreground=TEXT, padding=(11, 8), focusthickness=2)
        style.map("TButton", background=[("disabled", PANEL), ("active", "#324359")],
                  foreground=[("disabled", "#7D8AA0")])
        style.configure("Accent.TButton", padding=(15, 9), font=("Segoe UI", 10, "bold"))
        style.configure("TCheckbutton", background=PANEL, indicatorbackground=CONTROL, indicatorforeground=TEXT)
        style.map("TCheckbutton", background=[("active", PANEL)])
        style.configure("TCombobox", padding=6, arrowsize=13, arrowcolor=TEXT, fieldbackground=CONTROL)
        style.map("TCombobox", fieldbackground=[("readonly", CONTROL)], foreground=[("readonly", TEXT)],
                  selectbackground=[("readonly", CONTROL)], selectforeground=[("readonly", TEXT)])
        self.window.option_add("*TCombobox*Listbox.background", CONTROL)
        self.window.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.window.option_add("*TCombobox*Listbox.selectBackground", "#324359")
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, rowheight=39)
        style.configure("Treeview.Heading", background=CONTROL, foreground=MUTED, padding=(9, 8),
                        font=("Segoe UI", 10, "bold"))
        style.map("Treeview.Heading", background=[("active", CONTROL)])
        style.configure("Vertical.TScrollbar", background=CONTROL, troughcolor=PANEL, arrowcolor=MUTED)

    def apply_accent(self, is_farm: bool) -> str:
        accent, hover, selection = ACCENTS[is_farm]
        self.style.configure("Accent.TButton", background=accent, foreground=BACKGROUND)
        self.style.map("Accent.TButton",
                       background=[("disabled", CONTROL), ("active", hover), ("!disabled", accent)],
                       foreground=[("disabled", "#7D8AA0"), ("!disabled", BACKGROUND)])
        self.style.map("Treeview", background=[("selected", selection)], foreground=[("selected", TEXT)])
        self.style.map("TCheckbutton", indicatorbackground=[("selected", accent)],
                       indicatorforeground=[("selected", BACKGROUND)])
        return accent

    @property
    def profile(self) -> Profile:
        return next(profile for profile in PROFILES if profile.title == self.game.get())

    def scan(self, _event=None) -> None:
        base = self.profile.base
        try:
            self.sources = {
                path.name: path.resolve() for path in sorted(base.iterdir())
                if path.is_dir() and not path.name.startswith(".") and self.profile.valid(path)
            } if base.is_dir() else {}
            self.selector.configure(values=list(self.sources))
            self.selection.set(next(iter(self.sources), ""))
            self.select()
        except (OSError, ValueError) as error:
            self.status.set(str(error))

    def browse(self) -> None:
        chosen = filedialog.askdirectory(title="Укажи папку фермы или профиля с файлами сохранения")
        if not chosen:
            return
        path = Path(chosen).resolve()
        if not self.profile.valid(path):
            messagebox.showerror("Сейв не найден", "Выбери папку конкретной фермы или профиля выбранной игры.")
            return
        self.sources[str(path)] = path
        self.selector.configure(values=list(self.sources))
        self.selection.set(str(path))
        self.select()

    def select(self, _event=None) -> None:
        self.source = self.sources.get(self.selection.get())
        self.observed = self.archived = None
        self.tree.selection_remove(*self.tree.selection())
        self.refresh()
        self.status.set("Слежу за выбранной папкой." if self.source else "Сейвы не найдены. Укажи папку вручную или сохранись в игре.")

    def refresh(self) -> None:
        is_farm = self.profile.base == SDV_BASE
        accent = self.apply_accent(is_farm)
        self.profile_title.set("Ферма" if is_farm else "Профиль")
        columns = ("label", "day", "created", "reason") if is_farm else ("label", "created", "reason")
        self.tree.configure(displaycolumns=columns)
        if is_farm:
            self.compare_button.pack(side="left")
            self.compare_hint.pack(anchor="w", pady=(3, 0), before=self.status_separator)
        else:
            self.compare_button.pack_forget()
            self.compare_hint.pack_forget()
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        entries = versions_at(archive_for(self.profile, self.source)) if self.source else []
        self.versions = {path.name: (path, metadata) for path, metadata in entries}
        self.version_count.set(f"Версий в архиве: {len(entries)}")
        self.tree.tag_configure("alternate", background="#1B2531")
        self.tree.tag_configure("pinned", foreground=accent)
        ordered = sorted(entries, key=lambda entry: bool(entry[1].get("pinned")), reverse=True)
        for index, (path, metadata) in enumerate(ordered):
            created = datetime.fromisoformat(metadata["created"]).astimezone().strftime("%d.%m.%Y %H:%M:%S")
            label = metadata.get("label") or "—"
            if metadata.get("pinned"):
                label = f"★ {label}"
            tags = ("alternate",) if index % 2 else ()
            if metadata.get("pinned"):
                tags += ("pinned",)
            self.tree.insert("", "end", iid=path.name, tags=tags,
                             values=(label, metadata["day"], created, metadata["reason"]))
        if entries:
            self.empty_state.place_forget()
        else:
            self.empty_state.configure(text="Здесь появятся копии сохранений." if self.source else "Выбери папку с сохранениями.")
            self.empty_state.place(relx=0.5, rely=0.5, anchor="center")
        self.tree.selection_set(*(item for item in selected if item in self.versions))
        self.update_buttons()

    def update_buttons(self) -> None:
        selected = self.tree.selection()
        single = len(selected) == 1 and selected[0] in self.versions
        self.copy_button.configure(state="normal" if self.source else "disabled")
        self.open_button.configure(state="normal" if self.source else "disabled")
        for button in (self.restore_button, self.label_button, self.pin_button):
            button.configure(state="normal" if single else "disabled")
        pinned = single and self.versions[selected[0]][1].get("pinned")
        self.pin_button.configure(text="Открепить" if pinned else "Закрепить")
        self.compare_button.configure(state="normal" if len(selected) == 2 and self.profile.base == SDV_BASE else "disabled")
        self.edit_button.configure(state="normal" if single else "disabled")

    def poll(self) -> None:
        try:
            if self.source and self.auto.get() and self.profile.valid(self.source):
                current = files_at(self.source)
                if current != self.observed:
                    self.observed = current
                elif current != self.archived:
                    self.create_copy(current, "Авто")
        except (OSError, ValueError, ET.ParseError) as error:
            self.status.set(f"Автокопия ожидает: {error}")
        finally:
            self.window.after(1500, self.poll)

    def create_copy(self, current: dict, reason: str, label: str = "") -> None:
        assert self.source is not None
        if not self.profile.valid(self.source):
            raise ValueError("Не хватает файлов сохранения.")
        current_hash = fingerprint(self.source, current)
        if files_at(self.source) != current:
            raise OSError("Сейв меняется, попробуй через несколько секунд.")
        latest = next((entry for entry in self.versions.values() if not entry[1].get("edited_from")), None)
        if latest and current_hash == latest[1]["sha256"]:
            if label:
                path, metadata = latest
                save_version_metadata(path, {**metadata, "label": label})
                self.refresh()
                self.tree.selection_set(path.name)
            self.status.set("Метка сохранена." if label else "Текущая версия уже есть в архиве.")
        else:
            version = snapshot(self.profile, self.source, current, reason, label)
            self.refresh()
            if reason == "Вручную" or not self.tree.selection():
                self.tree.selection_set(version.name)
            self.status.set(f"Копия готова · {version.name}")
        self.archived = self.observed = current

    def manual(self) -> None:
        try:
            if self.source:
                label = simpledialog.askstring("Сделать копию", "Метка (можно оставить пустой)", parent=self.window)
                if label is not None:
                    self.create_copy(files_at(self.source), "Вручную", label.strip())
        except (OSError, ValueError, ET.ParseError) as error:
            messagebox.showerror("Ошибка копирования", str(error))

    def edit_label(self) -> None:
        selected = self.tree.selection()
        if len(selected) != 1:
            return
        version, metadata = self.versions[selected[0]]
        label = simpledialog.askstring(
            "Изменить метку", "Название копии", initialvalue=metadata.get("label", ""), parent=self.window,
        )
        if label is not None:
            self.update_metadata(version, {**metadata, "label": label.strip()})

    def toggle_pin(self) -> None:
        selected = self.tree.selection()
        if len(selected) == 1:
            version, metadata = self.versions[selected[0]]
            self.update_metadata(version, {**metadata, "pinned": not metadata.get("pinned")})

    def update_metadata(self, version: Path, metadata: dict) -> None:
        try:
            save_version_metadata(version, metadata)
            self.refresh()
        except OSError as error:
            messagebox.showerror("Не удалось обновить копию", str(error))

    def compare(self) -> None:
        selected = self.tree.selection()
        if self.source is None or self.profile.base != SDV_BASE or len(selected) != 2:
            return
        entries = sorted((self.versions[item] for item in selected), key=lambda entry: entry[1]["created"])
        lines = []
        amounts = []
        try:
            for heading, (version, metadata) in zip(("Раньше", "Позже"), entries):
                money, playtime = farm_stats(version, self.source.name)
                amounts.append(money)
                label = metadata.get("label") or metadata["day"]
                lines.extend((
                    f"{heading} · {label}",
                    f"Игровой день: {metadata['day']}",
                    f"Деньги: {format_gold(money) if money is not None else 'нет данных'}",
                    f"Наиграно: {format_playtime(playtime) if playtime is not None else 'нет данных'}",
                    "",
                ))
        except (OSError, ET.ParseError) as error:
            messagebox.showerror("Не удалось прочитать копию", str(error))
            return
        earlier, later = amounts
        if earlier is not None and later is not None:
            delta = later - earlier
            sign = "+" if delta > 0 else "−" if delta < 0 else ""
            lines.append(f"Изменение денег: {sign}{format_gold(abs(delta))}")
        messagebox.showinfo("Сравнение копий", "\n".join(lines), parent=self.window)

    def edit_copy(self) -> None:
        selected = self.tree.selection()
        if self.source is None or len(selected) != 1:
            return
        profile, source = self.profile, self.source
        version, metadata = self.versions[selected[0]]
        slot = None
        try:
            data = version / "files"
            if profile.base == SDV_BASE:
                fields = FarmEditor(data, source.name).fields
            else:
                slots = [number for number, name in SLOTS.items() if (data / name).is_file()]
                if not slots:
                    raise ValueError("В этой копии нет слотов Silksong.")
                default = metadata.get("silksong_slot")
                if default not in slots:
                    default = slots[0]
                chosen = simpledialog.askinteger(
                    "Выбрать слот Silksong", f"Доступные слоты: {', '.join(slots)}",
                    parent=self.window, initialvalue=int(default), minvalue=1, maxvalue=4,
                )
                if chosen is None:
                    return
                slot = str(chosen)
                if slot not in slots:
                    raise ValueError("В этой копии нет выбранного слота.")
                fields = SilksongEditor(data, slot).fields
            if not fields:
                raise ValueError("В этой копии нет поддерживаемых ресурсов для редактирования.")
        except (OSError, ValueError, ExpatError) as error:
            messagebox.showerror("Не удалось открыть редактор", str(error), parent=self.window)
            return
        options = {key: (field.label, field.original, field.minimum, field.maximum) for key, field in fields.items()}
        del fields
        dialog = tk.Toplevel(self.window)
        dialog.title(f"Редактор копии · {profile.title}" + (f" · Слот {slot}" if slot else ""))
        dialog.transient(self.window)
        dialog.geometry("570x475")
        dialog.minsize(480, 380)
        panel = ttk.Frame(dialog, padding=18)
        panel.pack(fill="both", expand=True)
        title = metadata.get("label") or metadata["day"] or version.name
        ttk.Label(panel, text=title, wraplength=480).pack(anchor="w")
        ttk.Label(panel, text="Выбери ресурс, чтобы изменить количество.", style="Muted.TLabel").pack(anchor="w", pady=(3, 10))
        table = ttk.Frame(panel)
        table.pack(fill="both", expand=True)
        tree = ttk.Treeview(table, columns=("resource", "original", "new"), show="headings", selectmode="browse", height=5)
        for key, title, width in (("resource", "Ресурс / слот", 220), ("original", "Было", 100), ("new", "Станет", 100)):
            tree.heading(key, text=title)
            tree.column(key, width=width, minwidth=75)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        for key, (label, amount, _, _) in options.items():
            tree.insert("", "end", iid=key, values=(label, amount, amount))

        changes: dict[str, int] = {}

        def change_amount(_event=None) -> None:
            current = tree.selection()
            if not current:
                return
            key = current[0]
            label, original, minimum, maximum = options[key]
            amount = simpledialog.askinteger(
                "Изменить количество", label, parent=dialog,
                initialvalue=changes.get(key, original), minvalue=minimum, maxvalue=maximum,
            )
            if amount is None:
                return
            if amount == original:
                changes.pop(key, None)
            else:
                changes[key] = amount
            tree.set(key, "new", amount)
            save_button.configure(state="normal" if changes else "disabled")

        def save_edit() -> None:
            try:
                edited = create_edited_version(profile, source, version, metadata, changes, slot)
            except (OSError, ValueError, ET.ParseError, ExpatError) as error:
                messagebox.showerror("Не удалось сохранить копию", str(error), parent=dialog)
                return
            dialog.destroy()
            self.refresh()
            self.tree.selection_set(edited.name)
            self.tree.see(edited.name)
            self.status.set("Изменённая копия в архиве. Примени её кнопкой «Восстановить».")

        footer = ttk.Frame(panel)
        footer.pack(fill="x", pady=(12, 0))
        ttk.Button(footer, text="Изменить количество…", command=change_amount).pack(side="left")
        save_button = ttk.Button(footer, text="Сохранить новую копию", style="Accent.TButton", state="disabled", command=save_edit)
        save_button.pack(side="right")
        tree.bind("<Double-1>", change_amount)
        tree.bind("<Return>", change_amount)
        tree.selection_set(next(iter(options)))
        tree.focus(next(iter(options)))
        dialog.wait_visibility()
        dialog.grab_set()
        tree.focus_set()

    def rollback(self) -> None:
        selected = self.tree.selection()
        if not self.source or len(selected) != 1:
            return
        version, metadata = self.versions[selected[0]]
        slot = metadata.get("silksong_slot")
        scope = f"\nБудет восстановлен слот {slot}." if slot else ""
        if not messagebox.askokcancel(
            "Восстановить сейв",
            f"{version.name}{scope}\n\nЗакрой игру и дождись завершения Steam Cloud. "
            "Для пробного отката можно временно выключить облако для этой игры.\n\n"
            "Перед заменой текущая версия попадёт в архив.",
        ):
            return
        try:
            restore(self.profile, self.source, version, metadata)
            self.archived = self.observed = files_at(self.source)
            self.refresh()
            self.tree.selection_set(next(iter(self.versions)))
            self.status.set("Версия восстановлена. Копия прошлого состояния помечена «Перед откатом».")
        except (OSError, ValueError, ET.ParseError) as error:
            messagebox.showerror("Ошибка восстановления", str(error))

    def open_archive(self) -> None:
        if self.source:
            try:
                archive = archive_for(self.profile, self.source)
                archive.mkdir(parents=True, exist_ok=True)
                os.startfile(archive)
            except OSError as error:
                messagebox.showerror("Архив не открылся", str(error))


def main() -> None:
    window = tk.Tk()
    ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
    with (ARCHIVE.parent / "app.lock").open("a+b") as lock:
        try:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            window.withdraw()
            messagebox.showinfo("Машина времени", "Приложение уже открыто.")
            window.destroy()
            return
        App(window)
        window.mainloop()


if __name__ == "__main__":
    main()
