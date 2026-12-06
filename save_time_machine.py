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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

SEASONS = {"spring": "Весна", "summer": "Лето", "fall": "Осень", "winter": "Зима"}
ARCHIVE = Path(os.environ["LOCALAPPDATA"]) / "SaveTimeMachine" / "Archive"
SDV_BASE = Path(os.environ["APPDATA"]) / "StardewValley" / "Saves"
SILK_BASE = Path.home() / "AppData/LocalLow/Team Cherry/Hollow Knight Silksong"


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


def snapshot(profile: Profile, source: Path, expected: dict, reason: str) -> Path:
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
        metadata = {"created": now.isoformat(), "day": day, "sha256": copied, "reason": reason}
        (staging / "version.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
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

    previous = files_at(source)
    recovery = snapshot(profile, source, previous, "Перед откатом")
    staging = Path(tempfile.mkdtemp(prefix=".save-time-machine-", dir=source.parent))
    old = staging / "original"
    keep_staging = False
    try:
        replacement = staging / "replacement"
        copy_files(data, replacement, archived_files)
        if fingerprint(replacement, files_at(replacement)) != metadata["sha256"]:
            raise OSError("Не удалось проверить подготовленную копию.")
        cloud_metadata = source / "steam_autocloud.vdf"
        if cloud_metadata.is_file():
            plain_entry(cloud_metadata)
            shutil.copy2(cloud_metadata, replacement / cloud_metadata.name)
        if game_running(profile) or files_at(source) != previous:
            raise ValueError("Игра или синхронизация изменила сейв. Повтори после её завершения.")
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
        self.versions: list[tuple[Path, dict]] = []
        self.game = tk.StringVar(value=PROFILES[0].title)
        self.selection = tk.StringVar()
        self.status = tk.StringVar()
        self.auto = tk.BooleanVar(value=True)
        window.title("Машина времени для сейвов")
        window.geometry("810x530")
        window.minsize(650, 400)
        window.configure(background="#14241e")

        content = ttk.Frame(window, padding=22)
        content.pack(fill="both", expand=True)
        ttk.Label(content, text="Машина времени для сейвов", font=("Segoe UI", 22, "bold")).pack(anchor="w")
        ttk.Label(content, text="Выбери ферму или профиль игры, чтобы увидеть историю.").pack(anchor="w", pady=(1, 16))
        bar = ttk.Frame(content)
        bar.pack(fill="x")
        game = ttk.Combobox(bar, textvariable=self.game, values=[p.title for p in PROFILES], state="readonly", width=25)
        game.pack(side="left")
        game.bind("<<ComboboxSelected>>", self.scan)
        self.selector = ttk.Combobox(bar, textvariable=self.selection, state="readonly", width=25)
        self.selector.pack(side="left", padx=8, fill="x", expand=True)
        self.selector.bind("<<ComboboxSelected>>", self.select)
        ttk.Button(bar, text="Найти сейвы", command=self.scan).pack(side="left")
        ttk.Button(bar, text="Выбрать папку…", command=self.browse).pack(side="left", padx=(8, 0))

        ttk.Checkbutton(content, text="Автокопии, пока открыто приложение", variable=self.auto).pack(anchor="w", pady=12)
        table = ttk.Frame(content)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=("day", "created", "reason"), show="headings", selectmode="browse")
        for key, title, width in (
            ("day", "Игровой день", 230), ("created", "Дата и время копии", 180), ("reason", "Как создана", 160),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())

        actions = ttk.Frame(content)
        actions.pack(fill="x", pady=12)
        self.copy_button = ttk.Button(actions, text="Сделать копию", command=self.manual)
        self.copy_button.pack(side="left")
        self.restore_button = ttk.Button(actions, text="Восстановить версию", command=self.rollback)
        self.restore_button.pack(side="left", padx=8)
        self.open_button = ttk.Button(actions, text="Открыть архив", command=self.open_archive)
        self.open_button.pack(side="right")
        ttk.Label(content, textvariable=self.status, wraplength=670).pack(anchor="w")
        self.scan()
        window.after(1500, self.poll)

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
        self.refresh()
        self.status.set("Слежу за выбранной папкой." if self.source else "Сейвы не найдены. Укажи папку вручную или сохранись в игре.")

    def refresh(self) -> None:
        columns = ("day", "created", "reason") if self.profile.base == SDV_BASE else ("created", "reason")
        self.tree.configure(displaycolumns=columns)
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.versions = versions_at(archive_for(self.profile, self.source)) if self.source else []
        for index, (_, metadata) in enumerate(self.versions):
            created = datetime.fromisoformat(metadata["created"]).astimezone().strftime("%d.%m.%Y %H:%M:%S")
            self.tree.insert("", "end", iid=str(index), values=(metadata["day"], created, metadata["reason"]))
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])
        self.update_buttons()

    def update_buttons(self) -> None:
        self.copy_button.configure(state="normal" if self.source else "disabled")
        self.open_button.configure(state="normal" if self.source else "disabled")
        self.restore_button.configure(state="normal" if self.source and self.tree.selection() else "disabled")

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

    def create_copy(self, current: dict, reason: str) -> None:
        assert self.source is not None
        if not self.profile.valid(self.source):
            raise ValueError("Не хватает файлов сохранения.")
        current_hash = fingerprint(self.source, current)
        if files_at(self.source) != current:
            raise OSError("Сейв меняется, попробуй через несколько секунд.")
        if self.versions and current_hash == self.versions[0][1]["sha256"]:
            self.status.set("Текущая версия уже есть в архиве.")
        else:
            version = snapshot(self.profile, self.source, current, reason)
            self.refresh()
            self.tree.selection_set("0")
            self.status.set(f"Копия готова · {version.name}")
        self.archived = self.observed = current

    def manual(self) -> None:
        try:
            if self.source:
                self.create_copy(files_at(self.source), "Вручную")
        except (OSError, ValueError, ET.ParseError) as error:
            messagebox.showerror("Ошибка копирования", str(error))

    def rollback(self) -> None:
        selected = self.tree.selection()
        if not self.source or not selected:
            return
        version, metadata = self.versions[int(selected[0])]
        if not messagebox.askokcancel(
            "Восстановить сейв",
            f"{version.name}\n\nЗакрой игру и дождись завершения Steam Cloud. "
            "Для пробного отката можно временно выключить облако для этой игры.\n\n"
            "Перед заменой текущая версия попадёт в архив.",
        ):
            return
        try:
            restore(self.profile, self.source, version, metadata)
            self.archived = self.observed = files_at(self.source)
            self.refresh()
            self.tree.selection_set("0")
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
