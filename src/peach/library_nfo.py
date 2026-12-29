"""Kodi/Jellyfin 影片及单集 NFO 的本地边车适配。"""
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .catalog_rules import release_code_from_filename, release_code_from_text, same_release_code
from .scan import VIDEO
from .user_messages import UserValueError


NFO_PARSER_VERSION = 1


def directory_files(directory: Path) -> dict[str, Path]:
    """目录里的普通文件，按 casefold 文件名索引。

    走 `os.scandir`：Windows 的目录列表自带类型，`is_file()` 不再逐个 stat。网盘挂载上
    一次 stat 就是一趟往返，几百个文件的文件夹用 `iterdir()` 要付几百趟。
    """
    from .smb_media import SmbResource
    if isinstance(directory, SmbResource):
        return {entry.name.casefold(): directory / entry.name for entry in directory.scandir()
                if not entry.is_dir and not entry.is_symlink}
    with os.scandir(directory) as entries:
        return {entry.name.casefold(): Path(entry.path) for entry in entries if entry.is_file()}


POSTER_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.tbn')
_NUMBERED = re.compile(r'(.*\D|)(\d+)(\D*)')


class SidecarIndex:
    """目录的影片、NFO 和连号图片分组；一份索引服务同目录的全部影片。"""

    def __init__(self, files: dict[str, Path]):
        self.files = files
        self.videos = []
        images = []
        self.nfos = []
        for path in files.values():
            suffix = path.suffix.lower()
            if suffix in VIDEO:
                self.videos.append(path)
            elif suffix == '.nfo':
                self.nfos.append((path, release_code_from_filename(path.stem)))
            elif suffix in POSTER_EXTENSIONS:
                images.append(path)
        self.single = len(self.videos) == 1
        stems = {path.stem.casefold() for path in self.videos}
        self.numbered = {}
        for image in images:
            match = _NUMBERED.fullmatch(image.stem.casefold())
            if match is not None and image.stem.casefold() not in stems:
                self.numbered.setdefault(match.group(1, 3), set()).add(match.group(2))
        self.shared = {}
        self.video_codes = None

    def _shared_movie(self, code):
        if self.single:
            return self.files.get('movie.nfo')
        if not code or 'movie.nfo' not in self.files:
            return None
        if self.video_codes is None:
            self.video_codes = [release_code_from_filename(path.name) for path in self.videos]
        if code not in self.shared:
            self.shared[code] = all(same_release_code(code, value) for value in self.video_codes)
        return self.files.get('movie.nfo') if self.shared[code] else None

    def for_video(self, video: Path):
        nfo = self.files.get((video.stem + '.nfo').casefold())
        if nfo is None and self.nfos:
            code = release_code_from_filename(video.name)
            matching = [path for path, value in self.nfos if code and same_release_code(code, value)]
            if len(matching) == 1:
                nfo = matching[0]
            elif not matching:
                nfo = self._shared_movie(code)
        names = [video.stem + '-poster']
        match = _NUMBERED.fullmatch(video.stem.casefold())
        numbered = bool(match and self.numbered.get(match.group(1, 3), set()) - {match.group(2)})
        if not numbered:
            names.append(video.stem)
        if self.single:
            names.extend(['poster', 'folder', 'cover'])
        posters = [self.files[name.casefold() + extension] for name in names
                   for extension in POSTER_EXTENSIONS if name.casefold() + extension in self.files]
        return nfo, posters


def sidecars(video: Path, files: dict[str, Path] | None = None):
    """`video` 旁边的 NFO 与海报候选；`files` 是调用方已列好的同目录索引，省掉再列一遍。"""
    files = directory_files(video.parent) if files is None else files
    return SidecarIndex(files).for_video(video)


def _nfo_root(raw: bytes):
    """按原编码解析 XML，仅在解析失败后补全裸 & 的转义。"""
    # UTF-16 的 & 占两个字节，直接替换单个字节会改变后续字符。
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        document = raw.decode('utf-16')
    elif raw.startswith((b'<\x00', b' \x00', b'\t\x00', b'\r\x00', b'\n\x00')):
        document = raw.decode('utf-16-le')
    elif raw.startswith((b'\x00<', b'\x00 ', b'\x00\t', b'\x00\r', b'\x00\n')):
        document = raw.decode('utf-16-be')
    else:
        document = raw
    try:
        return ET.fromstring(document)
    except ET.ParseError:
        pattern = (r'(<!\[CDATA\[.*?(?:\]\]>|\Z)|<!--.*?(?:-->|\Z)'
                   r'|<\?.*?(?:\?>|\Z))'
                   r'|&(?!(?:amp|lt|gt|apos|quot|#\d+|#x[0-9a-fA-F]+);)')
        if isinstance(document, str):
            sanitized = re.sub(pattern, lambda match: match.group(1) or '&amp;',
                               document, flags=re.DOTALL)
        else:
            sanitized = re.sub(pattern.encode('ascii'), lambda match: match.group(1) or b'&amp;',
                               document, flags=re.DOTALL)
        return ET.fromstring(sanitized)


def _int_or_none(value: str) -> int | None:
    text = (value or '').strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _float_or_none(value: str) -> float | None:
    text = (value or '').strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _read_xml_root(path: Path):
    with path.open('rb') as handle:
        raw = handle.read(1024 * 1024 + 1)
    from .processing_traffic import record_media_read
    record_media_read(path, len(raw))
    declarations = raw.replace(b'\x00', b'').upper()
    if len(raw) > 1024 * 1024 or b'<!DOCTYPE' in declarations or b'<!ENTITY' in declarations:
        raise UserValueError('errors.libraryNfo.tooLargeOrEntities')
    return _nfo_root(raw), raw


def read_tvshow_nfo(path: Path) -> dict | None:
    """读取 Kodi/Jellyfin/TMM 的 tvshow.nfo，返回剧集标题、原名、简介、年份、厂牌与命名季表。"""
    try:
        root, _raw = _read_xml_root(path)
    except (OSError, ValueError, ET.ParseError):
        return None
    if root.tag != 'tvshow':
        return None
    def text(*keys):
        return next(((root.findtext(key) or '').strip() for key in keys
                     if (root.findtext(key) or '').strip()), '')
    named_seasons: dict[int, str] = {}
    for node in root.findall('namedseason'):
        number = _int_or_none(node.get('number', ''))
        label = (node.text or '').strip()
        if number is not None and label:
            named_seasons[number] = label
    genres = list(dict.fromkeys(node.text.strip() for key in ('genre', 'tag')
                  for node in root.findall(key) if node.text and node.text.strip()))
    return {
        'title': text('title', 'localtitle', 'showtitle'),
        'original_title': text('originaltitle'),
        'sort_title': text('sorttitle'),
        'plot': text('plot', 'outline'),
        'year': _int_or_none(text('year')),
        'premiered': text('premiered', 'aired'),
        'studio': text('studio'),
        'genres': genres,
        'named_seasons': named_seasons,
        'local_art': text('art/poster', 'thumb[@aspect="poster"]', 'thumb'),
    }


def read_season_nfo(path: Path) -> dict | None:
    """读取 season.nfo（季编号、季标题与简介）。"""
    try:
        root, _raw = _read_xml_root(path)
    except (OSError, ValueError, ET.ParseError):
        return None
    if root.tag != 'season':
        return None
    def text(*keys):
        return next(((root.findtext(key) or '').strip() for key in keys
                     if (root.findtext(key) or '').strip()), '')
    return {
        'season': _int_or_none(text('seasonnumber', 'season')),
        'title': text('title', 'name'),
        'plot': text('plot', 'outline'),
    }


def find_tvshow_nfo(video: Path, max_depth: int = 3) -> tuple[Path | None, dict | None]:
    """从视频所在目录向上最多查找 max_depth 层 tvshow.nfo。"""
    current = video.parent
    for _ in range(max_depth + 1):
        candidate = current / 'tvshow.nfo'
        if candidate.is_file():
            parsed = read_tvshow_nfo(candidate)
            if parsed is not None:
                return candidate, parsed
        if current.parent == current:
            break
        current = current.parent
    return None, None


def read_nfo(path: Path):
    """保留完整原文；拒绝 DTD，并限制 XML 的输入体积。"""
    root, raw = _read_xml_root(path)
    if root.tag not in {'movie', 'episodedetails', 'musicvideo'}:
        raise UserValueError('errors.libraryNfo.notVideo')
    def text(*keys):
        return next(((root.findtext(key) or '').strip() for key in keys
                     if (root.findtext(key) or '').strip()), '')
    identifiers = [node.text for node in root.findall('uniqueid')
                   if node.get('type', '').lower() in {'javboss', 'jav', 'javid', 'dvdid', 'num'}]
    identifiers.extend([text('num'), text('sorttitle')])
    # 通用 id 常是 IMDb/TMDb；仅明确的番号形状参与 JAV 身份识别。
    for value in [text('id'), *(node.text or '' for node in root.findall('uniqueid'))]:
        if re.fullmatch(r'(?:[A-Za-z]{2,12}[-_]\d{2,8}|FC2[-_](?:PPV[-_])?\d+)', value.strip(), re.I):
            identifiers.append(value)
    codes = {code for value in identifiers if (code := release_code_from_text(value or ''))}
    if len(codes) > 1:
        raise UserValueError('errors.libraryNfo.multipleCodes')
    genres = list(dict.fromkeys(node.text.strip() for key in ('genre', 'tag')
                  for node in root.findall(key) if node.text and node.text.strip()))
    payload = dict(id=next(iter(codes), ''), title=text('title', 'localtitle', 'name'),
        original_title=text('originaltitle'), maker=text('studio'),
        series=text('set/name', 'set', 'showtitle'),
        showtitle=text('showtitle'),
        season=_int_or_none(text('season')),
        episode=_float_or_none(text('episode')),
        plot=text('plot', 'outline'),
        release_date=text('premiered', 'releasedate', 'aired'),
        director=text('director'), runtime=text('runtime'),
        actresses=[{'japanese_name': (node.findtext('name') or '').strip()}
                   for node in root.findall('actor')], genres=genres, local_tags=genres,
        nfo_kind=root.tag, source_generator=text('generator'),
        local_art=text('art/poster', 'thumb[@aspect="poster"]', 'thumb'))
    return payload, raw


def local_art(video: Path, payload: dict):
    """仅读取影片所在目录内的本地图片，远端引用保留在原文；兼容只读投影视图的同目录软链。"""
    value = payload.get('local_art', '')
    if not value or '://' in value:
        return None
    logical = Path(os.path.abspath(video.parent / value))
    logical_parent = Path(os.path.abspath(video.parent))
    if not logical.is_relative_to(logical_parent):
        return None
    resolved = (video.parent / value).resolve()
    if not resolved.is_file():
        return None
    if resolved.is_relative_to(video.parent.resolve()):
        return resolved
    try:
        video_real_parent = video.resolve().parent
    except OSError:
        video_real_parent = None
    if video_real_parent is not None and resolved.is_relative_to(video_real_parent):
        return resolved
    return None
