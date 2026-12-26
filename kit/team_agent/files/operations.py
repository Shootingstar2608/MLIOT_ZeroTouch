"""General, bounded file/log/archive/config operations in the task container."""
from ..contracts import ToolContext
from ._runtime import run_script


# Keeping operation-specific fields explicit prevents accidental broad mutations.
OPERATION_FIELDS = {
    "inspect_file": ({"path"}, {"sha256"}),
    "list_files": ({"path"}, {"limit", "recursive"}),
    "read_text": ({"path"}, {"max_chars", "offset"}),
    "inspect_config": ({"path"}, {"max_chars", "offset"}),
    "write_text": ({"path", "text"}, set()),
    "copy_file": ({"path", "destination"}, set()),
    "inspect_archive": ({"path"}, {"limit"}),
    "extract_archive": ({"path", "destination", "members"}, set()),
}

_SCRIPT = '''
import gzip
import hashlib
import mimetypes
import shutil
import tarfile
import zipfile

def bounded_int(args, name, default, minimum, maximum):
    value = args.get(name, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}")
    return value

def regular(path):
    if not path.is_file():
        raise ValueError("Expected a regular input file")

def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

def list_files(path, args, logical):
    if not path.is_dir():
        raise ValueError("Expected a directory")
    limit = bounded_int(args, "limit", 30, 1, 100)
    recursive = args.get("recursive", False)
    if type(recursive) is not bool:
        raise ValueError("recursive must be boolean")
    entries = []
    for directory, dirs, files in os.walk(path, followlinks=False):
        base = Path(directory)
        dirs[:] = sorted(name for name in dirs if not (base / name).is_symlink())
        for name in sorted(dirs + files):
            child = base / name
            if child.is_symlink() or not (child.is_file() or child.is_dir()):
                continue
            if len(entries) >= limit:
                return {"path": logical, "entries": entries, "truncated": True}
            item = {"path": str(PurePosixPath(logical) / child.relative_to(path).as_posix()),
                    "type": "directory" if child.is_dir() else "file"}
            if child.is_file():
                item["size_bytes"] = child.stat().st_size
            entries.append(item)
        if not recursive:
            break
    return {"path": logical, "entries": entries, "truncated": False}

def read_text(path, args, logical):
    regular(path)
    limit = bounded_int(args, "max_chars", 4000, 1, 6000)
    offset = bounded_int(args, "offset", 0, 0, 1_000_000)
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="strict", newline="") as stream:
        skipped = len(stream.read(offset))
        preview = stream.read(limit + 1)
    return {"path": logical, "text": preview[:limit], "offset": skipped,
            "next_offset": skipped + min(len(preview), limit),
            "truncated": len(preview) > limit}

def archive_entries(archive, kind):
    if kind == "zip":
        for info in archive.infolist():
            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            regular_member = not info.is_dir() and file_type in (0, stat.S_IFREG)
            yield info.filename, info.file_size, regular_member, info
    else:
        for info in archive:
            yield info.name, info.size, info.isfile(), info

def member_parts(name):
    if not isinstance(name, str) or not name or "\\x00" in name or "\\\\" in name:
        raise ValueError("Invalid archive member name")
    p = PurePosixPath(name)
    if p.is_absolute() or not p.parts or ".." in p.parts:
        raise ValueError("Unsafe archive member path")
    return p.parts

def archive_operation(path, args, logical, operation):
    regular(path)
    kind = "zip" if zipfile.is_zipfile(path) else "tar"
    opener = zipfile.ZipFile if kind == "zip" else tarfile.open
    with opener(path) as archive:
        if operation == "inspect_archive":
            limit = bounded_int(args, "limit", 30, 1, 100)
            entries = []
            for name, size, is_file, _ in archive_entries(archive, kind):
                if len(entries) >= limit:
                    return {"path": logical, "format": kind, "entries": entries,
                            "truncated": True}
                entries.append({"name": name, "size_bytes": size, "regular_file": is_file})
            return {"path": logical, "format": kind, "entries": entries, "truncated": False}

        requested = args["members"]
        if (not isinstance(requested, list) or not 1 <= len(requested) <= 100
                or any(not isinstance(name, str) for name in requested)
                or len(set(requested)) != len(requested)):
            raise ValueError("Provide 1..100 distinct archive member names")
        destination = args["destination"]
        # Validate a prospective child so /app/output itself may be the destination.
        task_path(str(PurePosixPath(destination) / ".check"), write=True)
        wanted = set(requested)
        selected = {}
        targets = set()
        total = 0
        for count, (name, size, is_file, info) in enumerate(archive_entries(archive, kind), 1):
            if count > 5000:
                raise ValueError("Archive member count exceeds 5000; use a narrower shell workflow")
            if name not in wanted:
                continue
            if name in selected or not is_file:
                raise ValueError("Requested member is duplicated or not a regular file")
            target_logical = str(PurePosixPath(destination).joinpath(*member_parts(name)))
            target = task_path(target_logical, write=True)
            if target in targets or target == path:
                raise ValueError("Archive extraction has conflicting paths")
            if target.exists() and not target.is_file():
                raise ValueError("Archive destination is not a regular file")
            total += size
            if total > 64 * 1024 * 1024:
                raise ValueError("Selected archive data exceeds 64 MiB")
            targets.add(target)
            selected[name] = (info, target, target_logical, size)
        if wanted != selected.keys():
            raise ValueError("Some requested archive members were not found")
        if any(parent in targets for target in targets for parent in target.parents):
            raise ValueError("Archive file conflicts with another member directory")
        # Stage every selected regular file and verify contents before publishing.
        staging_parent = task_path("/app/output/.stage", write=True).parent
        staging_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".file-tool-", dir=staging_parent) as stage:
            staged = []
            for index, name in enumerate(requested):
                info, target, target_logical, size = selected[name]
                temp = Path(stage) / str(index)
                reader = archive.open(info) if kind == "zip" else archive.extractfile(info)
                if reader is None:
                    raise ValueError("Archive member cannot be read")
                with reader, temp.open("wb") as out:
                    remaining = size
                    while remaining:
                        chunk = reader.read(min(remaining, 65536))
                        if not chunk:
                            raise ValueError("Archive member size mismatch")
                        out.write(chunk)
                        remaining -= len(chunk)
                    if reader.read(1):
                        raise ValueError("Archive member size mismatch")
                staged.append((temp, target, target_logical, size))
            for temp, target, _, _ in staged:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp, target)
        return {"path": logical, "destination": destination,
                "files": [item[2] for item in staged],
                "count": len(staged), "size_bytes": total}

def main(payload):
    operation, args = payload["operation"], payload["arguments"]
    logical = args["path"]
    path = task_path(logical, write=operation == "write_text")
    if operation == "inspect_file":
        regular(path)
        result = {"path": logical, "size_bytes": path.stat().st_size,
                  "mime_type": mimetypes.guess_type(path.name)[0]}
        sha = args.get("sha256", False)
        if type(sha) is not bool:
            raise ValueError("sha256 must be boolean")
        if sha:
            result["sha256"] = digest(path)
        return result
    if operation == "list_files":
        return list_files(path, args, logical)
    if operation in ("read_text", "inspect_config"):
        result = read_text(path, args, logical)
        if operation == "inspect_config":
            result["format"] = path.suffix.lower().lstrip(".") or "text"
        return result
    if operation == "write_text":
        text = args["text"]
        if not isinstance(text, str) or len(text) > 30_000:
            raise ValueError("text must be at most 30000 characters")
        data = text.encode("utf-8")
        with atomic_target(path) as temp:
            temp.write_bytes(data)
            if temp.read_bytes() != data:
                raise ValueError("Text verification failed")
        return {"path": logical, "size_bytes": len(data), "verified": True}
    if operation == "copy_file":
        regular(path)
        target = task_path(args["destination"], write=True)
        if target == path:
            raise ValueError("Source and destination must differ")
        with atomic_target(target) as temp:
            shutil.copyfile(path, temp)
            if digest(temp) != digest(path):
                raise ValueError("Copied bytes do not match source")
        return {"path": args["destination"], "size_bytes": target.stat().st_size,
                "verified": True}
    if operation in ("inspect_archive", "extract_archive"):
        return archive_operation(path, args, logical, operation)
    raise ValueError("Unknown file operation")
'''


async def run_operation(ctx: ToolContext, operation: str, arguments: dict) -> dict:
    """Run one approved operation; no arbitrary code or destructive source changes."""
    if operation not in OPERATION_FIELDS or not isinstance(arguments, dict):
        raise ValueError("Unknown file operation or invalid arguments")
    required, optional = OPERATION_FIELDS[operation]
    if required - arguments.keys() or arguments.keys() - required - optional:
        raise ValueError(f"{operation} requires {sorted(required)}; optional {sorted(optional)}")
    return await run_script(ctx, _SCRIPT, {"operation": operation, "arguments": arguments})
