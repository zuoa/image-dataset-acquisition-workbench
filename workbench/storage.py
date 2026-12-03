"""Transactional local archive. No Qt dependencies; each operation owns its connection."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import unicodedata
import uuid
import zipfile
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from PIL import Image, ImageOps

from .photo_geometry import PHOTO_ROTATION_ANGLES, rotate_regions, rotated_size
from .timeutils import display_now

SCHEMA_VERSION = 3
IMAGE_LIMIT = 100_000_000
Image.MAX_IMAGE_PIXELS = IMAGE_LIMIT

_PHOTO_TRANSPOSE = {
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def uid() -> str:
    return uuid.uuid4().hex


def image_filename() -> str:
    return f"{display_now().strftime('%Y%m%d_%H%M%S_%f')}_{secrets.randbelow(1_000_000):06d}.png"


def photo_preview(photo) -> str:
    history = json.loads(photo["processing"])
    if history and history[-1]["crops"]:
        return history[-1]["crops"][0]["path"]
    return photo["original"]


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def check_name(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 200:
        raise ValueError("名称不能为空，且不能超过 200 个字符")
    return value


def storage_folder_name(name: str, record_id: str, fallback: str) -> str:
    readable = re.sub(r"[\W_]+", "-", unicodedata.normalize("NFC", name)).strip("-")
    readable = readable.encode("utf-8")[:24].decode("utf-8", errors="ignore").rstrip("-")
    return f"{readable or fallback}--{record_id}"


def filename_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def unique_image_name(name: str, photo_id: str, *, directory=None, reserved=()) -> str:
    candidate = name
    counter = 1
    while filename_key(candidate) in reserved or (directory is not None and (directory / candidate).exists()):
        suffix = f"_{photo_id}" if counter == 1 else f"_{photo_id}_{counter}"
        candidate = f"{Path(name).stem}{suffix}.png"
        counter += 1
    return candidate


def copy_hashed(source, target, cancel):
    """Stream large media files with bounded memory and cancellation."""
    digest = hashlib.sha256()
    while chunk := source.read(1024 * 1024):
        if cancel.is_set():
            raise Cancelled("已取消文件传输")
        target.write(chunk)
        digest.update(chunk)
    return digest.hexdigest()


def check_regions(regions, width: int, height: int) -> list[dict]:
    result = []
    names = set()
    for region in regions:
        name = check_name(region["name"])
        x, y, w, h = (int(region[k]) for k in ("x", "y", "w", "h"))
        if name in names:
            raise ValueError("热区名称不能重复")
        if min(x, y) < 0 or min(w, h) < 2 or x + w > width or y + h > height:
            raise ValueError(f"热区「{name}」超出图像边界或尺寸过小")
        names.add(name)
        result.append(dict(name=name, x=x, y=y, w=w, h=h))
    return result


def template_regions_for_photo(photo, template):
    degrees = json.loads(photo["metadata"]).get("rotation_degrees", 0)
    if type(degrees) is not int or degrees not in PHOTO_ROTATION_ANGLES:
        degrees = 0
    width, height = template["width"], template["height"]
    if (photo["width"], photo["height"]) != rotated_size(width, height, degrees):
        raise ValueError("图片尺寸与模板不匹配，请重新标定")
    regions = template["regions"]
    if not degrees:
        return regions
    return rotate_regions(check_regions(regions, width, height), width, height, degrees)


class Cancelled(Exception):
    pass


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "archive.sqlite3"
        self._write_lock = threading.RLock()
        for name in ("datasets", ".staging", ".thumbnails"):
            (self.root / name).mkdir(exist_ok=True)
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError("工作区由更新版本创建，请升级应用")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS datasets (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, archived INTEGER DEFAULT 0,
                    deleted_at TEXT, storage_folder TEXT);
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL REFERENCES datasets(id),
                    name TEXT NOT NULL, defaults TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL, deleted_at TEXT, storage_folder TEXT);
                CREATE TABLE IF NOT EXISTS photos (
                    id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL REFERENCES datasets(id),
                    batch_id TEXT NOT NULL REFERENCES batches(id), created_at TEXT NOT NULL,
                    sample_id TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL,
                    width INTEGER NOT NULL, height INTEGER NOT NULL, original TEXT NOT NULL,
                    processing TEXT NOT NULL DEFAULT '[]', deleted_at TEXT);
                CREATE TABLE IF NOT EXISTS templates (
                    id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL REFERENCES datasets(id),
                    name TEXT NOT NULL, version INTEGER NOT NULL,
                    width INTEGER NOT NULL, height INTEGER NOT NULL,
                    regions TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL REFERENCES datasets(id),
                    batch_id TEXT NOT NULL REFERENCES batches(id), created_at TEXT NOT NULL,
                    sample_id TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL, original TEXT NOT NULL, deleted_at TEXT);
                CREATE INDEX IF NOT EXISTS video_dataset_time ON videos(dataset_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS photo_dataset_time ON photos(dataset_id, created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS photo_batch ON photos(batch_id);
                CREATE INDEX IF NOT EXISTS batch_dataset ON batches(dataset_id);
            """)
            if version < SCHEMA_VERSION:
                db.execute("BEGIN")
                for table in ("datasets", "batches"):
                    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                    if "storage_folder" not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN storage_folder TEXT")
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.recover()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def path(self, relative: str) -> Path:
        result = (self.root / relative).resolve()
        if not result.is_relative_to(self.root):
            raise ValueError("文件路径超出工作区")
        return result

    @staticmethod
    def _photo_paths(photo):
        return [photo["original"], *(
            crop["path"] for version in json.loads(photo["processing"]) for crop in version["crops"]
        )]

    def _prune_media_dirs(self, directory):
        while len(directory.relative_to(self.root).parts) > 1:
            try:
                directory.rmdir()
            except OSError:
                break
            directory = directory.parent

    def _remove_media_file(self, path):
        path.unlink(missing_ok=True)
        self._prune_media_dirs(path.parent)

    @contextmanager
    def _publishing_media(self):
        published = []
        try:
            yield published
        except BaseException:
            for path in reversed(published):
                with suppress(OSError):
                    self._remove_media_file(path)
            raise

    def _publish_file(self, source, target, published):
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if target.exists():
                raise FileExistsError(f"素材文件已存在：{target}")
            os.replace(source, target)
        except BaseException:
            self._prune_media_dirs(target.parent)
            raise
        published.append(target)

    def recover(self):
        # Only called at startup, after acquiring the workspace's process lock.
        with self.connect() as db:
            live_paths = {
                unicodedata.normalize("NFC", path)
                for row in db.execute("SELECT original,processing FROM photos")
                for path in self._photo_paths(row)
            }
            live_paths.update(
                unicodedata.normalize("NFC", path) for (path,) in db.execute("SELECT original FROM videos")
            )
        for p in (self.root / ".staging").iterdir():
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        for media in ("images", "videos", "datasets"):
            for directory, subdirectories, files in os.walk(self.root / media, topdown=False):
                for name in files:
                    path = Path(directory) / name
                    if path.suffix in {".png", ".mp4"}:
                        relative = unicodedata.normalize("NFC", path.relative_to(self.root).as_posix())
                        if relative not in live_paths:
                            path.unlink()
                for name in subdirectories:
                    with suppress(OSError):
                        (Path(directory) / name).rmdir()

    def new_recording_path(self):
        folder = self.root / ".staging" / uid()
        folder.mkdir()
        return folder / "recording.mp4"

    def add_video(
        self, source, dataset_id, batch_id, *, duration_ms, sample_id="", tags="", note="", metadata=None
    ):
        source = Path(source).resolve()
        if not source.is_relative_to(self.root / ".staging") or source.suffix != ".mp4":
            raise ValueError("视频必须来自当前工作区的录制暂存目录")
        if not source.is_file() or not source.stat().st_size or duration_ms <= 0:
            raise ValueError("视频文件为空或时长无效")
        video_id = uid()
        published = []
        with self._write_lock:
            try:
                with self.connect() as db:
                    batch = self._active_batch(db, dataset_id, batch_id)
                    relative = f"{self._batch_path(db, batch)}/{video_id}.mp4"
                    self._publish_file(source, self.path(relative), published)
                    db.execute(
                        """INSERT INTO videos(id,dataset_id,batch_id,created_at,sample_id,tags,note,
                        metadata,duration_ms,original) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            video_id,
                            dataset_id,
                            batch_id,
                            now(),
                            sample_id,
                            tags,
                            note,
                            dump(metadata or {}),
                            duration_ms,
                            relative,
                        ),
                    )
            except BaseException:
                if published:
                    final = published[0]
                    os.replace(final, source)
                    self._prune_media_dirs(final.parent)
                raise
        try:
            source.parent.rmdir()
        except OSError:
            pass  # Directory cleanup must not turn a committed capture into a failure.
        return video_id

    def videos(self, *, dataset_id=None, batch_id=None, search="", date_from="", date_to=""):
        sql, args = self._query(dataset_id, batch_id, search, date_from, date_to)
        sql = sql.replace("FROM photos p", "FROM videos p")
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT p.*,b.name AS batch_name,d.name AS dataset_name "
                    + sql
                    + " ORDER BY p.created_at DESC,p.id DESC",
                    args,
                )
            ]

    def datasets(self, include_archived=True):
        with self.connect() as db:
            datasets = [
                dict(r)
                for r in db.execute(
                    """
                SELECT d.id,d.name,d.description,d.tags,d.created_at,d.archived,d.deleted_at,
                (SELECT COUNT(*) FROM videos v JOIN batches b ON b.id=v.batch_id
                WHERE v.dataset_id=d.id AND v.deleted_at IS NULL AND b.deleted_at IS NULL) AS video_count,
                (SELECT COUNT(*) FROM photos p JOIN batches b ON b.id=p.batch_id
                WHERE p.dataset_id=d.id AND p.deleted_at IS NULL AND b.deleted_at IS NULL) AS count,
                cover.original AS cover, cover.processing AS cover_processing
                FROM datasets d LEFT JOIN photos cover ON cover.id=(
                SELECT p.id FROM photos p JOIN batches b ON b.id=p.batch_id
                WHERE p.dataset_id=d.id AND p.deleted_at IS NULL AND b.deleted_at IS NULL
                ORDER BY p.created_at DESC,p.rowid DESC LIMIT 1)
                WHERE d.deleted_at IS NULL AND (? OR d.archived=0)
                ORDER BY d.created_at DESC
            """,
                    (int(include_archived),),
                )
            ]
        for dataset in datasets:
            processing = dataset.pop("cover_processing")
            if dataset["cover"]:
                dataset["cover"] = photo_preview(dict(original=dataset["cover"], processing=processing))
        return datasets

    def save_dataset(self, name, description="", tags="", dataset_id=None):
        name = check_name(name)
        with self._write_lock, self.connect() as db:
            if dataset_id:
                db.execute(
                    "UPDATE datasets SET name=?,description=?,tags=? WHERE id=?",
                    (name, description, tags, dataset_id),
                )
            else:
                dataset_id = uid()
                db.execute(
                    "INSERT INTO datasets(id,name,description,tags,created_at) VALUES(?,?,?,?,?)",
                    (dataset_id, name, description, tags, now()),
                )
        return dataset_id

    def archive_dataset(self, dataset_id, archived):
        with self._write_lock, self.connect() as db:
            db.execute("UPDATE datasets SET archived=? WHERE id=?", (int(archived), dataset_id))

    def batches(self, dataset_id):
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT id,dataset_id,name,defaults,created_at,deleted_at FROM batches
                    WHERE dataset_id=? AND deleted_at IS NULL ORDER BY created_at DESC""",
                    (dataset_id,),
                )
            ]

    def save_batch(self, dataset_id, name, defaults=None, batch_id=None):
        name = check_name(name)
        with self._write_lock, self.connect() as db:
            if batch_id:
                db.execute(
                    "UPDATE batches SET name=?, defaults=? WHERE id=? AND dataset_id=?",
                    (name, dump(defaults or {}), batch_id, dataset_id),
                )
            else:
                batch_id = uid()
                db.execute(
                    "INSERT INTO batches(id,dataset_id,name,defaults,created_at) VALUES(?,?,?,?,?)",
                    (batch_id, dataset_id, name, dump(defaults or {}), now()),
                )
        return batch_id

    def _active_batch(self, db, dataset_id, batch_id):
        row = db.execute(
            """SELECT b.id,b.dataset_id,b.name,b.storage_folder
            FROM batches b JOIN datasets d ON d.id=b.dataset_id
            WHERE b.id=? AND b.dataset_id=? AND b.deleted_at IS NULL
            AND d.deleted_at IS NULL AND d.archived=0""",
            (batch_id, dataset_id),
        ).fetchone()
        if row is None:
            raise ValueError("请选择未归档数据集中的有效批次")
        return row

    @staticmethod
    def _storage_folder(db, table, record, fallback):
        folder = record["storage_folder"]
        if folder is None:
            folder = storage_folder_name(record["name"], record["id"], fallback)
            db.execute(f"UPDATE {table} SET storage_folder=? WHERE id=?", (folder, record["id"]))
        return folder

    def _batch_path(self, db, batch):
        dataset = db.execute(
            "SELECT id,name,storage_folder FROM datasets WHERE id=?", (batch["dataset_id"],)
        ).fetchone()
        dataset_folder = self._storage_folder(db, "datasets", dataset, "dataset")
        batch_folder = self._storage_folder(db, "batches", batch, "batch")
        return f"datasets/{dataset_folder}/{batch_folder}"

    def templates(self, dataset_id):
        with self.connect() as db:
            return [
                dict(r) | {"regions": json.loads(r["regions"])}
                for r in db.execute(
                    "SELECT * FROM templates WHERE dataset_id=? ORDER BY created_at DESC", (dataset_id,)
                )
            ]

    def save_template(self, dataset_id, name, width, height, regions):
        name = check_name(name)
        regions = check_regions(regions, width, height)
        if not regions:
            raise ValueError("请先绘制至少一个热区")
        with self._write_lock, self.connect() as db:
            version = db.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM templates WHERE dataset_id=? AND name=?",
                (dataset_id, name),
            ).fetchone()[0]
            template_id = uid()
            db.execute(
                "INSERT INTO templates VALUES(?,?,?,?,?,?,?,?)",
                (template_id, dataset_id, name, version, width, height, dump(regions), now()),
            )
        return dict(
            id=template_id,
            dataset_id=dataset_id,
            name=name,
            version=version,
            width=width,
            height=height,
            regions=regions,
        )

    def _processing(self, image, regions, staging, original, template, version=1, *, compress_level=6):
        regions = check_regions(regions, *image.size)
        original = PurePosixPath(original)
        directory = self.path(original.parent.as_posix())
        crops = []
        for index, region in enumerate(regions, 1):
            name = unique_image_name(
                f"{original.stem}_v{version}_{index:02d}.png", "crop", directory=directory,
            )
            x, y, w, h = (region[k] for k in ("x", "y", "w", "h"))
            image.crop((x, y, x + w, y + h)).save(staging / name, "PNG", compress_level=compress_level)
            crops.append(dict(region=region, path=original.with_name(name).as_posix()))
        return dict(version=version, created_at=now(), template=template, crops=crops)

    def add_photo(
        self,
        source,
        dataset_id,
        batch_id,
        *,
        sample_id="",
        tags="",
        note="",
        custom=None,
        camera=None,
        regions=None,
        template=None,
        png_compress_level=6,
        rotation_degrees=0,
    ):
        if type(rotation_degrees) is not int or rotation_degrees not in PHOTO_ROTATION_ANGLES:
            raise ValueError("图片旋转角度必须为 0°、90°、180° 或 270°")
        with self._write_lock, self._publishing_media() as published, self.connect() as db:
            batch = self._active_batch(db, dataset_id, batch_id)
            if shutil.disk_usage(self.root).free < 100 * 1024 * 1024:
                raise OSError("工作区剩余空间不足 100 MB，请清理磁盘")
            photo_id = uid()
            staging = self.root / ".staging" / photo_id
            staging.mkdir()
            try:
                if isinstance(source, Image.Image):
                    image = ImageOps.exif_transpose(source).convert("RGB")
                else:
                    with Image.open(source) as opened:
                        image = ImageOps.exif_transpose(opened).convert("RGB")
                if image.width * image.height > IMAGE_LIMIT:
                    raise ValueError("图像超过一亿像素")
                if rotation_degrees:
                    if regions:
                        regions = rotate_regions(
                            check_regions(regions, *image.size), *image.size, rotation_degrees
                        )
                    image = image.transpose(_PHOTO_TRANSPOSE[rotation_degrees])
                folder = self._batch_path(db, batch)
                original_name = unique_image_name(image_filename(), photo_id, directory=self.path(folder))
                original = f"{folder}/{original_name}"
                image.save(staging / original_name, "PNG", compress_level=png_compress_level)
                history = []
                if regions:
                    history.append(
                        self._processing(
                            image, regions, staging, original, template, compress_level=png_compress_level
                        )
                    )
                metadata = dict(
                    custom=custom or {},
                    camera=camera or {},
                    source_name=Path(source).name if isinstance(source, (str, Path)) else "camera",
                )
                if rotation_degrees:
                    metadata["rotation_degrees"] = rotation_degrees
                for path in [original, *(crop["path"] for version in history for crop in version["crops"])]:
                    final = self.path(path)
                    self._publish_file(staging / final.name, final, published)
                db.execute(
                    """INSERT INTO photos(id,dataset_id,batch_id,created_at,sample_id,tags,note,
                    metadata,width,height,original,processing) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        photo_id,
                        dataset_id,
                        batch_id,
                        now(),
                        sample_id,
                        tags,
                        note,
                        dump(metadata),
                        image.width,
                        image.height,
                        original,
                        dump(history),
                    ),
                )
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        return photo_id

    @staticmethod
    def _query(dataset_id=None, batch_id=None, search="", date_from="", date_to=""):
        sql = """FROM photos p JOIN datasets d ON p.dataset_id=d.id JOIN batches b ON p.batch_id=b.id
            WHERE p.deleted_at IS NULL AND d.deleted_at IS NULL AND b.deleted_at IS NULL"""
        args = []
        for value, clause in (
            (dataset_id, "p.dataset_id=?"),
            (batch_id, "p.batch_id=?"),
            (date_from, "p.created_at>=?"),
            (date_to, "p.created_at<?"),
        ):
            if value:
                sql += " AND " + clause
                args.append(value)
        if search.strip():
            sql += " AND (p.sample_id LIKE ? ESCAPE '\\' OR p.tags LIKE ? ESCAPE '\\' OR p.note LIKE ? ESCAPE '\\')"
            escaped = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.extend([f"%{escaped}%"] * 3)
        return sql, args

    def photos(self, *, offset=0, limit=100, **filters):
        sql, args = self._query(**filters)
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT p.*,b.name AS batch_name,d.name AS dataset_name "
                    + sql
                    + " ORDER BY p.created_at DESC,p.rowid DESC LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                )
            ]

    def count_photos(self, **filters):
        sql, args = self._query(**filters)
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) " + sql, args).fetchone()[0]

    def _media_query(self, *, media_type="all", **filters):
        if media_type not in {"all", "photo", "video"}:
            raise ValueError("无效的素材类型")
        sql, args = self._query(**filters)
        fields = (
            "p.id,p.dataset_id,p.batch_id,p.created_at,p.sample_id,p.tags,p.note,"
            "p.metadata,p.original,b.name AS batch_name,d.name AS dataset_name,p.rowid AS capture_order"
        )
        queries, parameters = [], []
        if media_type in {"all", "photo"}:
            queries.append(
                f"SELECT {fields},'photo' AS media_type,p.width,p.height,p.processing,"
                "NULL AS duration_ms " + sql
            )
            parameters.extend(args)
        if media_type in {"all", "video"}:
            queries.append(
                f"SELECT {fields},'video' AS media_type,NULL AS width,NULL AS height,"
                "'[]' AS processing,p.duration_ms " + sql.replace("FROM photos p", "FROM videos p")
            )
            parameters.extend(args)
        return " UNION ALL ".join(queries), parameters

    def media(self, *, offset=0, limit=100, **filters):
        sql, args = self._media_query(**filters)
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    f"SELECT * FROM ({sql}) "
                    "ORDER BY created_at DESC,capture_order DESC,id DESC,media_type LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                )
            ]

    def media_counts(self, **filters):
        sql, args = self._media_query(**filters)
        with self.connect() as db:
            return {"photo": 0, "video": 0} | dict(
                db.execute(f"SELECT media_type,COUNT(*) FROM ({sql}) GROUP BY media_type", args)
            )

    def photo(self, photo_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
        if row is None:
            raise ValueError("图片已被删除")
        return dict(row)

    def update_photos(self, photo_ids, **changes):
        allowed = {"sample_id", "tags", "note", "custom"}
        if not changes or not changes.keys() <= allowed:
            raise ValueError("无效的图片字段")
        with self._write_lock, self.connect() as db:
            custom = changes.pop("custom", None)
            if changes:
                db.executemany(
                    "UPDATE photos SET " + ",".join(f"{key}=?" for key in changes) + " WHERE id=?",
                    [(*changes.values(), photo_id) for photo_id in photo_ids],
                )
            if custom is not None:
                if not isinstance(custom, dict) or not all(isinstance(v, str) for v in custom.values()):
                    raise ValueError("自定义信息必须为文本字段")
                for photo_id in photo_ids:
                    record = db.execute("SELECT metadata FROM photos WHERE id=?", (photo_id,)).fetchone()
                    if record:
                        metadata = json.loads(record[0])
                        metadata["custom"] = custom
                        db.execute("UPDATE photos SET metadata=? WHERE id=?", (dump(metadata), photo_id))

    def move_photos(self, photo_ids, dataset_id, batch_id, *, cancel=None, progress=None):
        photo_ids = list(dict.fromkeys(photo_ids))
        old_files = []
        with self._write_lock:
            with self._publishing_media() as published, self.connect() as db:
                batch = self._active_batch(db, dataset_id, batch_id)
                destination = None
                for index, photo_id in enumerate(photo_ids, 1):
                    if cancel is not None and cancel.is_set():
                        raise Cancelled("已取消移动图片")
                    photo = db.execute(
                        "SELECT batch_id,original,processing FROM photos WHERE id=?",
                        (photo_id,),
                    ).fetchone()
                    if photo is not None and photo["batch_id"] != batch_id:
                        history = json.loads(photo["processing"])
                        crops = [crop for version in history for crop in version["crops"]]
                        paths = [photo["original"], *(crop["path"] for crop in crops)]
                        grouped_paths = dict.fromkeys(path for path in paths if path.startswith("datasets/"))
                        if grouped_paths and destination is None:
                            destination = self._batch_path(db, batch)
                        mapping = {
                            path: self._link_photo_file(path, destination, photo_id, published)
                            for path in grouped_paths
                        }
                        old_files.extend(self.path(path) for path in mapping)
                        for crop in crops:
                            crop["path"] = mapping.get(crop["path"], crop["path"])
                        db.execute(
                            "UPDATE photos SET dataset_id=?,batch_id=?,original=?,processing=? WHERE id=?",
                            (
                                dataset_id,
                                batch_id,
                                mapping.get(photo["original"], photo["original"]),
                                dump(history) if mapping else photo["processing"],
                                photo_id,
                            ),
                        )
                    if progress:
                        progress(index, len(photo_ids))
                if cancel is not None and cancel.is_set():
                    raise Cancelled("已取消移动图片")
            # After commit, orphan cleanup can be retried at startup if a file is busy.
            for path in old_files:
                with suppress(OSError):
                    self._remove_media_file(path)

    def _link_photo_file(self, old_path, folder, photo_id, published):
        source = self.path(old_path)
        directory = self.path(folder)
        name = unique_image_name(PurePosixPath(old_path).name, photo_id, directory=directory)
        target = directory / name
        directory.mkdir(parents=True, exist_ok=True)
        try:
            try:
                os.link(source, target)
            except OSError:
                with source.open("rb") as src, target.open("xb") as dst:
                    published.append(target)
                    shutil.copyfileobj(src, dst)
            else:
                published.append(target)
        except BaseException:
            self._prune_media_dirs(directory)
            raise
        return f"{folder}/{name}"

    def reprocess(self, photo_id, template):
        with self._write_lock, self._publishing_media() as published, self.connect() as db:
            photo = self.photo(photo_id)
            regions = template_regions_for_photo(photo, template)
            history = json.loads(photo["processing"])
            version = max((p["version"] for p in history), default=0) + 1
            staging = self.root / ".staging" / uid()
            staging.mkdir()
            try:
                batch = db.execute(
                    "SELECT id,dataset_id,name,storage_folder FROM batches WHERE id=?", (photo["batch_id"],)
                ).fetchone()
                original = f"{self._batch_path(db, batch)}/{PurePosixPath(photo['original']).name}"
                with Image.open(self.path(photo["original"])) as image:
                    processing = self._processing(image, regions, staging, original, template, version)
                for crop in processing["crops"]:
                    final = self.path(crop["path"])
                    self._publish_file(staging / final.name, final, published)
                history.append(processing)
                db.execute("UPDATE photos SET processing=? WHERE id=?", (dump(history), photo_id))
            finally:
                shutil.rmtree(staging, ignore_errors=True)

    def trash(self, kind, ids):
        table = {"dataset": "datasets", "batch": "batches", "photo": "photos", "video": "videos"}[kind]
        with self._write_lock, self.connect() as db:
            db.executemany(f"UPDATE {table} SET deleted_at=? WHERE id=?", [(now(), i) for i in ids])

    def trash_items(self):
        with self.connect() as db:
            result = []
            for kind, table, label in (
                ("dataset", "datasets", "name"),
                ("batch", "batches", "name"),
                ("photo", "photos", "sample_id"),
                ("video", "videos", "sample_id"),
            ):
                result.extend(
                    dict(r) | {"kind": kind}
                    for r in db.execute(
                        f"SELECT id,{label} AS name,deleted_at FROM {table} WHERE deleted_at IS NOT NULL"
                    )
                )
            return sorted(result, key=lambda r: r["deleted_at"], reverse=True)

    def restore(self, kind, record_id):
        table = {"dataset": "datasets", "batch": "batches", "photo": "photos", "video": "videos"}[kind]
        with self._write_lock, self.connect() as db:
            if kind in ("photo", "video"):
                row = db.execute(
                    f"SELECT dataset_id,batch_id FROM {table} WHERE id=?", (record_id,)
                ).fetchone()
                if row:
                    db.execute("UPDATE batches SET deleted_at=NULL WHERE id=?", (row["batch_id"],))
                    db.execute("UPDATE datasets SET deleted_at=NULL WHERE id=?", (row["dataset_id"],))
            elif kind == "batch":
                db.execute(
                    "UPDATE datasets SET deleted_at=NULL WHERE id=(SELECT dataset_id FROM batches WHERE id=?)",
                    (record_id,),
                )
            db.execute(f"UPDATE {table} SET deleted_at=NULL WHERE id=?", (record_id,))

    def empty_trash(self):
        with self._write_lock, self.connect() as db:
            photos = list(
                db.execute("""SELECT p.id,p.original,p.processing FROM photos p JOIN datasets d ON d.id=p.dataset_id
                JOIN batches b ON b.id=p.batch_id WHERE p.deleted_at IS NOT NULL
                OR d.deleted_at IS NOT NULL OR b.deleted_at IS NOT NULL""")
            )
            db.executemany("DELETE FROM photos WHERE id=?", [(photo["id"],) for photo in photos])
            videos = list(
                db.execute("""SELECT p.id,p.original FROM videos p
                JOIN datasets d ON d.id=p.dataset_id JOIN batches b ON b.id=p.batch_id
                WHERE p.deleted_at IS NOT NULL OR d.deleted_at IS NOT NULL OR b.deleted_at IS NOT NULL""")
            )
            db.executemany("DELETE FROM videos WHERE id=?", [(r["id"],) for r in videos])
            db.execute(
                "DELETE FROM templates WHERE dataset_id IN (SELECT id FROM datasets WHERE deleted_at IS NOT NULL)"
            )
            db.execute(
                "DELETE FROM batches WHERE deleted_at IS NOT NULL OR dataset_id IN (SELECT id FROM datasets WHERE deleted_at IS NOT NULL)"
            )
            db.execute("DELETE FROM datasets WHERE deleted_at IS NOT NULL")
            db.commit()
            for photo in photos:
                for path in self._photo_paths(photo):
                    self._remove_media_file(self.path(path))
            for video in videos:
                self._remove_media_file(self.path(video["original"]))

    def export_zip(
        self,
        destination,
        dataset_id,
        *,
        filters=None,
        crops_only=False,
        cancel: threading.Event | None = None,
        progress: Callable | None = None,
    ):
        cancel = cancel or threading.Event()
        destination = Path(destination)
        temporary = destination.with_name(destination.name + "." + uid() + ".partial")
        # Serializing archive-changing work yields a coherent snapshot even during recropping or deletion.
        with self._write_lock:
            with self.connect() as db:
                ds = db.execute(
                    """SELECT id,name,description,tags,created_at,archived,deleted_at
                    FROM datasets WHERE id=? AND deleted_at IS NULL""", (dataset_id,)
                ).fetchone()
                if ds is None:
                    raise ValueError("数据集不存在")
            filters = dict(filters or {})
            media_type = filters.pop("media_type", "all")
            if media_type not in {"all", "photo", "video"}:
                raise ValueError("无效的素材类型")
            photos = [] if media_type == "video" else self.photos(dataset_id=dataset_id, limit=-1, **filters)
            videos = (
                [] if crops_only or media_type == "photo" else self.videos(dataset_id=dataset_id, **filters)
            )
            if not photos and not videos:
                raise ValueError("当前范围没有可导出的图片或视频")
            total = len(photos) + len(videos)
            batches = self.batches(dataset_id)
            manifest = dict(
                format="fieldwork",
                version=2 if videos else 1,
                complete=not crops_only,
                exported_at=now(),
                dataset=dict(ds),
                batches=batches,
                templates=self.templates(dataset_id),
                photos=[],
                videos=[],
                files={},
            )
            reserved_names = set()
            try:
                with zipfile.ZipFile(
                    temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True
                ) as archive:
                    csv_file = io.StringIO(newline="")
                    writer = csv.writer(csv_file)
                    writer.writerow(
                        [
                            "photo_id",
                            "sample_id",
                            "batch",
                            "created_at",
                            "tags",
                            "note",
                            "custom",
                            "original",
                            "crops",
                        ]
                    )
                    for index, photo in enumerate(photos):
                        if cancel.is_set():
                            raise Cancelled("已取消导出")
                        history = json.loads(photo["processing"])
                        mapping = {}
                        # Export storage-independent paths so older archive readers can restore the ZIP.
                        for path in self._photo_paths(photo):
                            if path in mapping:
                                continue
                            if cancel.is_set():
                                raise Cancelled("已取消导出")
                            name = unique_image_name(
                                PurePosixPath(path).name, photo["id"], reserved=reserved_names
                            )
                            reserved_names.add(filename_key(name))
                            wire_path = mapping[path] = f"images/{name}"
                            is_original = path == photo["original"]
                            if crops_only and is_original:
                                continue
                            data = self.path(path).read_bytes()
                            export_path = f"{'originals' if is_original else 'crops'}/{name}"
                            archive.writestr(export_path, data)
                            manifest["files"][wire_path] = dict(
                                path=export_path, sha256=hashlib.sha256(data).hexdigest()
                            )
                        original = mapping[photo["original"]]
                        for version in history:
                            for crop in version["crops"]:
                                crop["path"] = mapping[crop["path"]]
                        manifest["photos"].append(dict(photo, original=original, processing=dump(history)))
                        writer.writerow(
                            [
                                photo["id"],
                                photo["sample_id"],
                                photo["batch_name"],
                                photo["created_at"],
                                photo["tags"],
                                photo["note"],
                                json.loads(photo["metadata"]).get("custom", {}),
                                "" if crops_only else manifest["files"][original]["path"],
                                ";".join(
                                    manifest["files"][c["path"]]["path"] for p in history for c in p["crops"]
                                ),
                            ]
                        )
                        if progress:
                            progress(index + 1, total)
                    for index, video in enumerate(videos):
                        path = video["original"]
                        wire_path = f"videos/{video['id']}.mp4"
                        with (
                            self.path(path).open("rb") as src,
                            archive.open(wire_path, "w", force_zip64=True) as dst,
                        ):
                            sha = copy_hashed(src, dst, cancel)
                        manifest["files"][wire_path] = dict(path=wire_path, sha256=sha)
                        manifest["videos"].append(dict(video, original=wire_path))
                        if progress:
                            progress(len(photos) + index + 1, total)
                    archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                    archive.writestr("metadata.csv", "\ufeff" + csv_file.getvalue())
                    archive.writestr("templates.json", dump(manifest["templates"]))
                if cancel.is_set():
                    raise Cancelled("已取消导出")
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        return total

    def import_zip(self, source, *, cancel=None, progress=None):
        cancel = cancel or threading.Event()
        transaction_dir = self.root / ".staging" / uid()
        transaction_dir.mkdir()
        try:
            with self._write_lock, self._publishing_media() as published, zipfile.ZipFile(source) as archive:
                infos = archive.infolist()
                names = [i.filename for i in infos]
                if len(names) != len(set(names)):
                    raise ValueError("压缩包含重复文件路径")
                for name in names:
                    p = PurePosixPath(name)
                    if p.is_absolute() or ".." in p.parts or "\\" in name or ":" in name:
                        raise ValueError("压缩包包含不安全路径")
                size = sum(i.file_size for i in infos)
                if size + 100 * 1024 * 1024 > shutil.disk_usage(self.root).free:
                    raise OSError("磁盘空间不足以恢复压缩包")
                if archive.getinfo("manifest.json").file_size > 100 * 1024 * 1024:
                    raise ValueError("清单文件过大")
                manifest = json.loads(archive.read("manifest.json"))
                if manifest.get("format") != "fieldwork" or manifest.get("version") not in (1, 2):
                    raise ValueError("不支持的归档格式或版本")
                if not manifest.get("complete"):
                    raise ValueError("此压缩包仅包含裁剪图，不能完整恢复工作区")
                dataset_id = uid()
                ds = manifest["dataset"]
                dataset_name = check_name(ds["name"])
                dataset_folder = storage_folder_name(dataset_name, dataset_id, "dataset")
                batch_ids = {b["id"]: uid() for b in manifest["batches"]}
                if len(batch_ids) != len(manifest["batches"]):
                    raise ValueError("批次编号重复")
                used_batches = {item["batch_id"] for kind in ("photos", "videos") for item in manifest.get(kind, [])}
                batch_folders = {
                    b["id"]: storage_folder_name(b["name"], batch_ids[b["id"]], "batch")
                    for b in manifest["batches"] if b["id"] in used_batches
                }
                records = []
                media_moves = []
                planned_names = set()
                video_records = []
                video_ids = set()
                total = len(manifest["photos"]) + len(manifest.get("videos", []))
                photo_ids = set()
                for index, photo in enumerate(manifest["photos"]):
                    if cancel.is_set():
                        raise Cancelled("已取消导入")
                    if photo["id"] in photo_ids:
                        raise ValueError("图片编号重复")
                    photo_ids.add(photo["id"])
                    photo_id = uid()
                    destination = f"datasets/{dataset_folder}/{batch_folders[photo['batch_id']]}"
                    folder = transaction_dir / photo_id
                    folder.mkdir()
                    history = json.loads(photo["processing"])
                    paths = [photo["original"]] + [c["path"] for p in history for c in p["crops"]]
                    mapping = {}
                    original_name = PurePosixPath(photo["original"]).name
                    if "\\" in original_name or ":" in original_name or "\x00" in original_name:
                        raise ValueError("图片关联路径不正确")
                    original_name = unique_image_name(original_name, photo_id, reserved=planned_names)
                    planned_names.add(filename_key(original_name))
                    crop_names = {}
                    for version in history:
                        for crop_index, crop in enumerate(version["crops"], 1):
                            name = unique_image_name(
                                f"{Path(original_name).stem}_v{int(version['version'])}_{crop_index:02d}.png",
                                photo_id,
                                reserved=planned_names,
                            )
                            crop_names[crop["path"]] = name
                            planned_names.add(filename_key(name))
                    for old in paths:
                        parts = PurePosixPath(old).parts
                        legacy = len(parts) >= 3 and parts[1] == photo["id"]
                        flat = len(parts) == 2
                        if (not (legacy or flat) or parts[0] != "images" or ".." in parts
                                or "\\" in old or ":" in old or "\x00" in old
                                or PurePosixPath(old).suffix != ".png" or old in mapping):
                            raise ValueError("图片关联路径不正确")
                        entry = manifest["files"][old]
                        data = archive.read(entry["path"])
                        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                            raise ValueError("文件校验失败：" + entry["path"])
                        with Image.open(io.BytesIO(data)) as image:
                            image.verify()
                        name = original_name if old == photo["original"] else crop_names[old]
                        target = folder / name
                        target.write_bytes(data)
                        mapping[old] = f"{destination}/{name}"
                        media_moves.append((target, self.path(mapping[old])))
                    for p in history:
                        for c in p["crops"]:
                            c["path"] = mapping[c["path"]]
                    records.append(
                        (
                            photo_id,
                            dataset_id,
                            batch_ids[photo["batch_id"]],
                            photo["created_at"],
                            photo["sample_id"],
                            photo["tags"],
                            photo["note"],
                            photo["metadata"],
                            photo["width"],
                            photo["height"],
                            mapping[photo["original"]],
                            dump(history),
                        )
                    )
                    if progress:
                        progress(index + 1, total)
                for index, video in enumerate(manifest.get("videos", [])):
                    old_id = video["id"]
                    if old_id in video_ids or video["original"] != f"videos/{old_id}.mp4":
                        raise ValueError("视频编号重复或关联路径不正确")
                    video_ids.add(old_id)
                    video_id = uid()
                    folder = transaction_dir / "videos"
                    folder.mkdir(exist_ok=True)
                    entry = manifest["files"][video["original"]]
                    staged = folder / f"{video_id}.mp4"
                    with archive.open(entry["path"]) as src, staged.open("wb") as dst:
                        sha = copy_hashed(src, dst, cancel)
                    if sha != entry["sha256"]:
                        raise ValueError("视频校验失败：" + entry["path"])
                    destination = f"datasets/{dataset_folder}/{batch_folders[video['batch_id']]}/{video_id}.mp4"
                    media_moves.append((staged, self.path(destination)))
                    video_records.append(
                        (
                            video_id,
                            dataset_id,
                            batch_ids[video["batch_id"]],
                            video["created_at"],
                            video["sample_id"],
                            video["tags"],
                            video["note"],
                            video["metadata"],
                            video["duration_ms"],
                            destination,
                        )
                    )
                    if progress:
                        progress(len(manifest["photos"]) + index + 1, total)
                if cancel.is_set():
                    raise Cancelled("已取消导入")
                with self.connect() as db:
                    db.execute(
                        """INSERT INTO datasets(id,name,description,tags,created_at,archived,storage_folder)
                        VALUES(?,?,?,?,?,?,?)""",
                        (
                            dataset_id,
                            dataset_name,
                            ds["description"],
                            ds["tags"],
                            ds["created_at"],
                            ds["archived"],
                            dataset_folder if used_batches else None,
                        ),
                    )
                    for b in manifest["batches"]:
                        db.execute(
                            """INSERT INTO batches(id,dataset_id,name,defaults,created_at,storage_folder)
                            VALUES(?,?,?,?,?,?)""",
                            (batch_ids[b["id"]], dataset_id, b["name"], b["defaults"], b["created_at"],
                             batch_folders.get(b["id"])),
                        )
                    for t in manifest["templates"]:
                        db.execute(
                            "INSERT INTO templates VALUES(?,?,?,?,?,?,?,?)",
                            (
                                uid(),
                                dataset_id,
                                t["name"],
                                t["version"],
                                t["width"],
                                t["height"],
                                dump(t["regions"]),
                                t["created_at"],
                            ),
                        )
                    for staged, final in media_moves:
                        self._publish_file(staged, final, published)
                    db.executemany(
                        """INSERT INTO photos(id,dataset_id,batch_id,created_at,sample_id,tags,note,
                        metadata,width,height,original,processing) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        records,
                    )
                    db.executemany(
                        """INSERT INTO videos(id,dataset_id,batch_id,created_at,sample_id,tags,note,
                        metadata,duration_ms,original) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        video_records,
                    )
            return dataset_id
        finally:
            shutil.rmtree(transaction_dir, ignore_errors=True)

    def backup(self, destination, *, cancel=None, progress=None):
        cancel = cancel or threading.Event()
        temporary = Path(destination).with_name(Path(destination).name + "." + uid() + ".partial")
        staging = self.root / ".staging" / uid()
        staging.mkdir()
        try:
            with self._write_lock:
                backup_db = staging / "archive.sqlite3"
                with self.connect() as db, closing(sqlite3.connect(backup_db)) as target:
                    db.backup(target)
                    target.row_factory = sqlite3.Row
                    files = {"archive.sqlite3": backup_db}
                    for row in target.execute("SELECT original,processing FROM photos"):
                        for path in self._photo_paths(row):
                            files[path] = self.path(path)
                    if target.execute("PRAGMA user_version").fetchone()[0] >= 2:
                        for (path,) in target.execute("SELECT original FROM videos"):
                            files[path] = self.path(path)
                manifest = dict(format="fieldwork-workspace", version=1, files={})
                with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                    for i, (name, path) in enumerate(files.items()):
                        if cancel.is_set():
                            raise Cancelled("已取消工作区备份")
                        with path.open("rb") as src, archive.open(name, "w", force_zip64=True) as dst:
                            manifest["files"][name] = copy_hashed(src, dst, cancel)
                        if progress:
                            progress(i + 1, len(files))
                    archive.writestr("backup.json", dump(manifest))
                if cancel.is_set():
                    raise Cancelled("已取消工作区备份")
                os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def restore_backup(source, destination, *, cancel=None, progress=None):
        cancel = cancel or threading.Event()
        destination = Path(destination).resolve()
        if destination.exists():
            raise ValueError("恢复目标已存在，请选择新位置")
        staging = destination.with_name(".fieldwork-restore-" + uid())
        staging.mkdir(parents=True)
        try:
            with zipfile.ZipFile(source) as archive:
                infos = archive.infolist()
                if len({i.filename for i in infos}) != len(infos):
                    raise ValueError("备份包含重复文件路径")
                if sum(i.file_size for i in infos) + 100 * 1024 * 1024 > shutil.disk_usage(staging).free:
                    raise OSError("恢复位置剩余空间不足")
                if archive.getinfo("backup.json").file_size > 100 * 1024 * 1024:
                    raise ValueError("备份清单过大")
                manifest = json.loads(archive.read("backup.json"))
                if manifest.get("format") != "fieldwork-workspace" or manifest.get("version") != 1:
                    raise ValueError("请选择完整工作区备份；数据集归档请在首页导入")
                for i, (name, sha) in enumerate(manifest["files"].items()):
                    if cancel.is_set():
                        raise Cancelled("已取消恢复")
                    p = PurePosixPath(name)
                    if p.is_absolute() or ".." in p.parts or "\\" in name or ":" in name:
                        raise ValueError("备份包含不安全路径")
                    if name != "archive.sqlite3" and not (
                        (len(p.parts) >= 2 and p.parts[0] == "images" and p.suffix == ".png")
                        or (len(p.parts) == 2 and p.parts[0] == "videos" and p.suffix == ".mp4")
                        or (len(p.parts) == 4 and p.parts[0] == "datasets" and p.suffix in {".png", ".mp4"})
                    ):
                        raise ValueError("备份包含未知文件")
                    target = staging.joinpath(*p.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(name) as src, target.open("wb") as dst:
                        actual_sha = copy_hashed(src, dst, cancel)
                    if actual_sha != sha:
                        raise ValueError("备份文件校验失败：" + name)
                    if progress:
                        progress(i + 1, len(manifest["files"]))
            if not (staging / "archive.sqlite3").is_file():
                raise ValueError("备份缺少数据库")
            with closing(sqlite3.connect(staging / "archive.sqlite3")) as db:
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("备份数据库损坏")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("备份数据库关联异常")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if not 1 <= version <= SCHEMA_VERSION:
                    raise ValueError("不支持此数据库版本")
                for original, processing in db.execute("SELECT original,processing FROM photos"):
                    for name in [original, *(c["path"] for p in json.loads(processing) for c in p["crops"])]:
                        target = (staging / name).resolve()
                        if not target.is_relative_to(staging) or not target.is_file():
                            raise ValueError("备份缺少关联图像")
                if version >= 2:
                    for (name,) in db.execute("SELECT original FROM videos"):
                        target = (staging / name).resolve()
                        if not target.is_relative_to(staging) or not target.is_file():
                            raise ValueError("备份缺少关联视频")
            if cancel.is_set():
                raise Cancelled("已取消恢复")
            os.replace(staging, destination)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
