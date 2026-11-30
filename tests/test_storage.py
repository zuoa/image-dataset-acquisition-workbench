import hashlib
import json
import re
import sqlite3
import threading
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from workbench.storage import Cancelled, Workspace


@pytest.fixture
def archive(tmp_path):
    workspace = Workspace(tmp_path / "中文实验")
    dataset = workspace.save_dataset("番茄表面", "成熟度实验", "实验,室内")
    batch = workspace.save_batch(dataset, "第一批", {"note": "自然光"})
    template = workspace.save_template(
        dataset, "中心热区", 120, 80, [dict(name="样本", x=10, y=12, w=30, h=20)]
    )
    image = Image.new("RGB", (120, 80), (30, 90, 160))
    image.paste((220, 50, 30), (10, 12, 40, 32))
    photo = workspace.add_photo(
        image,
        dataset,
        batch,
        sample_id="TOM-001",
        tags="红色",
        note="第一次",
        custom={"温度": "25°C"},
        regions=template["regions"],
        template=template,
    )
    return workspace, dataset, batch, template, photo


def test_capture_is_lossless_and_crop_coordinates_match(archive):
    workspace, _, _, _, photo_id = archive
    photo = workspace.photo(photo_id)
    original = Image.open(workspace.path(photo["original"]))
    processing = json.loads(photo["processing"])
    crop = Image.open(workspace.path(processing[0]["crops"][0]["path"]))
    assert original.size == (120, 80)
    assert crop.size == (30, 20)
    assert crop.getpixel((0, 0)) == (220, 50, 30)
    assert original.getpixel((0, 0)) == (30, 90, 160)


@pytest.mark.parametrize(
    ("degrees", "expected_region"),
    [(0, (1, 1, 3, 2)), (90, (2, 1, 2, 3)), (180, (3, 2, 3, 2)), (270, (1, 3, 2, 3))],
)
def test_photo_rotation_preserves_pixels_and_template_crops(tmp_path, degrees, expected_region):
    workspace = Workspace(tmp_path / "rotation")
    dataset = workspace.save_dataset("相机旋转")
    batch = workspace.save_batch(dataset, "第一批")
    image = Image.frombytes("RGB", (7, 5), bytes(range(105)))
    region = dict(name="样本", x=1, y=1, w=3, h=2)
    template = workspace.save_template(dataset, "相机坐标", *image.size, [region])
    photo_id = workspace.add_photo(
        image, dataset, batch, regions=[region], template=template, rotation_degrees=degrees
    )
    workspace.reprocess(photo_id, template)
    photo = workspace.photo(photo_id)
    expected = image.rotate(-degrees, expand=True)
    expected_crop = image.crop((1, 1, 4, 3)).rotate(-degrees, expand=True)
    assert (photo["width"], photo["height"]) == expected.size
    assert json.loads(photo["metadata"]).get("rotation_degrees", 0) == degrees
    with Image.open(workspace.path(photo["original"])) as original:
        assert original.tobytes() == expected.tobytes()
    versions = json.loads(photo["processing"])
    assert len(versions) == 2
    for version in versions:
        crop = version["crops"][0]
        assert tuple(crop["region"][key] for key in ("x", "y", "w", "h")) == expected_region
        with Image.open(workspace.path(crop["path"])) as saved_crop:
            assert saved_crop.size == expected_crop.size
            assert saved_crop.tobytes() == expected_crop.tobytes()


def test_zip_roundtrip_preserves_rotated_photo_and_its_template(tmp_path):
    workspace = Workspace(tmp_path / "archive")
    dataset = workspace.save_dataset("旋转归档")
    batch = workspace.save_batch(dataset, "批次")
    workspace.save_template(dataset, "左上热区", 7, 5, [dict(name="样本", x=0, y=0, w=3, h=2)])
    photo_id = workspace.add_photo(
        Image.frombytes("RGB", (7, 5), bytes(range(105))), dataset, batch, rotation_degrees=90
    )
    original = workspace.path(workspace.photo(photo_id)["original"]).read_bytes()
    archive = tmp_path / "rotation.zip"
    workspace.export_zip(archive, dataset)
    restored_dataset = workspace.import_zip(archive)
    restored = workspace.photos(dataset_id=restored_dataset)[0]
    assert workspace.path(restored["original"]).read_bytes() == original
    assert json.loads(restored["metadata"])["rotation_degrees"] == 90
    workspace.reprocess(restored["id"], workspace.templates(restored_dataset)[0])
    history = json.loads(workspace.photo(restored["id"])["processing"])
    with Image.open(workspace.path(history[0]["crops"][0]["path"])) as crop:
        assert crop.size == (2, 3)


def test_image_names_survive_capture_import_reprocessing_and_export(archive, tmp_path):
    workspace, dataset, batch, template, photo_id = archive
    source = tmp_path / "外部图片.jpg"
    Image.new("RGB", (120, 80), "teal").save(source)
    workspace.add_photo(source, dataset, batch, regions=template["regions"])
    workspace.reprocess(photo_id, template)
    paths = []
    for photo in workspace.photos():
        paths.append(photo["original"])
        for version in json.loads(photo["processing"]):
            for index, crop in enumerate(version["crops"], 1):
                assert Path(crop["path"]).name == (
                    f"{Path(photo['original']).stem}_v{version['version']}_{index:02d}.png"
                )
                paths.append(crop["path"])
    names = [Path(path).name for path in paths]
    assert len(names) == len(set(names)) == 5
    assert {Path(path).parent.as_posix() for path in paths} == {f"datasets/番茄表面--{dataset}/第一批--{batch}"}
    for photo in workspace.photos():
        name = Path(photo["original"]).name
        assert re.fullmatch(r"\d{8}_\d{6}_\d{6}_\d{6}\.png", name)
        datetime.strptime(name.rsplit("_", 1)[0], "%Y%m%d_%H%M%S_%f")

    destination = tmp_path / "named-images.zip"
    workspace.export_zip(destination, dataset)
    with zipfile.ZipFile(destination) as exported:
        manifest = json.loads(exported.read("manifest.json"))
        assert set(manifest["files"]) == {f"images/{name}" for name in names}
        originals = {photo["original"] for photo in manifest["photos"]}
        for original, entry in manifest["files"].items():
            assert Path(entry["path"]).name == Path(original).name
            assert entry["path"].startswith("originals/" if original in originals else "crops/")
    restored = workspace.import_zip(destination)
    restored_batch = workspace.batches(restored)[0]["id"]
    assert {Path(photo["original"]).parent.as_posix() for photo in workspace.photos(dataset_id=restored)} == {
        f"datasets/番茄表面--{restored}/第一批--{restored_batch}"
    }
    assert not (workspace.root / "images").exists()


@pytest.mark.parametrize(
    ("name", "dataset_prefix", "batch_prefix"),
    [
        ("自然光 / 第一批：A组", "自然光-第一批-A组", "自然光-第一批-A组"),
        (" /A\\B:C?*<>|. ", "A-B-C", "A-B-C"),
        ("..", "dataset", "batch"),
        ("***", "dataset", "batch"),
        ("CON", "CON", "CON"),
        ("中文" * 100, "中文" * 4, "中文" * 4),
    ],
)
def test_dataset_and_batch_tree_uses_safe_names_and_survives_renames(
    tmp_path, name, dataset_prefix, batch_prefix
):
    workspace = Workspace(tmp_path / "tree")
    dataset = workspace.save_dataset(name)
    batch = workspace.save_batch(dataset, name)
    same_name_batch = workspace.save_batch(dataset, name)
    image = Image.new("RGB", (8, 8), "teal")
    first = workspace.add_photo(image, dataset, batch)
    other = workspace.add_photo(image, dataset, same_name_batch)
    parent = f"datasets/{dataset_prefix}--{dataset}"
    folder = f"{parent}/{batch_prefix}--{batch}"
    assert Path(workspace.photo(first)["original"]).parent.as_posix() == folder
    assert Path(workspace.photo(other)["original"]).parent.as_posix() == f"{parent}/{batch_prefix}--{same_name_batch}"
    assert workspace.datasets()[0]["name"] == name.strip()
    assert {b["name"] for b in workspace.batches(dataset)} == {name.strip()}

    workspace.save_dataset("改名后的数据集", dataset_id=dataset)
    workspace.save_batch(dataset, "改名后的批次", batch_id=batch)
    workspace = Workspace(workspace.root)
    source = workspace.new_recording_path()
    source.write_bytes(b"video")
    workspace.add_video(source, dataset, batch, duration_ms=1)
    assert Path(workspace.videos()[0]["original"]).parent.as_posix() == folder


def test_same_filenames_across_batches_are_unique_in_dataset_zip(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path / "tree")
    dataset = workspace.save_dataset("实验")
    first = workspace.save_batch(dataset, "甲")
    second = workspace.save_batch(dataset, "乙")
    monkeypatch.setattr("workbench.storage.image_filename", lambda: "same.png")
    for batch, color in [(first, "red"), (second, "green")]:
        workspace.add_photo(
            Image.new("RGB", (8, 8), color), dataset, batch, sample_id=color,
            regions=[dict(name="中心", x=0, y=0, w=4, h=4)],
        )
    assert {Path(photo["original"]).name for photo in workspace.photos()} == {"same.png"}
    output = tmp_path / "dataset.zip"
    workspace.export_zip(output, dataset)
    with zipfile.ZipFile(output) as exported:
        names = exported.namelist()
        assert len(names) == len(set(names))
        assert len([name for name in names if name.startswith(("originals/", "crops/"))]) == 4
    imported = workspace.import_zip(output)
    for photo in workspace.photos(dataset_id=imported):
        for path in workspace._photo_paths(photo):
            with Image.open(workspace.path(path)) as image:
                assert image.getpixel((0, 0)) == Image.new("RGB", (1, 1), photo["sample_id"]).getpixel((0, 0))


def test_latest_photo_is_first_even_when_timestamps_match(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path / "photo-order")
    dataset = workspace.save_dataset("时间排序")
    batch = workspace.save_batch(dataset, "同一毫秒")
    ids = iter(["f" * 32, "a" * 32])
    monkeypatch.setattr("workbench.storage.uid", lambda: next(ids))
    older = workspace.add_photo(Image.new("RGB", (12, 8), "red"), dataset, batch)
    latest = workspace.add_photo(Image.new("RGB", (12, 8), "green"), dataset, batch)
    with workspace.connect() as db:
        db.execute("UPDATE photos SET created_at=?", ("2026-10-29T01:02:03.456+00:00",))
    for query in (workspace.photos, workspace.media):
        pages = query(dataset_id=dataset, limit=1) + query(dataset_id=dataset, limit=1, offset=1)
        assert [photo["id"] for photo in pages] == [latest, older]
    assert workspace.datasets()[0]["cover"] == workspace.photo(latest)["original"]


def test_fast_capture_png_preserves_all_original_and_crop_pixels(tmp_path):
    import random

    workspace = Workspace(tmp_path / "fast-capture")
    dataset = workspace.save_dataset("无损快速采集")
    batch = workspace.save_batch(dataset, "像素检查")
    source = Image.frombytes("RGB", (301, 199), random.Random(42).randbytes(301 * 199 * 3))
    photo_id = workspace.add_photo(
        source,
        dataset,
        batch,
        regions=[dict(name="中心", x=71, y=23, w=101, h=73)],
        png_compress_level=1,
    )
    record = workspace.photo(photo_id)
    with Image.open(workspace.path(record["original"])) as original:
        assert original.size == source.size
        assert original.tobytes() == source.tobytes()
    crop_path = json.loads(record["processing"])[0]["crops"][0]["path"]
    with Image.open(workspace.path(crop_path)) as cropped:
        assert cropped.tobytes() == source.crop((71, 23, 172, 96)).tobytes()


def test_invalid_crop_rolls_back_all_files_and_database(archive):
    workspace, dataset, batch, _, _ = archive
    before = set((workspace.root / "datasets").rglob("*"))
    with pytest.raises(ValueError):
        workspace.add_photo(
            Image.new("RGB", (120, 80)), dataset, batch, regions=[dict(name="bad", x=115, y=0, w=30, h=20)]
        )
    assert workspace.count_photos() == 1
    assert set((workspace.root / "datasets").rglob("*")) == before
    assert not list((workspace.root / ".staging").iterdir())


def test_reprocessing_preserves_original_and_history(archive):
    workspace, dataset, _, template, photo_id = archive
    path = workspace.path(workspace.photo(photo_id)["original"])
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    template2 = workspace.save_template(
        dataset, template["name"], 120, 80, [dict(name="新区域", x=0, y=0, w=10, h=10)]
    )
    assert template2["version"] == 2
    workspace.reprocess(photo_id, template2)
    history = json.loads(workspace.photo(photo_id)["processing"])
    assert len(history) == 2
    assert all(workspace.path(c["path"]).exists() for p in history for c in p["crops"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == checksum
    with pytest.raises(ValueError):
        workspace.reprocess(photo_id, dict(template2, width=121))


def test_full_export_import_preserves_metadata_and_versions(archive, tmp_path):
    workspace, dataset, _, template, photo_id = archive
    workspace.reprocess(photo_id, template)
    destination = tmp_path / "实验.zip"
    assert workspace.export_zip(destination, dataset) == 1
    with zipfile.ZipFile(destination) as z:
        assert "metadata.csv" in z.namelist()
        manifest = json.loads(z.read("manifest.json"))
        assert len(manifest["files"]) == 3
        assert any(name.startswith("originals/") for name in z.namelist())
        assert any(name.startswith("crops/") for name in z.namelist())
    restored = workspace.import_zip(destination)
    assert restored != dataset
    new = workspace.photos(dataset_id=restored)[0]
    assert new["id"] != photo_id
    assert new["sample_id"] == "TOM-001"
    assert json.loads(new["metadata"])["custom"] == {"温度": "25°C"}
    assert len(json.loads(new["processing"])) == 2
    assert (
        workspace.path(new["original"]).read_bytes()
        == workspace.path(workspace.photo(photo_id)["original"]).read_bytes()
    )


def test_corrupt_import_is_atomic(archive, tmp_path):
    workspace, dataset, _, _, _ = archive
    before = set((workspace.root / "datasets").rglob("*"))
    good, bad = tmp_path / "good.zip", tmp_path / "bad.zip"
    workspace.export_zip(good, dataset)
    with zipfile.ZipFile(good) as z, zipfile.ZipFile(bad, "w") as output:
        for name in z.namelist():
            output.writestr(name, b"broken" if name.startswith("originals/") else z.read(name))
    with pytest.raises(ValueError, match="校验失败"):
        workspace.import_zip(bad)
    assert len(workspace.datasets()) == 1
    assert set((workspace.root / "datasets").rglob("*")) == before
    assert not list((workspace.root / ".staging").iterdir())


def test_crop_only_package_cannot_be_restored(archive, tmp_path):
    workspace, dataset, _, _, _ = archive
    output = tmp_path / "crop.zip"
    workspace.export_zip(output, dataset, crops_only=True)
    with pytest.raises(ValueError, match="仅包含裁剪图"):
        workspace.import_zip(output)


def test_export_cancel_preserves_existing_destination(archive, tmp_path):
    workspace, dataset, _, _, _ = archive
    output = tmp_path / "archive.zip"
    output.write_bytes(b"previous archive")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        workspace.export_zip(output, dataset, cancel=cancel)
    assert output.read_bytes() == b"previous archive"
    assert not list(tmp_path.glob("*.partial"))


def test_reject_zip_traversal(archive, tmp_path):
    workspace, *_ = archive
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("../escape.png", "bad")
    with pytest.raises(ValueError, match="不安全"):
        workspace.import_zip(bad)
    assert not (tmp_path / "escape.png").exists()


def test_parent_trash_restore_does_not_restore_individually_deleted_photo(archive):
    workspace, dataset, batch, _, photo = archive
    workspace.trash("photo", [photo])
    workspace.trash("dataset", [dataset])
    workspace.restore("dataset", dataset)
    assert workspace.count_photos(dataset_id=dataset) == 0
    workspace.restore("photo", photo)
    assert workspace.count_photos(dataset_id=dataset) == 1
    workspace.trash("batch", [batch])
    assert workspace.count_photos() == 0
    workspace.restore("photo", photo)
    assert workspace.count_photos() == 1


def test_clear_trash_removes_children_but_keeps_moved_photos(archive):
    workspace, dataset, batch, _, photo = archive
    other = workspace.save_dataset("新数据集")
    other_batch = workspace.save_batch(other, "迁移批次")
    workspace.move_photos([photo], other, other_batch)
    workspace.trash("dataset", [dataset])
    workspace.empty_trash()
    assert workspace.count_photos() == 1
    assert workspace.path(workspace.photo(photo)["original"]).exists()
    workspace.trash("batch", [other_batch])
    workspace.empty_trash()
    assert workspace.count_photos() == 0
    assert not list((workspace.root / "datasets").iterdir())


def test_move_transfers_crops_and_rolls_back_the_whole_selection(archive, monkeypatch):
    workspace, dataset, batch, template, photo_id = archive
    workspace.reprocess(photo_id, template)
    old_paths = [workspace.path(path) for path in workspace._photo_paths(workspace.photo(photo_id))]
    original_name = old_paths[0].name
    monkeypatch.setattr("workbench.storage.image_filename", lambda: original_name)
    target_dataset = workspace.save_dataset("新数据集")
    target_batch = workspace.save_batch(target_dataset, "新批次")
    existing = workspace.add_photo(
        Image.new("RGB", (120, 80), "red"), target_dataset, target_batch, regions=template["regions"]
    )
    existing_paths = [workspace.path(path) for path in workspace._photo_paths(workspace.photo(existing))]
    existing_files = {path: path.read_bytes() for path in existing_paths}
    target = existing_paths[0].parent
    second = workspace.add_photo(Image.new("RGB", (8, 8)), dataset, batch)
    cancel = threading.Event()
    with pytest.raises(Cancelled, match="取消移动"):
        workspace.move_photos(
            [photo_id, second], target_dataset, target_batch,
            cancel=cancel, progress=lambda current, total: cancel.set(),
        )
    assert workspace.photo(photo_id)["batch_id"] == batch
    assert set(target.iterdir()) == set(existing_files)

    with workspace.connect() as db:
        db.execute(f"""CREATE TRIGGER reject_second_move BEFORE UPDATE OF batch_id ON photos
            WHEN OLD.id='{second}' BEGIN SELECT RAISE(ABORT, 'move rejected'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="move rejected"):
        workspace.move_photos([photo_id, second], target_dataset, target_batch)
    assert workspace.photo(photo_id)["batch_id"] == batch
    assert all(path.is_file() for path in old_paths)
    assert set(target.iterdir()) == set(existing_files)

    with workspace.connect() as db:
        db.execute("DROP TRIGGER reject_second_move")
    original_contents = [path.read_bytes() for path in old_paths]
    workspace.move_photos([photo_id, second], target_dataset, target_batch)
    moved = workspace.photo(photo_id)
    moved_paths = [workspace.path(path) for path in workspace._photo_paths(moved)]
    assert moved["dataset_id"] == target_dataset
    assert moved["batch_id"] == target_batch
    assert all(path.parent == target for path in moved_paths)
    assert [path.read_bytes() for path in moved_paths] == original_contents
    assert {path: path.read_bytes() for path in existing_files} == existing_files
    assert not any(path.exists() for path in old_paths)


def test_workspace_backup_preserves_trash(archive, tmp_path):
    workspace, _, _, _, photo = archive
    workspace.trash("photo", [photo])
    output, restored = tmp_path / "backup.zip", tmp_path / "restored"
    workspace.backup(output)
    Workspace.restore_backup(output, restored)
    other = Workspace(restored)
    assert len(other.trash_items()) == 1
    other.restore("photo", photo)
    assert other.count_photos() == 1
    assert other.path(other.photo(photo)["original"]).exists()


@pytest.mark.parametrize("per_photo_folder", [False, True])
def test_legacy_media_paths_stay_in_place_and_archives_remain_importable(archive, tmp_path, per_photo_folder):
    workspace, dataset, batch, template, photo_id = archive
    photo = workspace.photo(photo_id)
    history = json.loads(photo["processing"])
    folder = f"images/{photo_id}" if per_photo_folder else "images"
    workspace.path(folder).mkdir(parents=True)
    old_original = f"{folder}/{Path(photo['original']).name}"
    workspace.path(photo["original"]).rename(workspace.path(old_original))
    for version in history:
        crop_dir = f"{folder}/v{version['version']}" if per_photo_folder else folder
        workspace.path(crop_dir).mkdir(exist_ok=True)
        for crop in version["crops"]:
            old_crop = f"{crop_dir}/{Path(crop['path']).name}"
            workspace.path(crop["path"]).rename(workspace.path(old_crop))
            crop["path"] = old_crop
    source = workspace.new_recording_path()
    source.write_bytes(b"legacy video")
    video = workspace.add_video(source, dataset, batch, duration_ms=1)
    old_video = f"videos/{video}.mp4"
    workspace.path(old_video).parent.mkdir()
    workspace.path(workspace.videos()[0]["original"]).rename(workspace.path(old_video))
    with workspace.connect() as db:
        db.execute("UPDATE photos SET original=?,processing=? WHERE id=?",
                   (old_original, json.dumps(history), photo_id))
        db.execute("UPDATE videos SET original=? WHERE id=?", (old_video, video))
        db.execute("ALTER TABLE datasets DROP COLUMN storage_folder")
        db.execute("ALTER TABLE batches DROP COLUMN storage_folder")
        db.execute("PRAGMA user_version=2")

    reopened = Workspace(workspace.root)
    untouched = reopened.photo(photo_id)
    assert untouched["original"] == old_original
    assert json.loads(untouched["processing"]) == history
    assert reopened.videos()[0]["original"] == old_video
    with Image.open(reopened.path(old_original)) as image:
        assert image.getpixel((0, 0)) == (30, 90, 160)
    reopened.reprocess(photo_id, template)
    new_crop = reopened._photo_paths(reopened.photo(photo_id))[-1]
    assert new_crop.startswith(f"datasets/番茄表面--{dataset}/第一批--{batch}/")
    legacy_zip = tmp_path / "legacy.zip"
    reopened.export_zip(legacy_zip, dataset)
    imported_dataset = reopened.import_zip(legacy_zip)
    imported = reopened.photos(dataset_id=imported_dataset)[0]
    imported_paths = [reopened.path(path) for path in reopened._photo_paths(imported)]
    assert all(path.is_file() and path.parent.parent.name.endswith(imported_dataset) for path in imported_paths)
    assert reopened.path(reopened.videos(dataset_id=imported_dataset)[0]["original"]).read_bytes() == b"legacy video"

    reopened.move_photos([photo_id], imported_dataset, imported["batch_id"])
    paths = reopened._photo_paths(reopened.photo(photo_id))
    assert paths[:-1] == reopened._photo_paths(untouched)
    assert reopened.path(paths[-1]).parent == imported_paths[0].parent
    assert not reopened.path(new_crop).exists()

    backup = tmp_path / "mixed-backup.zip"
    reopened.trash("video", [video])
    reopened.backup(backup)
    restored = tmp_path / "restored"
    Workspace.restore_backup(backup, restored)
    restored_workspace = Workspace(restored)
    assert restored_workspace._photo_paths(restored_workspace.photo(photo_id)) == paths
    assert all(restored_workspace.path(path).is_file() for path in paths)
    restored_workspace.restore("video", video)
    assert restored_workspace.videos(dataset_id=dataset)[0]["original"] == old_video
    assert restored_workspace.path(old_video).read_bytes() == b"legacy video"


def test_search_literal_and_archived_dataset_write_protection(archive):
    workspace, dataset, batch, _, photo = archive
    workspace.update_photos([photo], tags="100%_safe")
    assert workspace.count_photos(search="%_") == 1
    assert workspace.count_photos(search="missing") == 0
    workspace.archive_dataset(dataset, True)
    assert len(workspace.datasets(False)) == 0
    with pytest.raises(ValueError):
        workspace.add_photo(Image.new("RGB", (10, 10)), dataset, batch)


def test_startup_recovers_orphaned_staging_and_uncommitted_photo(archive):
    workspace, _, _, _, photo_id = archive
    (workspace.root / ".staging" / "interrupted").mkdir()
    (workspace.root / "images" / "orphan").mkdir(parents=True)
    (workspace.root / "images" / "uncommitted.png").write_bytes(b"partial")
    current = workspace.path(workspace.photo(photo_id)["original"])
    orphan_photo, orphan_video = current.with_name("orphan.png"), current.with_name("orphan.mp4")
    orphan_photo.write_bytes(b"partial")
    orphan_video.write_bytes(b"partial")
    Workspace(workspace.root)
    assert not (workspace.root / "images" / "orphan").exists()
    assert not (workspace.root / "images" / "uncommitted.png").exists()
    assert not orphan_photo.exists()
    assert not orphan_video.exists()
    assert current.is_file()
    assert not list((workspace.root / ".staging").iterdir())
    assert workspace.count_photos() == 1


def test_filtered_export_contains_only_matching_photos(archive, tmp_path):
    workspace, dataset, batch, _, _ = archive
    workspace.add_photo(Image.new("RGB", (10, 10)), dataset, batch, sample_id="OTHER")
    output = tmp_path / "filtered.zip"
    assert workspace.export_zip(output, dataset, filters={"search": "TOM-001"}) == 1
    restored = workspace.import_zip(output)
    assert workspace.count_photos(dataset_id=restored) == 1


def test_edit_custom_fields_preserves_capture_provenance(archive):
    workspace, _, _, _, photo = archive
    before = json.loads(workspace.photo(photo)["metadata"])
    workspace.update_photos([photo], custom={"温度": "26°C", "光照": "自然光"}, note="修正记录")
    after = json.loads(workspace.photo(photo)["metadata"])
    assert after["custom"] == {"温度": "26°C", "光照": "自然光"}
    assert after["camera"] == before["camera"]
    assert after["source_name"] == before["source_name"]
    assert workspace.photo(photo)["note"] == "修正记录"
