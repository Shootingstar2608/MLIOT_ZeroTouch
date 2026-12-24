import gzip
import hashlib
import io
import tarfile
import zipfile

import pytest

from team_agent.files.operations import run_operation


async def test_inspect_and_list_files(task_ctx):
    path = task_ctx.root / "files" / "hóa đơn.txt"
    path.write_text("mã 0001", encoding="utf-8")
    info = await run_operation(task_ctx, "inspect_file",
                               {"path": "/app/files/hóa đơn.txt", "sha256": True})
    assert info["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    listing = await run_operation(task_ctx, "list_files", {"path": "/app/files"})
    assert listing["entries"] == [{"path": "/app/files/hóa đơn.txt",
                                   "type": "file", "size_bytes": len(path.read_bytes())}]


async def test_recursive_listing_bounded_and_skips_symlinks(task_ctx):
    folder = task_ctx.root / "files"
    (folder / "child").mkdir()
    (folder / "child" / "a.txt").write_text("a")
    (folder / "link").symlink_to(task_ctx.root / "config", target_is_directory=True)
    result = await run_operation(task_ctx, "list_files",
                                 {"path": "/app/files", "recursive": True, "limit": 1})
    assert result["truncated"]
    assert [e["path"] for e in result["entries"]] == ["/app/files/child"]
    result = await run_operation(task_ctx, "list_files",
                                 {"path": "/app/files", "recursive": True})
    assert [e["path"] for e in result["entries"]] == ["/app/files/child",
                                                     "/app/files/child/a.txt"]


async def test_gzip_log_preview_and_offsets(task_ctx):
    source = task_ctx.root / "logs" / "service.log.gz"
    with gzip.open(source, "wt", encoding="utf-8") as f:
        f.write("Lỗi\n00001\n")
    first = await run_operation(task_ctx, "read_text",
                                {"path": "/app/logs/service.log.gz", "max_chars": 4})
    assert first["text"] == "Lỗi\n" and first["next_offset"] == 4 and first["truncated"]
    second = await run_operation(task_ctx, "read_text",
                                 {"path": "/app/logs/service.log.gz", "offset": 4})
    assert second["text"] == "00001\n" and not second["truncated"]


async def test_config_write_preserves_source_and_unicode(task_ctx):
    source = task_ctx.root / "config" / ".env"
    source.write_bytes(b"KEY=001\r\nNAME=old\r\n")
    result = await run_operation(task_ctx, "inspect_config", {"path": "/app/config/.env"})
    assert result["text"] == "KEY=001\r\nNAME=old\r\n"
    content = "KEY=001\r\nNAME=Việt Nam\r\n"
    result = await run_operation(task_ctx, "write_text",
                                 {"path": "/app/output/config/.env", "text": content})
    assert result["verified"]
    assert (task_ctx.root / "output" / "config" / ".env").read_bytes() == content.encode()
    assert source.read_bytes() == b"KEY=001\r\nNAME=old\r\n"


async def test_copy_file_preserves_bytes(task_ctx):
    source = task_ctx.root / "chia_se" / "document.bin"
    source.write_bytes(b"\x00\xff\x10")
    result = await run_operation(task_ctx, "copy_file",
                                 {"path": "/app/chia_se/document.bin",
                                  "destination": "/app/output/new/document.bin"})
    assert result["verified"]
    assert (task_ctx.root / "output/new/document.bin").read_bytes() == source.read_bytes()


@pytest.mark.parametrize("path", ["/etc/passwd", "/app/files/../output/x", "/app/seed/x",
                                  "/app/.session", "files/data.txt"])
async def test_rejects_non_task_paths(task_ctx, path):
    with pytest.raises(ValueError, match="outside supported"):
        await run_operation(task_ctx, "read_text", {"path": path})


async def test_rejects_mutating_input_or_symlink(task_ctx):
    source = task_ctx.root / "files" / "original.txt"
    source.write_text("keep")
    (task_ctx.root / "output" / "link").symlink_to(source)
    for path in ("/app/files/original.txt", "/app/output/link"):
        with pytest.raises(ValueError):
            await run_operation(task_ctx, "write_text", {"path": path, "text": "bad"})
    assert source.read_text() == "keep"


@pytest.mark.parametrize("kind", ["zip", "tar.gz"])
async def test_selective_archive_extract(task_ctx, kind):
    archive = task_ctx.root / "backup" / f"sample.{kind}"
    files = {"one/a.txt": b"abc", "two/b.txt": b"def"}
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
    else:
        with tarfile.open(archive, "w:gz") as tar:
            for name, data in files.items():
                item = tarfile.TarInfo(name)
                item.size = len(data)
                tar.addfile(item, io.BytesIO(data))
    logical = f"/app/backup/sample.{kind}"
    listing = await run_operation(task_ctx, "inspect_archive", {"path": logical})
    assert [e["name"] for e in listing["entries"]] == list(files)
    result = await run_operation(task_ctx, "extract_archive",
                                 {"path": logical, "destination": "/app/output/restore",
                                  "members": ["one/a.txt"]})
    assert result["count"] == 1
    assert (task_ctx.root / "output/restore/one/a.txt").read_bytes() == b"abc"
    assert not (task_ctx.root / "output/restore/two/b.txt").exists()


async def test_archive_invalid_members_prevent_any_write(task_ctx):
    archive = task_ctx.root / "backup/unsafe.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("safe.txt", "safe")
        z.writestr("../escape.txt", "unsafe")
        link = zipfile.ZipInfo("symlink")
        link.external_attr = 0o120777 << 16
        z.writestr(link, "/app/files/original.txt")
    for invalid in ("../escape.txt", "symlink", "missing"):
        with pytest.raises(ValueError):
            await run_operation(task_ctx, "extract_archive",
                                {"path": "/app/backup/unsafe.zip",
                                 "destination": "/app/output/restore",
                                 "members": ["safe.txt", invalid]})
        assert not (task_ctx.root / "output/restore").exists()


async def test_reject_unknown_argument_before_execution(task_ctx):
    with pytest.raises(ValueError):
        await run_operation(task_ctx, "read_text",
                            {"path": "/app/files/a.txt", "command": "anything"})
    assert not task_ctx.commands


async def test_arguments_are_data_not_shell(task_ctx):
    name = "a';touch injected;'.txt"
    (task_ctx.root / "files" / name).write_text("literal", encoding="utf-8")
    result = await run_operation(task_ctx, "read_text", {"path": f"/app/files/{name}"})
    assert result["text"] == "literal"
    assert not (task_ctx.root / "injected").exists()
