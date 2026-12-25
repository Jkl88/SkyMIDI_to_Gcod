"""Библиотека MIDI на диске.

Структура папки SKYMIDI_LIBRARY_DIR:
    <файлы>.mid            общая библиотека: положили вручную, видна всем вошедшим,
                           удалять может только администратор;
    users/<id>/<файлы>.mid  загрузки пользователя: видит и удаляет только он (и админ
                           не видит чужие, он удаляет только общие).

Идентификатор файла в API: "shared/имя.mid" или "mine/имя.mid".
Файлы не удаляются автоматически. Симлинки и каталоги не показываем.
"""

from __future__ import annotations

import os
import stat
import threading
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LIBRARY_DIR = os.environ.get("SKYMIDI_LIBRARY_DIR") or os.path.join(BASE_DIR, "midi_library")
# Размер одного файла: тот же предел, что у загрузки
MAX_FILE_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 256 * 1024))
# Общий предел библиотеки: защита диска от заполнения
MAX_LIBRARY_FILES = int(os.environ.get("SKYMIDI_LIBRARY_MAX_FILES", 500))
MAX_LIBRARY_BYTES = int(os.environ.get("SKYMIDI_LIBRARY_MAX_BYTES", 200 * 1024 * 1024))
# Предел одного пользователя: меньше общего, чтобы один аккаунт не забил библиотеку
MAX_USER_FILES = int(os.environ.get("SKYMIDI_USER_MAX_FILES", 100))
MAX_USER_BYTES = int(os.environ.get("SKYMIDI_USER_MAX_BYTES", 20 * 1024 * 1024))

SHARED = "shared"
MINE = "mine"
_USERS_SUBDIR = "users"
_EXTS = (".mid", ".midi")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def name_ok(name: str) -> bool:
    """Имя файла без путей, без скрытых файлов, с расширением MIDI."""
    return (
        0 < len(name) <= 160
        and not name.startswith(".")
        and name == os.path.basename(name)
        and not any(ord(c) < 32 for c in name)
        and name.lower().endswith(_EXTS)
    )


def safe_name(raw: str, fallback: str = "melody") -> str:
    """Имя без расширения, безопасное для файловой системы и заголовков."""
    base = os.path.splitext(os.path.basename(raw or ""))[0]
    cleaned = "".join(c if c.isalnum() or c in "-_" else "_" for c in base)
    return cleaned[:80] or fallback


def user_dir(user_id: int) -> str:
    """Папка загрузок пользователя. id — внутренний id из таблицы users."""
    return os.path.join(LIBRARY_DIR, _USERS_SUBDIR, str(int(user_id)))


def ensure_dirs(user_id: Optional[int] = None) -> None:
    """Создаёт папки и проверяет, что это настоящие каталоги, а не симлинки."""
    os.makedirs(LIBRARY_DIR, mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(os.lstat(LIBRARY_DIR).st_mode):
        raise RuntimeError("Папка библиотеки не является каталогом")
    if user_id is not None:
        path = user_dir(user_id)
        os.makedirs(path, mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise RuntimeError("Папка пользователя не является каталогом")


def _scan(dirpath: str, scope: str, can_delete_shared: bool) -> List[Dict[str, Any]]:
    """Файлы одной папки в виде записей списка."""
    if not os.path.isdir(dirpath):
        return []
    items = []
    with os.scandir(dirpath) as it:
        for entry in it:
            if not name_ok(entry.name):
                continue
            try:
                st = os.lstat(entry.path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            can_delete = scope == MINE or can_delete_shared
            items.append({"id": f"{scope}/{entry.name}", "name": entry.name, "scope": scope,
                          "size": st.st_size, "modified": int(st.st_mtime), "can_delete": can_delete})
    return items


def list_for(user_id: Optional[int], is_admin: bool) -> List[Dict[str, Any]]:
    """Список для пользователя: общие файлы и его собственные. Анонимам список не отдаём."""
    ensure_dirs()
    items = _scan(LIBRARY_DIR, SHARED, can_delete_shared=is_admin)
    if user_id is not None:
        items += _scan(user_dir(user_id), MINE, can_delete_shared=False)
    items.sort(key=lambda f: (f["scope"], f["name"].lower()))
    return items


def _resolve(item_id: str, user_id: Optional[int]) -> Optional[Tuple[str, str, str]]:
    """Путь к файлу по id: (путь, область, имя) или None. Проверяет область и тип файла."""
    if "/" not in item_id:
        return None
    scope, name = item_id.split("/", 1)
    if not name_ok(name):
        return None
    if scope == SHARED:
        dirpath = LIBRARY_DIR
    elif scope == MINE and user_id is not None:
        dirpath = user_dir(user_id)
    else:
        return None
    path = os.path.join(dirpath, name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return path, scope, name


def read_item(item_id: str, user_id: Optional[int]) -> Optional[Tuple[bytes, str]]:
    """Содержимое файла и его имя. None — файла нет или он недоступен пользователю."""
    found = _resolve(item_id, user_id)
    if found is None:
        return None
    path, _scope, name = found
    if os.lstat(path).st_size > MAX_FILE_BYTES:
        raise ValueError("Файл в библиотеке больше допустимого размера")
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        return f.read(), name


class QuotaExceeded(Exception):
    def __init__(self, msg: str, code: int):
        super().__init__(msg)
        self.msg = msg
        self.code = code


# Проверка квоты и запись идут под одной блокировкой: параллельные загрузки не обходят лимит
_WRITE_LOCK = threading.Lock()


def write_upload(user_id: int, raw_name: str, data: bytes) -> str:
    """Сохраняет загрузку пользователя под уникальным именем. Возвращает имя файла.

    Бросает QuotaExceeded, если лимит пользователя или библиотеки исчерпан.
    """
    ensure_dirs(user_id)
    base = safe_name(raw_name, "midi")
    with _WRITE_LOCK:
        err = quota_error(len(data), user_id)
        if err:
            raise QuotaExceeded(*err)
        for i in range(1, 1000):
            name = f"{base}.mid" if i == 1 else f"{base}-{i}.mid"
            try:
                # O_EXCL: существующий файл не перезаписываем; O_NOFOLLOW: не пишем через symlink
                fd = os.open(os.path.join(user_dir(user_id), name),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            return name
    raise ValueError("Слишком много файлов с таким именем")


def _usage(dirs: List[str]) -> Tuple[int, int]:
    """(число файлов, байт) в указанных папках."""
    count = total = 0
    for dirpath in dirs:
        if not os.path.isdir(dirpath):
            continue
        for entry in os.scandir(dirpath):
            if entry.is_file(follow_symlinks=False) and name_ok(entry.name):
                count += 1
                total += entry.stat(follow_symlinks=False).st_size
    return count, total


def _all_dirs() -> List[str]:
    users_root = os.path.join(LIBRARY_DIR, _USERS_SUBDIR)
    users = [os.path.join(users_root, d) for d in os.listdir(users_root)] if os.path.isdir(users_root) else []
    return [LIBRARY_DIR] + users


def quota_error(new_bytes: int, user_id: Optional[int] = None) -> Optional[Tuple[str, int]]:
    """Ошибка (текст, код), если нельзя принять ещё файл: лимит пользователя или библиотеки."""
    count, used = _usage(_all_dirs())
    if count >= MAX_LIBRARY_FILES or used + new_bytes > MAX_LIBRARY_BYTES:
        return "Библиотека заполнена. Удалите ненужные файлы.", 507
    if user_id is not None:
        u_count, u_used = _usage([user_dir(user_id)])
        if u_count >= MAX_USER_FILES or u_used + new_bytes > MAX_USER_BYTES:
            return "У вас заполнено место в библиотеке. Удалите ненужные файлы.", 507
    return None


def delete_item(item_id: str, user_id: Optional[int], is_admin: bool) -> str:
    """Удаляет файл. Результат: "ok", "forbidden" или "missing"."""
    if "/" not in item_id:
        return "missing"
    scope = item_id.split("/", 1)[0]
    if scope == SHARED and not is_admin:
        return "forbidden"
    found = _resolve(item_id, user_id)
    if found is None:
        return "missing"
    os.remove(found[0])
    return "ok"
