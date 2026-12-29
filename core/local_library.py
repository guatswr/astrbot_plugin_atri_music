import hashlib
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .audio_metadata import automatic_names, read_metadata


ALLOWED_AUDIO_EXTENSIONS = {
    ".aac", ".ape", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".wma",
}


class DuplicateSongError(ValueError):
    """Raised before moving an upload that duplicates an existing file."""


def parse_tags(text: str) -> list[str]:
    tags = {}
    for tag in re.split(r"[,，、;；\s]+", text):
        if tag:
            tags.setdefault(tag.casefold(), tag)
    if len(tags) > 10 or any(len(tag) > 24 for tag in tags.values()):
        raise ValueError("最多设置 10 个标签，每个最多 24 个字符。")
    return list(tags.values())


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(256 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class LocalMusicLibrary:
    """Persistent local music index backed by SQLite."""

    def __init__(self, plugin_data_dir: str | Path):
        self.root = Path(plugin_data_dir).resolve() / "music_library"
        self.audio_dir = self.root / "audio"
        self.staging_dir = self.root / "staging"
        self.voice_cache_dir = self.root / "voice_cache"
        self.database_path = self.root / "library.db"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.voice_cache_dir.mkdir(parents=True, exist_ok=True)
        for stale_file in self.staging_dir.glob("*.part"):
            stale_file.unlink(missing_ok=True)
        for stale_file in self.voice_cache_dir.glob("*.part"):
            stale_file.unlink(missing_ok=True)
        self._initialize_database()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # SQLite's transaction context commits or rolls back but does not close.
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            yield connection

    def _initialize_database(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS songs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    filename TEXT NOT NULL UNIQUE,
                    original_name TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            columns = {row["name"] for row in connection.execute("PRAGMA table_info(songs)")}
            for name, definition in (
                ("digest", "TEXT"), ("tags", "TEXT NOT NULL DEFAULT ''"),
                ("hidden", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    connection.execute(f"ALTER TABLE songs ADD COLUMN {name} {definition}")
            connection.execute("CREATE INDEX IF NOT EXISTS by_size ON songs(size_bytes)")

    @staticmethod
    def validate_extension(filename: str) -> str:
        extension = Path(filename or "").suffix.lower()
        return extension if extension in ALLOWED_AUDIO_EXTENSIONS else ""

    def create_staging_path(self, extension: str) -> Path:
        if extension not in ALLOWED_AUDIO_EXTENSIONS:
            raise ValueError("unsupported audio extension")
        return self.staging_dir / f"{uuid.uuid4().hex}{extension}.part"

    def get_voice_cache_path(self, song_id: str) -> Path:
        normalized_id = str(song_id).removeprefix("local:")
        cache_key = hashlib.sha256(normalized_id.encode("utf-8")).hexdigest()
        return self.voice_cache_dir / f"{cache_key}.mp3"

    def add_song(
        self,
        name: str,
        artist: str,
        original_name: str,
        staging_path: str | Path,
        extension: str,
        size_bytes: int,
    ) -> dict:
        source = Path(staging_path).resolve(strict=True)
        staging_root = self.staging_dir.resolve()
        if source.parent != staging_root:
            raise ValueError("staging file is outside the library directory")
        if extension not in ALLOWED_AUDIO_EXTENSIONS:
            raise ValueError("unsupported audio extension")

        size_bytes = source.stat().st_size
        if not size_bytes:
            raise ValueError("音频文件为空")
        digest = _digest(source)
        tags = []
        if not name and not artist:
            metadata = read_metadata(source)
            name, artist = automatic_names(metadata, original_name)
            try:
                tags = parse_tags(metadata.get("genre", ""))
            except ValueError:
                pass

        song_id = uuid.uuid4().hex
        filename = f"{song_id}{extension}"
        destination = self.audio_dir / filename
        moved = False
        try:
            with self._connect() as connection:
                # Serialize the check and insert even across concurrent upload workers.
                connection.execute("BEGIN IMMEDIATE")
                for row in connection.execute(
                    "SELECT * FROM songs WHERE size_bytes=? AND (digest IS NULL OR digest=?)",
                    (size_bytes, digest),
                ):
                    path = self._row_to_song(row)["path"]
                    if not path:
                        continue
                    existing = row["digest"] or _digest(Path(path))
                    if existing == digest:
                        raise DuplicateSongError("曲库已收录相同文件，请勿重复上传。")
                    if not row["digest"]:
                        connection.execute("UPDATE songs SET digest=? WHERE id=?",
                                           (existing, row["id"]))
                connection.execute(
                    """INSERT INTO songs (
                        id, name, artist, filename, original_name, size_bytes, digest, tags
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (song_id, name, artist, filename, original_name, size_bytes, digest,
                     " ".join(tags)),
                )
                source.replace(destination)
                moved = True
        except Exception:
            if moved:
                destination.unlink(missing_ok=True)
            raise
        return self.get_song(song_id) or {}

    def get_song(self, song_id: str) -> dict | None:
        normalized_id = str(song_id).removeprefix("local:")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM songs WHERE id = ? AND hidden=0",
                (normalized_id,),
            ).fetchone()
        return self._row_to_song(row) if row else None

    def random_song(self) -> dict | None:
        """Skip library entries whose audio has been removed."""
        with self._connect() as connection:
            for row in connection.execute("SELECT * FROM songs WHERE hidden=0 ORDER BY random()"):
                song = self._row_to_song(row)
                if song["path"]:
                    return song
        return None

    def search(self, keyword: str, limit: int = 10) -> list[dict]:
        tokens = [token.casefold() for token in keyword.split() if token]
        if not tokens:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM songs WHERE hidden=0 ORDER BY created_at DESC"
            ).fetchall()

        matches = []
        for row in rows:
            name = row["name"].casefold()
            artist = row["artist"].casefold()
            searchable = f"{name} {artist} {row['tags'].casefold()}"
            if not all(token in searchable for token in tokens):
                continue
            score = 0 if keyword.casefold() == name else 1
            if not name.startswith(keyword.casefold()):
                score += 1
            song = self._row_to_song(row)
            if song["path"]:
                matches.append((score, song))
        matches.sort(key=lambda item: item[0])
        return [song for _, song in matches[:limit]]

    def _row_to_song(self, row: sqlite3.Row) -> dict:
        path = (self.audio_dir / row["filename"]).resolve()
        available = path.parent == self.audio_dir.resolve() and path.is_file()
        return {
            "id": f"local:{row['id']}", "code": row["id"][:8],
            "name": row["name"], "artist": row["artist"],
            "cover": "", "source": "library",
            "path": str(path) if available else "",
            "size_bytes": row["size_bytes"], "tags": row["tags"].split(),
            "hidden": bool(row["hidden"]),
        }

    def browse(self, page: int, tag: str = "", *, hidden: bool = False) -> list[dict]:
        """Fetch ten entries and a lookahead, filtering before pagination."""
        with self._connect() as db:
            db.create_function("casefold", 1, str.casefold)
            rows = db.execute("""
                SELECT * FROM songs WHERE hidden=? AND
                (?='' OR instr(' ' || casefold(tags) || ' ', ' ' || ? || ' ') > 0)
                ORDER BY created_at DESC,rowid DESC LIMIT 11 OFFSET ?
            """, (hidden, tag, tag.casefold(), (page - 1) * 10))
            songs = [self._row_to_song(row) for row in rows]
            for song in songs:
                count = db.execute("SELECT count(*) FROM songs WHERE id LIKE ?",
                                   (song["code"] + "%",)).fetchone()[0]
                if count > 1:
                    song["code"] = song["id"].removeprefix("local:")
            return songs

    def categories(self) -> list[tuple[str, int]]:
        counts = {}
        labels = {}
        with self._connect() as db:
            for row in db.execute("SELECT tags FROM songs WHERE hidden=0"):
                for tag in row["tags"].split():
                    key = tag.casefold()
                    labels.setdefault(key, tag)
                    counts[key] = counts.get(key, 0) + 1
        items = [(labels[k], n) for k, n in counts.items()]
        return sorted(items, key=lambda pair: (-pair[1], pair[0]))

    def _lookup(self, db: sqlite3.Connection, code: str, admin: bool) -> sqlite3.Row:
        if not re.fullmatch(r"[0-9a-fA-F]{8,32}", code):
            raise ValueError("请填写曲库列表中的歌曲编号。")
        rows = db.execute(
            "SELECT * FROM songs WHERE id LIKE ? AND (hidden=0 OR ?) LIMIT 2",
            (code.lower() + "%", admin),
        ).fetchall()
        if not rows:
            raise ValueError("没有找到该曲库歌曲。")
        if len(rows) > 1:
            raise ValueError("编号不唯一，请使用更长的歌曲编号。")
        return rows[0]

    def details(self, code: str) -> str:
        with self._connect() as db:
            song = self._row_to_song(self._lookup(db, code, False))
        lines = [f"《{song['name']}》— {song['artist']}",
                 "标签 · " + ("、".join(song["tags"]) or "未分类")]
        if not song["path"]:
            return "\n".join(lines + ["原文件缺失，请联系管理员。"])
        path = Path(song["path"])
        info = read_metadata(path)
        lines.append(f"{path.suffix[1:].upper()} · {song['size_bytes'] / 1048576:.2f} MB")
        if not info:
            lines.append("未读到音频元数据。")
        for field, label in (("title", "原曲名"), ("artist", "原歌手"), ("album", "专辑"),
                             ("genre", "曲风"), ("codec", "编码")):
            if info.get(field):
                lines.append(f"{label} · {info[field]}")
        if "seconds" in info:
            minutes, seconds = divmod(info["seconds"], 60)
            lines.append(f"时长 · {minutes}:{seconds:02}")
        return "\n".join(lines)

    def duplicates(self, page: int = 1) -> str:
        """Check legacy entries without taking a writer lock during the scan."""
        groups = {}
        missing = 0
        with self._connect() as db:
            rows = db.execute("""
                SELECT * FROM songs WHERE size_bytes IN (
                    SELECT size_bytes FROM songs GROUP BY size_bytes HAVING count(*) > 1
                ) ORDER BY id
            """).fetchall()
            for row in rows:
                path = self._row_to_song(row)["path"]
                if not path:
                    missing += 1
                    continue
                digest = row["digest"] or _digest(Path(path))
                groups.setdefault(digest, []).append(row)
        matches = [rows for rows in groups.values() if len(rows) > 1]
        lines = [f"重复文件 {len(matches)} 组，候选中缺失 {missing} 首"]
        offset = (page - 1) * 10
        items = [(index, row) for index, rows in enumerate(matches, 1) for row in rows]
        for index, row in items[offset:offset + 10]:
            status = "（已下架）" if row["hidden"] else ""
            lines.append(f"第 {index} 组 · {row['id'][:8]} {row['name']}{status}")
        if len(items) > offset + 10:
            lines.append(f"下一页 /曲库管理 查重 {page + 1}")
        return "\n".join(lines)

    def manage(self, code: str, action: str, value: str = "") -> str:
        """Modify the index only. Hidden tracks can be restored with the same ID."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, code, True)
            if action == "标签" and value:
                tags = [] if value == "-" else parse_tags(value)
                if not tags and value != "-":
                    raise ValueError("请输入标签，使用 - 清空。")
                db.execute("UPDATE songs SET tags=? WHERE id=?", (" ".join(tags), row["id"]))
                return "已更新标签 · " + ("、".join(tags) or "未分类")
            if action == "编辑" and value:
                name, sep, artist = value.partition("|")
                name, artist = name.strip(), artist.strip()
                if not sep or not name or not artist or max(len(name), len(artist)) > 100:
                    raise ValueError("请填写 歌名|歌手，每项最多 100 个字符。")
                db.execute("UPDATE songs SET name=?,artist=? WHERE id=?", (name, artist, row["id"]))
                return f"已更新《{name}》— {artist}"
            if action in ("下架", "恢复") and not value:
                if action == "恢复" and not self._row_to_song(row)["path"]:
                    raise ValueError("原文件缺失，无法恢复。")
                db.execute("UPDATE songs SET hidden=? WHERE id=?", (action == "下架", row["id"]))
                return f"已{action}《{row['name']}》"
            raise ValueError("参数有误，发送 /曲库管理 查看用法。")
