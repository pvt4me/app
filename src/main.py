"""Книжная полка — читалка одной книги (TXT / Markdown / EPUB).

Запуск:
    pip install flet
    python main.py

Данные (сама книга + позиция + размер шрифта) хранятся в приватной
папке приложения, поэтому книга не теряется после перезапуска.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import os
import posixpath
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from xml.etree import ElementTree

import flet as ft

logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("app").setLevel(logging.INFO)
log = logging.getLogger("app")

# ----------------------------------------------------------------------------
# Константы
# ----------------------------------------------------------------------------

SEED = "#B56A32"
MAX_FILE_BYTES = 20_000_000
MAX_TEXT_CHARS = 5_000_000
SUPPORTED_EXTENSIONS = ["txt", "md", "markdown", "epub"]

FONT_MIN = 16
FONT_MAX = 32
FONT_STEP = 2
FONT_DEFAULT = 20
PAGE_CHAR_LIMIT = 1900

SPACE_S = 8
SPACE_M = 12
SPACE_L = 16
SPACE_XL = 24
RADIUS_M = 12
RADIUS_L = 16
COMPACT_BREAKPOINT = 600
MAX_CONTENT_WIDTH = 760


# ----------------------------------------------------------------------------
# Модель книги
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Book:
    id: str
    title: str
    text: str
    file_type: str
    source_name: str


# ----------------------------------------------------------------------------
# Парсинг файлов
# ----------------------------------------------------------------------------

def decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1251", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


class _ReadableHTML(HTMLParser):
    BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.ignored += 1
        elif self.ignored == 0 and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self.ignored:
            self.ignored -= 1
        elif self.ignored == 0 and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.ignored == 0:
            self.parts.append(data)


def normalize_text(text: str) -> str:
    text = html.unescape(text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def markdown_to_text(text: str) -> str:
    text = re.sub(r"!\[([^]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*(?:[-+*]|\d+[.)])\s+", "• ", text, flags=re.MULTILINE)
    text = re.sub(r"(```|~~~).*?\1", "", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"(?<!\\)(\*\*|__|~~|\*|_)(.+?)\1", r"\2", text)
    return text


def parse_epub(data: bytes) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            container = ElementTree.fromstring(zf.read("META-INF/container.xml"))
            rootfile = next(
                n for n in container.iter()
                if n.tag.rsplit("}", 1)[-1] == "rootfile"
            )
            package_path = rootfile.attrib["full-path"]
            package = ElementTree.fromstring(zf.read(package_path))
            title = next(
                (n.text.strip() for n in package.iter()
                 if n.tag.rsplit("}", 1)[-1] == "title"
                 and n.text and n.text.strip()),
                "",
            )
            manifest = {
                n.attrib.get("id"): n.attrib.get("href", "")
                for n in package.iter()
                if n.tag.rsplit("}", 1)[-1] == "item"
                and n.attrib.get("id") and n.attrib.get("href")
            }
            spine = [
                n.attrib.get("idref")
                for n in package.iter()
                if n.tag.rsplit("}", 1)[-1] == "itemref"
            ]
            folder = posixpath.dirname(package_path)
            chapters: list[str] = []
            for item_id in spine:
                href = manifest.get(item_id)
                if not href:
                    continue
                member = posixpath.normpath(posixpath.join(folder, href.split("#", 1)[0]))
                try:
                    markup = zf.read(member).decode("utf-8", errors="replace")
                except KeyError:
                    continue
                p = _ReadableHTML()
                p.feed(markup)
                chapter = normalize_text("".join(p.parts))
                if chapter:
                    chapters.append(chapter)
                if sum(map(len, chapters)) > MAX_TEXT_CHARS:
                    raise ValueError("В EPUB слишком много текста.")
            if not chapters:
                raise ValueError("В EPUB не найден текст.")
            return title or "Без названия", "\n\n".join(chapters)
    except (zipfile.BadZipFile, KeyError, StopIteration, ElementTree.ParseError) as exc:
        raise ValueError("Не удалось прочитать EPUB. Файл повреждён?") from exc


def parse_document(filename: str, data: bytes) -> Book:
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext == "epub":
        title, text = parse_epub(data)
    elif ext in {"txt", "md", "markdown"}:
        title = os.path.splitext(os.path.basename(filename))[0] or filename
        text = decode_text(data)
        if ext in {"md", "markdown"}:
            text = markdown_to_text(text)
    else:
        raise ValueError("Поддерживаются TXT, Markdown и EPUB.")

    text = normalize_text(text)
    if not text:
        raise ValueError(f"В файле «{filename}» нет текста.")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"Книга «{title}» слишком большая для чтения.")
    book_id = hashlib.sha256(filename.lower().encode("utf-8") + data).hexdigest()[:20]
    return Book(book_id, title, text, ext.upper(), os.path.basename(filename))


# ----------------------------------------------------------------------------
# Пагинация
# ----------------------------------------------------------------------------

def paginate(text: str, limit: int = PAGE_CHAR_LIMIT) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    pages: list[str] = []
    cur = ""
    for para in paragraphs:
        for word in para.split():
            if not cur:
                cur = word
            elif len(cur) + len(word) + 1 <= limit:
                cur += " " + word
            else:
                pages.append(cur)
                cur = word
        if cur:
            if len(cur) + 2 <= limit:
                cur += "\n\n"
            else:
                pages.append(cur)
                cur = ""
    if cur.strip():
        pages.append(cur.strip())
    return pages or [text.strip()]


# ----------------------------------------------------------------------------
# Хранилище: одна книга в приватной папке приложения
# ----------------------------------------------------------------------------

def app_storage_dir() -> str:
    base = os.getenv("FLET_APP_STORAGE_DATA") or os.path.join(
        os.path.expanduser("~"), ".book_reader"
    )
    os.makedirs(base, exist_ok=True)
    return base


STORAGE_DIR = app_storage_dir()
BOOK_FILE = os.path.join(STORAGE_DIR, "book.json")
META_FILE = os.path.join(STORAGE_DIR, "meta.json")


def save_book(book: Book) -> None:
    tmp = BOOK_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({
            "id": book.id,
            "title": book.title,
            "text": book.text,
            "file_type": book.file_type,
            "source_name": book.source_name,
        }, f, ensure_ascii=False)
    os.replace(tmp, BOOK_FILE)


def load_book() -> Book | None:
    if not os.path.exists(BOOK_FILE):
        return None
    try:
        with open(BOOK_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        return Book(
            id=raw["id"],
            title=raw["title"],
            text=raw["text"],
            file_type=raw["file_type"],
            source_name=raw.get("source_name", raw["title"]),
        )
    except Exception:
        log.exception("не удалось загрузить сохранённую книгу")
        return None


def load_meta() -> dict:
    if not os.path.exists(META_FILE):
        return {"page": 0, "font_size": FONT_DEFAULT}
    try:
        with open(META_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        return {
            "page": max(0, int(raw.get("page", 0))),
            "font_size": min(FONT_MAX, max(FONT_MIN, int(raw.get("font_size", FONT_DEFAULT)))),
        }
    except Exception:
        return {"page": 0, "font_size": FONT_DEFAULT}


def save_meta(meta: dict) -> None:
    tmp = META_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    os.replace(tmp, META_FILE)


# ----------------------------------------------------------------------------
# Состояние приложения
# ----------------------------------------------------------------------------

@ft.observable
class ReaderState:
    def __init__(self):
        self.book: Book | None = None
        self.page = 0
        self.font_size = FONT_DEFAULT
        self.is_opening = False
        self.error: str | None = None

    async def restore(self) -> None:
        self.book = load_book()
        meta = load_meta()
        self.page = meta["page"]
        self.font_size = meta["font_size"]
        if self.book:
            pages = paginate(self.book.text)
            self.page = min(self.page, len(pages) - 1)

    async def open_file(self, picker: ft.FilePicker) -> None:
        self.error = None
        self.is_opening = True
        try:
            files = await picker.pick_files(
                dialog_title="Выберите книгу",
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=SUPPORTED_EXTENSIONS,
                allow_multiple=False,
                with_data=True,
            )
            if not files:
                return
            selected = files[0]
            if selected.size and selected.size > MAX_FILE_BYTES:
                raise ValueError(f"Файл «{selected.name}» больше 20 МБ.")
            data = selected.bytes
            if data is None and selected.path:
                with open(selected.path, "rb") as f:
                    data = f.read(MAX_FILE_BYTES + 1)
            if not data:
                raise ValueError("Не удалось прочитать файл.")
            if len(data) > MAX_FILE_BYTES:
                raise ValueError(f"Файл «{selected.name}» больше 20 МБ.")
            book = parse_document(selected.name, data)
            save_book(book)
            save_meta({"page": 0, "font_size": self.font_size})
            self.book = book
            self.page = 0
            self.error = None
        except Exception as exc:
            log.exception("не удалось открыть книгу")
            self.error = str(exc) or "Не удалось открыть выбранный файл."
        finally:
            self.is_opening = False

    async def close_book(self) -> None:
        self.book = None
        self.page = 0
        if os.path.exists(BOOK_FILE):
            try:
                os.remove(BOOK_FILE)
            except OSError:
                pass
        save_meta({"page": 0, "font_size": self.font_size})

    def set_page(self, page: int) -> None:
        self.page = page
        save_meta({"page": page, "font_size": self.font_size})

    def set_font_size(self, size: int) -> None:
        self.font_size = min(FONT_MAX, max(FONT_MIN, size))
        save_meta({"page": self.page, "font_size": self.font_size})


StateContext = ft.create_context(None)


# ----------------------------------------------------------------------------
# UI: экраны
# ----------------------------------------------------------------------------

@ft.component
def EmptyScreen():
    state: ReaderState = ft.use_context(StateContext)
    picker = ft.FilePicker()

    async def open_click(e):
        await state.open_file(picker)

    return ft.View(
        route="/",
        padding=0,
        spacing=0,
        appbar=ft.AppBar(title=ft.Text("Книжная полка")),
        controls=[
            ft.SafeArea(
                expand=True,
                content=ft.Container(
                    expand=True,
                    alignment=ft.Alignment.CENTER,
                    padding=SPACE_XL,
                    content=ft.Column(
                        tight=True,
                        spacing=SPACE_M,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            ft.Icon(ft.Icons.AUTO_STORIES, size=64, color=ft.Colors.OUTLINE),
                            ft.Text(
                                "Здесь будет ваша книга",
                                size=20,
                                weight=ft.FontWeight.W_500,
                                text_align=ft.TextAlign.CENTER,
                            ),
                            ft.Text(
                                "Откройте TXT, Markdown или EPUB. Книга и позиция "
                                "чтения сохранятся на устройстве.",
                                color=ft.Colors.ON_SURFACE_VARIANT,
                                text_align=ft.TextAlign.CENTER,
                            ),
                            ft.Text(state.error, color=ft.Colors.ERROR, text_align=ft.TextAlign.CENTER)
                            if state.error else ft.Container(),
                            ft.FilledButton(
                                "Открыть книгу",
                                icon=ft.Icons.UPLOAD_FILE,
                                disabled=state.is_opening,
                                on_click=open_click,
                            ),
                            picker,
                        ],
                    ),
                ),
            )
        ],
    )


@ft.component
def ReaderScreen():
    state: ReaderState = ft.use_context(StateContext)
    book = state.book
    assert book is not None

    pages = paginate(book.text)
    idx = min(state.page, len(pages) - 1)
    page_text = pages[idx]

    def prev(e):
        if idx > 0:
            state.set_page(idx - 1)

    def next_(e):
        if idx + 1 < len(pages):
            state.set_page(idx + 1)

    def bigger(e):
        state.set_font_size(state.font_size + FONT_STEP)

    def smaller(e):
        state.set_font_size(state.font_size - FONT_STEP)

    async def close(e):
        await state.close_book()

    return ft.View(
        route="/",
        padding=0,
        spacing=0,
        appbar=ft.AppBar(
            title=ft.Text(book.title, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
            actions=[
                ft.IconButton(
                    ft.Icons.TEXT_DECREASE,
                    tooltip="Меньше шрифт",
                    on_click=smaller,
                    disabled=state.font_size <= FONT_MIN,
                ),
                ft.IconButton(
                    ft.Icons.TEXT_INCREASE,
                    tooltip="Больше шрифт",
                    on_click=bigger,
                    disabled=state.font_size >= FONT_MAX,
                ),
                ft.IconButton(
                    ft.Icons.CLOSE,
                    tooltip="Закрыть книгу",
                    on_click=close,
                ),
            ],
        ),
        controls=[
            ft.SafeArea(
                expand=True,
                content=ft.Container(
                    expand=True,
                    alignment=ft.Alignment.TOP_CENTER,
                    padding=ft.Padding.symmetric(horizontal=SPACE_L),
                    content=ft.Container(
                        max_width=MAX_CONTENT_WIDTH,
                        expand=True,
                        content=ft.Column(
                            expand=True,
                            spacing=SPACE_M,
                            controls=[
                                ft.Row(
                                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                    controls=[
                                        ft.Text(
                                            f"Страница {idx + 1} из {len(pages)}",
                                            size=12,
                                            color=ft.Colors.ON_SURFACE_VARIANT,
                                        ),
                                        ft.Text(
                                            f"{book.file_type} · {state.font_size} pt",
                                            size=12,
                                            color=ft.Colors.ON_SURFACE_VARIANT,
                                        ),
                                    ],
                                ),
                                ft.ProgressBar(
                                    value=(idx + 1) / len(pages),
                                    color=ft.Colors.PRIMARY,
                                ),
                                ft.Container(
                                    expand=True,
                                    padding=SPACE_L,
                                    border_radius=RADIUS_M,
                                    bgcolor=ft.Colors.SURFACE,
                                    content=ft.Column(
                                        expand=True,
                                        scroll=ft.ScrollMode.AUTO,
                                        controls=[
                                            ft.Text(
                                                page_text,
                                                size=state.font_size,
                                                color=ft.Colors.ON_SURFACE,
                                                selectable=True,
                                            )
                                        ],
                                    ),
                                ),
                                ft.Row(
                                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                    controls=[
                                        ft.IconButton(
                                            ft.Icons.ARROW_BACK,
                                            tooltip="Назад",
                                            disabled=idx == 0,
                                            on_click=prev,
                                        ),
                                        ft.Text(
                                            f"Шрифт {state.font_size} pt",
                                            size=12,
                                            color=ft.Colors.ON_SURFACE_VARIANT,
                                        ),
                                        ft.IconButton(
                                            ft.Icons.ARROW_FORWARD_IOS,
                                            tooltip="Вперёд",
                                            disabled=idx + 1 >= len(pages),
                                            on_click=next_,
                                        ),
                                    ],
                                ),
                            ],
                        ),
                    ),
                ),
            )
        ],
    )


# ----------------------------------------------------------------------------
# Корневой компонент
# ----------------------------------------------------------------------------

@ft.component
def App():
    state, _ = ft.use_state(lambda: ReaderState())

    ft.use_effect(state.restore, [])

    return StateContext(
        state,
        lambda: ReaderScreen() if state.book else EmptyScreen(),
    )


# ----------------------------------------------------------------------------
# Точка входа
# ----------------------------------------------------------------------------

def main(page: ft.Page):
    page.title = "Книжная полка"
    page.theme = ft.Theme(color_scheme_seed=SEED)
    page.dark_theme = ft.Theme(color_scheme_seed=SEED)
    page.render_views(App)


if __name__ == "__main__":
    ft.run(main)
