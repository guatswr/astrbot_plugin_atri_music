"""Group delivery statistics. Only explicitly selected fields reach SQLite."""
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from .cloud import CLOUD
from .daily import BEIJING
from .music_card import music_id


# A delivery counts once even when both channels succeeded.
_REQUESTS = """
    FROM deliveries
    WHERE platform=? AND chat=? AND stamp BETWEEN ? AND ?
      AND kind IN ('点歌','AI') AND (voice=1 OR file=1)
      AND sender != '' AND track != '' AND (? OR provider != 'ncm_cloud')
"""


def _label(value: str, fallback: str) -> str:
    text = " ".join((value or "").split()) or fallback
    return text if len(text) <= 32 else text[:31] + "…"


def _song(title: str, artist: str) -> str:
    return f"《{_label(title, '未知歌曲')}》— {_label(artist, '未知歌手')}"


def _member(sender: str, viewer: str) -> str:
    if sender == viewer:
        return "你"
    return "尾号 " + sender[-4:] if len(sender) > 4 else "匿名成员"


def _artists(db: sqlite3.Connection, scope: tuple) -> list[tuple[str, int]]:
    counts = Counter()
    names = {}
    rows = db.execute("SELECT artist, count(*) " + _REQUESTS + " GROUP BY artist", scope)
    for credit, count in rows:
        unique = set()
        for part in (credit or "").split(" / "):
            name = " ".join(part.split())
            key = name.casefold()
            if key in ("", "未知歌手", "未知艺术家") or key in unique:
                continue
            names.setdefault(key, name)
            counts[key] += count
            unique.add(key)
    keys = sorted(counts, key=lambda key: (-counts[key], key))[:10]
    return [(_label(names[key], "未知歌手"), counts[key]) for key in keys]


def _provider(song: dict) -> str:
    key = song.get("source", "netease")
    if key == "library":
        return "曲库"
    if key in ("link", "netease"):
        return "网易云"
    return key


def _restore_song(provider: str, track: str, title: str, artist: str) -> dict | None:
    """Restore metadata only. Playback always resolves the current file or URL."""
    if provider == "曲库":
        source, sid = "library", track if track.startswith("local:") else None
    elif provider == CLOUD:
        source, sid = CLOUD, music_id(track)
    elif provider == "网易云":
        source, sid = "netease", music_id(track)
    elif (re.fullmatch(r"[a-z][a-z0-9_]{0,31}", provider or "")
          and provider not in {"library", "link", "netease"}
          and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", track or "")):
        source, sid = provider, track
    else:
        return None
    if not sid:
        return None
    return {
        "id": sid, "source": source,
        "name": title or "未知歌曲", "artist": artist or "未知歌手", "cover": "",
    }


class MusicHistory:
    def __init__(self, root: Path):
        self.path = root / "music_history.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=2)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                stamp TEXT, platform TEXT, chat TEXT, sender TEXT, kind TEXT,
                provider TEXT, track TEXT, title TEXT, artist TEXT,
                voice INTEGER, file INTEGER, quality TEXT, reason TEXT
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS by_chat
                          ON deliveries(platform, chat, stamp)""")
            db.execute("""CREATE INDEX IF NOT EXISTS by_sender
                          ON deliveries(platform, chat, sender, stamp)""")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON deliveries(stamp)")
            db.execute("""CREATE TABLE IF NOT EXISTS favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL, chat TEXT NOT NULL, sender TEXT NOT NULL,
                provider TEXT NOT NULL, track TEXT NOT NULL,
                title TEXT NOT NULL, artist TEXT NOT NULL,
                UNIQUE(platform, chat, sender, provider, track)
            )""")
            return db
        except Exception:
            db.close()
            raise

    def record(self, platform: str, chat: str, sender: str, kind: str,
               song: dict, voice: bool, file: bool, quality: str, reason: str) -> None:
        now = datetime.now(BEIJING)
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM deliveries WHERE stamp < ?",
                       ((now - timedelta(days=365)).isoformat(),))
            db.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                now.isoformat(), str(platform), str(chat), str(sender), kind,
                _provider(song),
                str(song.get("id", ""))[:64], str(song.get("name", ""))[:150],
                str(song.get("credits") or song.get("artist", ""))[:150], int(bool(voice)), int(bool(file)),
                quality, reason,
            ))

    def requested_song(
        self, scope: tuple[str, str, str], *, shuffle: bool = False, allow_cloud: bool = False,
    ) -> dict | None:
        """Latest personal request, or a uniformly sampled distinct group track."""
        platform, chat, viewer = scope
        now = datetime.now(BEIJING)
        params = (platform, chat, (now - timedelta(days=365)).isoformat(), now.isoformat(), allow_cloud)
        if shuffle:
            query = (
                "SELECT provider,track,title,artist FROM deliveries WHERE rowid IN "
                "(SELECT max(rowid) " + _REQUESTS +
                " GROUP BY provider,track ORDER BY random() LIMIT 1)"
            )
        else:
            query = ("SELECT provider,track,title,artist " + _REQUESTS +
                     " AND sender=? ORDER BY stamp DESC,rowid DESC LIMIT 1")
            params += (viewer,)
        with closing(self._connect()) as db:
            row = db.execute(query, params).fetchone()
        return _restore_song(*row) if row else None

    def add_favorite(self, scope: tuple[str, str, str], song: dict) -> bool:
        values = (_provider(song), str(song["id"]),
                  str(song["name"])[:150], str(song.get("credits") or song["artist"])[:150])
        if not _restore_song(*values):
            raise ValueError("无效的歌曲 ID")
        with closing(self._connect()) as db, db:
            result = db.execute("""
                INSERT INTO favorites(platform,chat,sender,provider,track,title,artist)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(platform,chat,sender,provider,track) DO NOTHING
            """, (*scope, *values))
            return result.rowcount == 1

    def remove_favorite(self, scope: tuple[str, str, str], favorite_id: int) -> bool:
        with closing(self._connect()) as db, db:
            result = db.execute("""
                DELETE FROM favorites WHERE platform=? AND chat=? AND sender=? AND id=?
            """, (*scope, favorite_id))
            return result.rowcount == 1

    def favorites(self, scope: tuple[str, str, str], page: int = 1,
                  *, shuffle: bool = False, allow_cloud: bool = False) -> list[dict]:
        """Read one random favorite or a page with one lookahead row."""
        query = """SELECT id,provider,track,title,artist FROM favorites
                   WHERE platform=? AND chat=? AND sender=? AND (? OR provider != 'ncm_cloud') """
        if shuffle:
            query += "ORDER BY random() LIMIT 1"
            params = (*scope, allow_cloud)
        else:
            query += "ORDER BY id DESC LIMIT 11 OFFSET ?"
            params = (*scope, allow_cloud, (page - 1) * 10)
        with closing(self._connect()) as db:
            songs = []
            for favorite_id, *fields in db.execute(query, params):
                song = _restore_song(*fields)
                if song:
                    songs.append(dict(song, favorite_id=favorite_id))
            return songs

    def member_report(
        self, platform: str, chat: str, viewer: str, command: str, number: int,
        *, allow_cloud: bool = False,
    ) -> str:
        """Rank successful requests, or page through the caller's own requests."""
        personal = command == "听歌记录"
        days = 365 if personal else number
        now = datetime.now(BEIJING)
        scope = (str(platform), str(chat), (now - timedelta(days=days)).isoformat(),
                 now.isoformat(), allow_cloud)
        with closing(self._connect()) as db:
            if personal:
                rows = db.execute(
                    "SELECT stamp,title,artist " + _REQUESTS +
                    " AND sender=? ORDER BY stamp DESC,rowid DESC LIMIT 11 OFFSET ?",
                    (*scope, str(viewer), (number - 1) * 10),
                ).fetchall()
                lines = [f"{stamp[:16].replace('T', ' ')}  {_song(title, artist)}"
                         for stamp, title, artist in rows[:10]]
                if len(rows) > 10:
                    lines.append(f"下一页 /听歌记录 {number + 1}")
                header = f"你在本群的听歌记录 · 第 {number} 页（北京时间）"
                return header + "\n" + ("\n".join(lines) or "本页暂无记录")
            if command == "点歌排行":
                # Use the latest stored label even if a track has been renamed.
                rows = db.execute(
                    "WITH ranked AS (SELECT max(rowid) AS latest,count(*) AS plays "
                    + _REQUESTS + """
                    GROUP BY provider,track ORDER BY plays DESC,latest DESC LIMIT 10)
                    SELECT title,artist,plays FROM ranked
                    JOIN deliveries ON deliveries.rowid=ranked.latest
                    ORDER BY plays DESC,latest DESC""", scope)
                items = [(_song(title, artist), count) for title, artist, count in rows]
            elif command == "点歌达人":
                rows = db.execute(
                    "SELECT sender,count(*) AS plays " + _REQUESTS +
                    " GROUP BY sender ORDER BY plays DESC,max(rowid) DESC LIMIT 10", scope)
                items = [(_member(sender, str(viewer)), count) for sender, count in rows]
            elif command == "热门歌手":
                items = _artists(db, scope)
            else:
                raise ValueError("未知统计类型")
        lines = [f"{rank}. {name} · {count} 次"
                 for rank, (name, count) in enumerate(items, 1)]
        return f"本群{command} · 近 {days} 天\n" + ("\n".join(lines) or "暂无记录")

    def last_delivery(self, platform: str, chat: str) -> str:
        """Show the last observed group result without disclosing song or sender."""
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT stamp,kind,voice,file,quality,reason FROM deliveries
                WHERE platform=? AND chat=? ORDER BY stamp DESC LIMIT 1
            """, (str(platform), str(chat))).fetchone()
        if not row:
            return "本群暂无发送记录"
        stamp, kind, voice, file, quality, reason = row
        parts = [f"本群上次{kind} {stamp[5:16].replace('T', ' ')}",
                 "语音成功" if voice else "语音未送达"]
        if kind != "AI":
            parts.append("文件成功" if file else "文件未送达")
        if quality:
            parts.append(quality)
        if reason:
            parts.append(reason)
        return " · ".join(parts)

    def report(self, platform: str, chat: str, daily: bool = False) -> str:
        scope = (str(platform), str(chat))
        with closing(self._connect()) as db:
            if daily:
                rows = db.execute("""
                    SELECT stamp,title,voice,file,reason FROM deliveries
                    WHERE platform=? AND chat=? AND kind='日推'
                    ORDER BY stamp DESC LIMIT 10""", scope)
                lines = []
                for stamp, title, voice, file, reason in rows:
                    result = reason or ("语音" * voice + " 文件" * file).strip() or "媒体失败"
                    lines.append(f"{stamp[5:16].replace('T', ' ')} {title[:30]} {result}")
                return "本群最近日推（北京时间）\n" + ("\n".join(lines) or "暂无记录")
            since = (datetime.now(BEIJING) - timedelta(days=7)).isoformat()
            rows = db.execute("""
                SELECT kind,count(*),sum(voice OR file),sum(voice),sum(file)
                FROM deliveries WHERE platform=? AND chat=? AND stamp>=?
                GROUP BY kind ORDER BY kind""", (*scope, since))
            lines = [f"{kind} {ok}/{total} 次，语音 {voice}，文件 {file}"
                     for kind, total, ok, voice, file in rows]
            qualities = db.execute("""
                SELECT quality,count(*) FROM deliveries
                WHERE platform=? AND chat=? AND stamp>=? AND file=1 AND quality!=''
                GROUP BY quality ORDER BY count(*) DESC""", (*scope, since))
            summary = "，".join(f"{key} {count}" for key, count in qualities)
            if summary:
                lines.append("已知文件音质 " + summary)
            return "本群近 7 天（媒体送达/尝试）\n" + ("\n".join(lines) or "暂无记录")
