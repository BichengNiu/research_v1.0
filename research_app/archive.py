"""Local project archives, independent from the research library."""
import os
import ctypes
from pathlib import Path
import re
from contextlib import contextmanager
from urllib.parse import urlsplit

from filelock import FileLock

from research_app import projects

CATEGORIES = {
    "视频": {"mp4", "mov", "mkv", "avi", "wmv"},
    "音频": {"mp3", "wav", "m4a", "aac", "flac"},
    "文字": {"doc", "docx", "pdf", "txt", "md", "markdown", "html", "xls", "xlsx", "csv", "ppt", "pptx"},
    "图片": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "heic"},
    "网页链接": set(),
}
MARKER = ".project-id"
MAX_BYTES = 200 * 1024 * 1024


def archive_root():
    return Path(os.environ.get("RESEARCH_ARCHIVE_DIR", "D:\\"))


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name:
        name = "项目"
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]",
                    name.split(".", 1)[0].rstrip(" "), re.I):
        name = "_" + name
    return name[:120].rstrip(" .")


def mapping_path(project_id):
    if not isinstance(project_id, str) or not projects.UUID.fullmatch(project_id):
        raise ValueError("无效的项目 ID")
    return projects.data_root() / "archive-paths" / (project_id + ".txt")


def default_path(name):
    return str(archive_root() / safe_name(name))


def validate_path(value):
    path = Path(value.strip())
    if not path.is_absolute() or (os.name == "nt" and (not path.drive or path.drive.startswith("\\\\"))):
        raise ValueError("请选择本机绝对路径。")
    path = path.resolve()
    if os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(str(Path(path.anchor))) == 4:
        raise ValueError("不能使用网络驱动器，请选择本机路径。")
    if path == Path(path.anchor):
        raise ValueError("不能将磁盘根目录作为资料文件夹。")
    return path


def lookup(project_id):
    mapping = mapping_path(project_id)
    if not mapping.exists():
        return None
    return validate_path(mapping.read_text(encoding="utf-8"))


def check_project_delete(folder):
    """Keep old archive bindings out of a project directory before deleting it."""
    directory = projects.data_root() / "archive-paths"
    if not directory.exists():
        return
    folder = folder.resolve()
    for mapping in directory.iterdir():
        if mapping.suffix != ".txt":
            continue
        path = Path(mapping.read_text(encoding="utf-8"))
        if not path.is_absolute():
            raise ValueError("原始资料文件夹映射不是绝对路径，无法安全删除项目。")
        path = Path(os.path.abspath(path))
        if path.is_relative_to(folder):
            raise ValueError(f"原始资料位于项目工作目录内（{path}），请先移出原始资料再删除项目。")


def release(project_id):
    """Release ownership after project deletion without touching archived files."""
    mapping = mapping_path(project_id)
    if not mapping.exists():
        return
    with FileLock(mapping.parent / ".lock", timeout=10):
        if not mapping.exists():
            return
        try:
            folder = validate_path(mapping.read_text(encoding="utf-8"))
            if not folder.is_dir():
                raise FileNotFoundError(f"资料文件夹不可用：{folder}")
            marker = folder / MARKER
            try:
                owner = marker.read_text(encoding="utf-8")
            except FileNotFoundError:
                return
            if owner != project_id:
                raise ValueError(f"资料文件夹的项目标记不匹配：{folder}")
            marker.unlink()
        finally:
            mapping.unlink()


@contextmanager
def bind(project_id, value):
    """Bind a local path; roll back only items created by this operation on failure."""
    mapping = mapping_path(project_id)
    path = validate_path(value)
    if path.is_relative_to(projects.data_root()):
        raise ValueError("原始资料文件夹不能位于应用数据目录内，请选择其他位置。")
    mapping.parent.mkdir(parents=True, exist_ok=True)
    created = []
    marker_created = False
    mapping_created = False
    with FileLock(mapping.parent / ".lock", timeout=10):
        if mapping.exists():
            raise ValueError("该项目已经指定原始资料文件夹。")
        try:
            missing = []
            parent = path
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                created.append(directory)
            marker = path / MARKER
            if marker.exists():
                if marker.read_text(encoding="utf-8") != project_id:
                    raise ValueError("该文件夹已属于其他项目，或标记文件已存在。")
            else:
                with marker.open("x", encoding="utf-8") as output:
                    marker_created = True
                    output.write(project_id)
            for category in CATEGORIES:
                child = path / category
                if not child.exists():
                    child.mkdir()
                    created.append(child)
                elif not child.is_dir():
                    raise ValueError(f"{child} 已存在且不是文件夹。")
            with mapping.open("x", encoding="utf-8") as output:
                mapping_created = True
                output.write(str(path))
            yield path
        except BaseException:
            if mapping_created:
                mapping.unlink()
            if marker_created:
                marker.unlink()
            for directory in reversed(created):
                directory.rmdir()
            raise


def check_folder(project_id, path):
    if not path.is_dir() or not (path / MARKER).is_file() or (path / MARKER).read_text(encoding="utf-8") != project_id:
        raise ValueError(f"原始资料文件夹不可用或项目标记不匹配：{path}")
    for category in CATEGORIES:
        if not (path / category).is_dir():
            raise ValueError(f"原始资料分类文件夹不可用：{path / category}")


def save_file(folder, category, filename, data):
    if category not in CATEGORIES or not CATEGORIES[category]:
        raise ValueError("无效的资料分类")
    if filename != filename.replace("\\", "/").rsplit("/", 1)[-1] or filename in {"", ".", ".."}:
        raise ValueError("文件名包含路径，无法保存")
    if Path(filename).suffix.lower().lstrip(".") not in CATEGORIES[category]:
        raise ValueError(f"文件格式不属于{category}分类")
    if len(data) > MAX_BYTES:
        raise ValueError("单个文件超过 200 MB，请打开文件夹后复制")
    stem, suffix = os.path.splitext(filename)
    stem = safe_name(stem)
    filename = stem[:120 - len(suffix)] + suffix
    target = folder / category / filename
    index = 2
    while True:
        try:
            with target.open("xb") as output:
                output.write(data)
            return target
        except FileExistsError:
            extra = f" ({index})"
            target = folder / category / f"{stem[:120 - len(extra) - len(suffix)]}{extra}{suffix}"
            index += 1


def add_links(folder, text):
    links = [line.strip() for line in text.splitlines() if line.strip()]
    for link in links:
        parsed = urlsplit(link)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or any(c.isspace() for c in link):
            raise ValueError(f"网址无效：{link}；仅接受 http/https")
    path = folder / "网页链接" / "链接.txt"
    with FileLock(folder / ".links.lock", timeout=10):
        existing = set(path.read_text(encoding="utf-8").splitlines()) if path.exists() else set()
        fresh = list(dict.fromkeys(link for link in links if link not in existing))
        if fresh:
            with path.open("a", encoding="utf-8", newline="\n") as output:
                if path.stat().st_size and not path.read_bytes().endswith((b"\n", b"\r")):
                    output.write("\n")
                output.write("\n".join(fresh) + "\n")
    return len(fresh)
