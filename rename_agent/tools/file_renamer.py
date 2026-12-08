"""File renaming tools for the rename agent."""

import os
import shutil
import unicodedata
from pathlib import Path
from typing import Any, Optional

from ..models.document import DocumentType, DocumentInfo, RenameResult, PatternRule
from ..patterns.pattern_store import PatternStore
from .pattern_manager import get_store


def sanitize_filename(name: str) -> str:
    """Sanitize a filename by removing/replacing invalid characters.

    Args:
        name: The proposed filename

    Returns:
        A valid filename
    """
    # Characters not allowed in filenames (Windows is most restrictive)
    invalid_chars = '<>:"/\\|?*'

    result = name
    for char in invalid_chars:
        result = result.replace(char, "-")

    # Remove leading/trailing whitespace and dots
    result = result.strip().strip(".")

    # Collapse multiple spaces/dashes
    import re

    result = re.sub(r"\s+", " ", result)
    result = re.sub(r"-+", "-", result)
    result = re.sub(r"\s*-\s*", " - ", result)

    # Ensure the filename isn't empty
    if not result:
        result = "unnamed"

    return result


def _case_sensitive(directory: Path) -> Optional[bool]:
    """Determine lookup behavior inside this directory, including mount points."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        entries = []
    names = {entry.name for entry in entries}
    for entry in entries:
        if entry.is_symlink():
            continue
        alternate = entry.with_name(entry.name.swapcase())
        if alternate.name != entry.name:
            if alternate.name in names:
                return True  # Distinct entries can be hardlinks to the same inode.
            return not (alternate.exists() and entry.samefile(alternate))
    # Never create probe files during a dry run. Report missing lookup evidence.
    return None


class _PreviewState:
    """Virtual directory entries and cached filesystem lookups for one batch."""

    def __init__(self):
        self.reserved: set[tuple[str, str]] = set()
        self.vacated: set[tuple[str, str]] = set()
        self.keys: dict[str, tuple[str, str]] = {}
        self.directories: dict[str, tuple[Path, Optional[bool]]] = {}
        self.symlinks: dict[tuple[str, str], Path] = {}
        self.directory_aliases: dict[tuple[str, str], Path] = {}
        self.parents: dict[str, Path] = {}
        self.changed_parents: set[str] = set()
        self.parent_identities: dict[str, str] = {}
        self.inodes: dict[tuple[int, int], str] = {}

    def parent_identity(self, parent: Path) -> str:
        """Unify filesystem aliases without folding distinct parent directories."""
        spelling = str(parent)
        if spelling not in self.parent_identities:
            try:
                info = parent.stat()
                identity = self.inodes.setdefault((info.st_dev, info.st_ino), spelling)
            except OSError:
                identity = spelling
            self.parent_identities[spelling] = identity
        return self.parent_identities[spelling]

    def _entry_key(self, parent: Path, name: str) -> tuple[str, str]:
        identity = self.parent_identity(parent)
        if identity not in self.directories:
            self.directories[identity] = (parent, _case_sensitive(parent))
        sensitive = self.directories[identity][1]
        if sensitive is False:
            name = unicodedata.normalize("NFD", name).casefold()
        return identity, name

    def directory(self, path: Path, depth: int = 0) -> Path:
        """Resolve directory components through the current virtual symlinks."""
        if depth > 40:
            raise OSError("Too many directory symlinks")
        spelling = str(path.absolute())
        if spelling in self.parents:
            return self.parents[spelling]
        if not self.vacated:
            resolved = path.resolve()
        elif str(path.parent) == str(path):
            resolved = path
        else:
            parent = self.directory(path.absolute().parent, depth)
            key = (
                self._entry_key(parent, path.name)
                if self.parent_identity(parent) in self.changed_parents
                else None
            )
            if key in self.vacated and key not in self.reserved:
                raise FileNotFoundError("Directory was moved earlier in the batch")
            entry = parent / path.name
            target = self.symlinks.get(key)
            if target is None and key not in self.reserved and entry.is_symlink():
                target = entry.readlink()
            if key in self.directory_aliases:
                resolved = self.directory_aliases[key]
            elif key in self.reserved and target is None:
                raise NotADirectoryError(
                    "Directory was replaced by a file earlier in the batch"
                )
            elif target is not None:
                target = target if target.is_absolute() else path.parent / target
                resolved = self.directory(target, depth + 1)
            else:
                resolved = entry.resolve()
        self.parents[spelling] = resolved
        return resolved

    def key(self, path: Path) -> tuple[str, str]:
        spelling = str(path)
        if spelling not in self.keys:
            self.keys[spelling] = self._entry_key(
                self.directory(path.parent), path.name
            )
        return self.keys[spelling]

    def exists(self, path: Path, seen: Optional[set[tuple[str, str]]] = None) -> bool:
        try:
            key = self.key(path)
        except OSError:
            return False
        # Use the virtual parent for live lookups as well as reservations.
        logical_path = path
        path = self.directory(path.parent) / path.name
        seen = set() if seen is None else seen
        if key in seen:
            return False
        seen.add(key)
        if key in self.reserved:
            target = self.symlinks.get(key)
            if target is None:
                return True
        elif key in self.vacated:
            return False
        else:
            target = path.readlink() if path.is_symlink() else None
        if target is not None:
            target = target if target.is_absolute() else logical_path.parent / target
            return self.exists(target, seen)
        return path.exists()

    def move(self, source: Path, destination: Path):
        key = self.key(source)
        directory = self.directory_aliases.pop(key, None)
        if key in self.reserved:
            target = self.symlinks.pop(key, None)
        else:
            entry = self.directory(source.parent) / source.name
            target = entry.readlink() if entry.is_symlink() else None
            if target is None and entry.is_dir():
                directory = entry
        self.reserved.discard(key)
        self.vacated.add(key)
        destination_key = self.key(destination)
        self.changed_parents.update((key[0], destination_key[0]))
        self.reserved.add(destination_key)
        self.symlinks.pop(destination_key, None)
        self.directory_aliases.pop(destination_key, None)
        if target is not None:
            self.symlinks[destination_key] = target
        elif directory is not None:
            self.directory_aliases[destination_key] = directory
        elif destination_key not in self.vacated:
            return
        # Replacing a vacated directory with a file invalidates child lookups too.
        self.keys.clear()
        self.parents.clear()


def get_unique_path(
    file_path: Path,
    reserved: Optional[set[Path]] = None,
    vacated: Optional[set[Path]] = None,
    _state: Optional[_PreviewState] = None,
) -> Path:
    """Get a unique path if the file already exists.

    Args:
        file_path: The proposed file path

    Returns:
        A path that doesn't exist (may have number suffix)
    """
    if _state is None and (reserved or vacated):
        _state = _PreviewState()
        _state.reserved.update(_state.key(path) for path in reserved or set())
        _state.vacated.update(_state.key(path) for path in vacated or set())
    exists = _state.exists if _state is not None else Path.exists
    if not exists(file_path):
        return file_path

    base = file_path.stem
    ext = file_path.suffix
    parent = file_path.parent

    counter = 1
    while True:
        new_path = parent / f"{base} ({counter}){ext}"
        if not exists(new_path):
            return new_path
        counter += 1
        if counter > 1000:  # Safety limit
            raise ValueError("Could not find unique filename")


def preview_rename(
    file_path: str,
    new_name: str,
    destination_dir: Optional[str] = None,
    reserved: Optional[set[Path]] = None,
    vacated: Optional[set[Path]] = None,
    _state: Optional[_PreviewState] = None,
) -> dict[str, Any]:
    """Preview a rename operation without executing it.

    Args:
        file_path: Path to the file to rename
        new_name: The new filename (without extension)
        destination_dir: Optional destination directory (moves file if specified)

    Returns:
        Preview dict with original and new paths
    """
    source = Path(file_path)

    if _state is None and (reserved or vacated):
        _state = _PreviewState()
        _state.reserved.update(_state.key(path) for path in reserved or set())
        _state.vacated.update(_state.key(path) for path in vacated or set())
    if not (_state.exists(source) if _state is not None else source.exists()):
        return {"error": f"File not found: {file_path}"}

    # Sanitize the new name
    clean_name = sanitize_filename(new_name)

    # Keep the original extension
    ext = source.suffix
    new_filename = f"{clean_name}{ext}"

    # Determine destination
    if destination_dir:
        dest_path = Path(destination_dir)
        if not (_state.exists(dest_path) if _state is not None else dest_path.exists()):
            return {"error": f"Destination directory not found: {destination_dir}"}
        if _state is not None:
            try:
                if not _state.directory(dest_path).is_dir():
                    return {
                        "error": f"Destination directory not found: {destination_dir}"
                    }
            except OSError:
                return {"error": f"Destination directory not found: {destination_dir}"}
        elif not dest_path.is_dir():
            return {"error": f"Destination directory not found: {destination_dir}"}
        new_path = dest_path / new_filename
    else:
        new_path = source.parent / new_filename

    # Check for conflicts
    try:
        unique_path = get_unique_path(new_path, _state=_state)
    except ValueError as error:
        return {"success": False, "error": str(error), "original_path": str(source)}
    has_conflict = unique_path != new_path

    result = {
        "original_path": str(source),
        "original_name": source.name,
        "new_name": new_filename,
        "new_path": str(unique_path),
        "will_move": destination_dir is not None,
        "has_conflict": has_conflict,
        "conflict_resolution": str(unique_path) if has_conflict else None,
    }
    if (
        _state is not None
        and _state.directories[
            _state.parent_identity(_state.directory(new_path.parent))
        ][1]
        is None
    ):
        result["case_policy"] = "unknown"
        result["warning"] = (
            "Destination case policy is unknown; case-only collisions cannot be predicted."
        )
    return result


def apply_rename(
    file_path: str,
    new_name: str,
    destination_dir: Optional[str] = None,
    pattern_id: Optional[str] = None,
    document_type: Optional[str] = None,
) -> dict[str, Any]:
    """Apply a rename operation.

    Args:
        file_path: Path to the file to rename
        new_name: The new filename (without extension)
        destination_dir: Optional destination directory (moves file if specified)
        pattern_id: Optional pattern ID to record usage
        document_type: Optional document type for history

    Returns:
        Result dict with success status and paths
    """
    preview = preview_rename(file_path, new_name, destination_dir)

    if "error" in preview:
        return preview

    source = Path(file_path)
    dest = Path(preview["new_path"])

    try:
        # Create destination directory if needed
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Perform the rename/move
        shutil.move(str(source), str(dest))

        # Record pattern usage if specified
        if pattern_id:
            store = get_store()
            doc_type = DocumentType.from_string(document_type or "general")
            doc = DocumentInfo(
                file_path=file_path,
                original_name=source.name,
                document_type=doc_type,
            )
            store.record_usage(pattern_id, doc, dest.name)

        return {
            "success": True,
            "original_path": str(source),
            "original_name": source.name,
            "new_name": dest.name,
            "new_path": str(dest),
            "was_moved": preview["will_move"],
        }

    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "original_path": str(source),
        }


def apply_batch_rename(
    renames: list[dict[str, Any]],
    destination_dir: Optional[str] = None,
    pattern_id: Optional[str] = None,
    document_type: Optional[str] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply multiple rename operations.

    Args:
        renames: List of dicts with 'file_path' and 'new_name' keys
        destination_dir: Optional shared destination directory
        pattern_id: Optional pattern ID to record usage for all
        document_type: Optional document type for history
        dry_run: If True, only preview without executing

    Returns:
        Results dict with success count, failures, and details
    """
    results = []
    state = _PreviewState() if dry_run else None
    success_count = 0
    failure_count = 0

    for rename in renames:
        file_path = rename.get("file_path")
        new_name = rename.get("new_name")

        if not file_path or not new_name:
            results.append(
                {
                    "success": False,
                    "error": "Missing file_path or new_name",
                    "original": rename,
                }
            )
            failure_count += 1
            continue

        # Use per-file destination if specified, otherwise use shared
        dest = rename.get("destination_dir", destination_dir)

        if dry_run:
            preview = preview_rename(file_path, new_name, dest, _state=state)
            preview["dry_run"] = True
            results.append(preview)
            if "error" not in preview:
                state.move(Path(file_path), Path(preview["new_path"]))
                success_count += 1
            else:
                failure_count += 1
        else:
            result = apply_rename(
                file_path,
                new_name,
                dest,
                pattern_id=pattern_id,
                document_type=document_type,
            )
            results.append(result)
            if result.get("success"):
                success_count += 1
            else:
                failure_count += 1

    return {
        "total": len(renames),
        "success_count": success_count,
        "failure_count": failure_count,
        "dry_run": dry_run,
        "results": results,
    }


def create_rename_plan(
    files: list[str],
    pattern: str,
    document_infos: list[dict[str, Any]],
    destination_dir: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Create a rename plan for multiple files using a pattern.

    Args:
        files: List of file paths
        pattern: The naming pattern to apply
        document_infos: List of document info dicts (matching order of files)
        destination_dir: Optional shared destination

    Returns:
        List of rename plan entries
    """
    if len(files) != len(document_infos):
        return [{"error": "files and document_infos must have same length"}]

    plan = []

    for file_path, doc_info in zip(files, document_infos):
        # Create DocumentInfo from dict
        doc = DocumentInfo(
            file_path=file_path,
            original_name=Path(file_path).name,
            document_type=DocumentType.from_string(
                doc_info.get("document_type", "general")
            ),
            date=doc_info.get("date"),
            year=doc_info.get("year"),
            month=doc_info.get("month"),
            merchant=doc_info.get("merchant"),
            amount=doc_info.get("amount"),
            account_number=doc_info.get("account_number"),
            form_type=doc_info.get("form_type"),
            institution=doc_info.get("institution"),
            description=doc_info.get("description"),
        )

        # Create a temporary rule to apply the pattern
        rule = PatternRule(
            id="temp",
            document_type=doc.document_type,
            pattern=pattern,
        )

        new_name = rule.apply_to_document(doc)

        # Get preview
        preview = preview_rename(file_path, new_name, destination_dir)
        preview["document_info"] = doc_info
        preview["pattern_used"] = pattern

        plan.append(preview)

    return plan
