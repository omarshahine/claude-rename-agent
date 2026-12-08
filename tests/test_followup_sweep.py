import asyncio
import json
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import pytest
import typer
from claude_agent_sdk import ResultMessage

from rename_agent import agent, cli
from rename_agent.tools import file_analyzer, file_renamer
from rename_agent.patterns.pattern_store import PatternStore
from rename_agent.models.document import DocumentInfo, DocumentType


@pytest.mark.parametrize("filtered", [False, True])
def test_empty_preview(tmp_path, capsys, filtered):
    if filtered:
        (tmp_path / "sample.txt").write_text("sample")
    cli.preview(tmp_path, ".pdf" if filtered else None, False)
    assert "No files found" in capsys.readouterr().out


def test_preview_scanner_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "list_files_in_directory", lambda *args: [{"error": "scan failed"}]
    )
    cli.preview(tmp_path, None, False)
    assert "scan failed" in capsys.readouterr().out


def test_batch_preview_reserves_destinations(tmp_path):
    paths = [tmp_path / f"source{i}.txt" for i in range(3)]
    for path in paths:
        path.write_text("sample")
    (tmp_path / "target.txt").write_text("existing")
    renames = [{"file_path": str(path), "new_name": "target"} for path in paths]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    assert len({r["new_path"] for r in preview["results"]}) == 3
    assert all(path.exists() for path in paths)
    actual = file_renamer.apply_batch_rename(renames)
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]


def test_batch_suffix_exhaustion_keeps_results_and_continues(tmp_path):
    renames = []
    for index in range(1002):
        source = tmp_path / f"source{index}.txt"
        source.write_text("sample")
        renames.append({"file_path": str(source), "new_name": "target"})
    tail = tmp_path / "tail.txt"
    tail.write_text("sample")
    renames.append({"file_path": str(tail), "new_name": "unrelated"})
    result = file_renamer.apply_batch_rename(renames, dry_run=True)
    assert result["total"] == len(result["results"]) == 1003
    assert result["success_count"] == 1002
    assert result["failure_count"] == 1
    assert all("error" not in item for item in result["results"][:1001])
    assert "unique filename" in result["results"][1001]["error"]
    assert result["results"][-1]["new_path"] == str(tmp_path / "unrelated.txt")
    assert all(Path(item["file_path"]).exists() for item in renames)


@pytest.mark.parametrize("reuse_created", [False, True])
def test_batch_preview_tracks_removed_and_created_sources(tmp_path, reuse_created):
    (tmp_path / "a.txt").write_text("first")
    (tmp_path / "b.txt").write_text("second")
    renames = [
        {"file_path": str(tmp_path / "a.txt"), "new_name": "c"},
        {
            "file_path": str(tmp_path / ("c.txt" if reuse_created else "b.txt")),
            "new_name": "a",
        },
    ]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == 2
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]


def test_batch_preview_case_only_destinations(tmp_path):
    probe = tmp_path / "CaseProbe.txt"
    probe.write_text("sample")
    insensitive = (tmp_path / "caseprobe.txt").exists()
    renames = []
    for index, name in enumerate(["Receipt", "receipt"]):
        source = tmp_path / f"source{index}.txt"
        source.write_text("sample")
        renames.append({"file_path": str(source), "new_name": name})
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    actual = file_renamer.apply_batch_rename(renames)
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]
    assert preview["results"][1]["has_conflict"] is insensitive


def test_batch_preview_symlink_and_target(tmp_path):
    target = tmp_path / "original.txt"
    target.write_text("sample")
    link = tmp_path / "link.txt"
    link.symlink_to(target.name)
    renames = [
        {"file_path": str(link), "new_name": "renamed-link"},
        {"file_path": str(target), "new_name": "renamed-target"},
    ]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == 2
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]
    assert (tmp_path / "renamed - link.txt").is_symlink()


def test_batch_preview_target_before_symlink(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("sample")
    link = tmp_path / "link.txt"
    link.symlink_to(target.name)
    renames = [
        {"file_path": str(target), "new_name": "b"},
        {"file_path": str(link), "new_name": "renamed"},
    ]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    assert target.exists() and link.exists()
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == 1
    assert preview["failure_count"] == actual["failure_count"] == 1
    assert "File not found" in preview["results"][1]["error"]


def test_batch_preview_regular_file_replaces_virtual_dangling_link(tmp_path):
    source_dir = tmp_path / "source"
    destination = tmp_path / "destination"
    source_dir.mkdir()
    destination.mkdir()
    (source_dir / "target.txt").write_text("target")
    link = source_dir / "link.txt"
    link.symlink_to("target.txt")
    regular = source_dir / "regular.txt"
    regular.write_text("regular")
    replacement = destination / "replacement.txt"
    renames = [
        {
            "file_path": str(link),
            "new_name": "replacement",
            "destination_dir": str(destination),
        },
        {
            "file_path": str(regular),
            "new_name": "replacement",
            "destination_dir": str(destination),
        },
        {"file_path": str(replacement), "new_name": "final"},
    ]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == 3
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]
    assert (destination / "final.txt").read_text() == "regular"


def test_case_policy_uses_destination_entries(tmp_path, monkeypatch):
    destination = tmp_path / "MixedMount"
    destination.mkdir()
    entry = destination / "Sample.txt"
    entry.write_text("sample")
    real_exists = Path.exists
    real_samefile = Path.samefile

    def exists(path):
        if path == tmp_path / "mIXEDmOUNT":
            return False  # The parent has case-sensitive lookups.
        if path == destination / "sAMPLE.TXT":
            return True  # The destination has case-insensitive lookups.
        return real_exists(path)

    def samefile(path, other):
        if path == entry and other == destination / "sAMPLE.TXT":
            return True
        return real_samefile(path, other)

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(Path, "samefile", samefile)
    assert file_renamer._case_sensitive(destination) is False


def test_batch_preview_caches_filesystem_keys(tmp_path, monkeypatch):
    calls = 0
    policy_calls = 0
    original = Path.resolve
    original_policy = file_renamer._case_sensitive

    def resolve(path, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original(path, *args, **kwargs)

    def policy(path):
        nonlocal policy_calls
        policy_calls += 1
        return original_policy(path)

    renames = []
    for index in range(40):
        source = tmp_path / f"source{index}.txt"
        source.write_text("sample")
        renames.append({"file_path": str(source), "new_name": f"target{index}"})
    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(file_renamer, "_case_sensitive", policy)
    result = file_renamer.apply_batch_rename(renames, dry_run=True)
    assert result["success_count"] == 40
    assert calls < 200  # Filesystem work stays linear in distinct batch entries.
    assert policy_calls == 1


def test_empty_destination_dry_run_does_not_write(tmp_path, monkeypatch):
    destination = tmp_path / "empty"
    destination.mkdir()
    before = destination.stat().st_mtime_ns

    def forbid_probe(*args, **kwargs):
        pytest.fail("Dry runs must not create destination probe files")

    import tempfile

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", forbid_probe)
    renames = []
    for index, name in enumerate(["Receipt", "Receipt"]):
        source = tmp_path / f"source{index}.txt"
        source.write_text("sample")
        renames.append({"file_path": str(source), "new_name": name})
    preview = file_renamer.apply_batch_rename(renames, str(destination), dry_run=True)
    assert list(destination.iterdir()) == []
    assert destination.stat().st_mtime_ns == before
    assert all(result["case_policy"] == "unknown" for result in preview["results"])
    assert all("unknown" in result["warning"] for result in preview["results"])
    actual = file_renamer.apply_batch_rename(renames, str(destination))
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]


def test_truncated_whitespace_pdf_is_not_ready(tmp_path, monkeypatch):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"synthetic")

    class Page:
        def get_text(self):
            return " " * 30001

    class Document:
        def __len__(self):
            return 1

        def __getitem__(self, index):
            return Page()

        def close(self):
            pass

    monkeypatch.setattr(file_analyzer.fitz, "open", lambda _: Document())
    monkeypatch.setattr(file_analyzer, "extract_pdf_first_page_image", lambda _: None)
    result = file_analyzer.analyze_file(str(path))
    assert not result["text_content"]
    assert not result["analysis_ready"]


@pytest.mark.parametrize("image", [None, "c2FtcGxl"])
def test_mcp_pdf_extraction_diagnostic(monkeypatch, image):
    monkeypatch.setattr(
        agent,
        "analyze_file",
        lambda _: {
            "file_info": {"name": "sample.pdf", "size": 1},
            "content_type": "pdf",
            "text_content": None,
            "image_base64": image,
            "extraction_error": "Synthetic PDF failure",
        },
    )
    result = asyncio.run(agent.tool_analyze_file.handler({"file_path": "sample.pdf"}))
    diagnostic = [
        block
        for block in result["content"]
        if block["type"] == "text" and "Synthetic PDF failure" in block["text"]
    ]
    assert len(diagnostic) == 1
    assert "Content:" not in diagnostic[0]["text"]
    assert any(block["type"] == "image" for block in result["content"]) is bool(image)


def test_mcp_image_contract(monkeypatch):
    monkeypatch.setattr(
        agent,
        "analyze_file",
        lambda _: {
            "file_info": {"name": "sample.pdf", "size": 1},
            "content_type": "pdf",
            "image_base64": "c2FtcGxl",
        },
    )
    result = asyncio.run(agent.tool_analyze_file.handler({"file_path": "sample.pdf"}))
    from mcp.types import ImageContent

    block = ImageContent.model_validate(result["content"][0])
    assert block.model_dump(by_alias=True)["mimeType"] == "image/png"
    assert block.data == "c2FtcGxl"


@pytest.mark.parametrize("image", [None, b"sample"])
def test_pdf_extraction_failure(tmp_path, monkeypatch, image):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"invalid pdf")
    monkeypatch.setattr(file_analyzer, "extract_pdf_first_page_image", lambda _: image)
    result = file_analyzer.analyze_file(str(path))
    assert not result["text_content"]
    assert result["extraction_error"]
    assert result["analysis_ready"] is bool(image)


def test_history_retention_and_lifetime_count(tmp_path):
    store = PatternStore(str(tmp_path))
    store._history = [{"new_name": "sample.txt"}] * 1000
    store._total_renames = 1000
    store.record_usage(
        "missing",
        DocumentInfo(
            file_path="sample.txt",
            original_name="sample.txt",
            document_type=DocumentType.GENERAL,
        ),
        "renamed.txt",
    )
    assert len(store.get_history(2000)) == 1000
    reopened = PatternStore(str(tmp_path))
    assert reopened.get_history(2000) == store.get_history(2000)
    assert (
        reopened.get_stats()["total_renames"]
        == store.get_stats()["total_renames"]
        == 1001
    )


def test_legacy_history_count(tmp_path):
    (tmp_path / "history.json").write_text(
        json.dumps({"history": [{"new_name": "sample.txt"}]})
    )
    assert PatternStore(str(tmp_path)).get_stats()["total_renames"] == 1


@pytest.mark.parametrize("invalid_count", [None, "invalid", -1, True, 1.5, {}, []])
def test_invalid_history_count_does_not_fail_after_rename(
    tmp_path, monkeypatch, invalid_count
):
    data_dir = tmp_path / "store"
    data_dir.mkdir()
    (data_dir / "history.json").write_text(
        json.dumps(
            {
                "history": [{"new_name": "previous.txt"}],
                "total_renames": invalid_count,
            }
        )
    )
    store = PatternStore(str(data_dir))
    assert type(store.get_stats()["total_renames"]) is int
    monkeypatch.setattr(file_renamer, "get_store", lambda: store)
    source = tmp_path / "sample.txt"
    source.write_text("sample")
    result = file_renamer.apply_rename(str(source), "renamed", pattern_id="synthetic")
    assert result["success"]
    assert not source.exists()
    assert (tmp_path / "renamed.txt").read_text() == "sample"
    assert store.get_stats()["total_renames"] == 2
    assert len(store.get_history()) == 2
    assert PatternStore(str(data_dir)).get_stats()["total_renames"] == 2


@pytest.mark.parametrize("history", [None, {}, "invalid", 7])
@pytest.mark.parametrize("count", [None, "invalid", 17])
def test_malformed_history_does_not_block_startup_or_usage(tmp_path, history, count):
    (tmp_path / "history.json").write_text(
        json.dumps(
            {
                "history": history,
                "total_renames": count,
            }
        )
    )
    store = PatternStore(str(tmp_path))
    assert store.get_all_patterns()
    assert store.get_history() == []
    expected_count = 17 if count == 17 else 0
    assert store.get_stats()["total_renames"] == expected_count
    store.record_usage(
        "synthetic",
        DocumentInfo(
            file_path="sample.txt",
            original_name="sample.txt",
            document_type=DocumentType.GENERAL,
        ),
        "renamed.txt",
    )
    assert len(store.get_history()) == 1
    assert store.get_stats()["total_renames"] == expected_count + 1
    reopened = PatternStore(str(tmp_path))
    assert reopened.get_history() == store.get_history()
    assert reopened.get_stats()["total_renames"] == expected_count + 1


class FailedClient:
    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def query(self, prompt):
        pass

    async def receive_response(self):
        yield ResultMessage(
            subtype="error_during_execution",
            duration_ms=0,
            duration_api_ms=0,
            is_error=True,
            num_turns=1,
            session_id="synthetic",
            result="Synthetic failure",
        )


def test_one_shot_failure_exits_nonzero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agent, "ClaudeSDKClient", FailedClient)
    with pytest.raises(typer.Exit) as error:
        cli.main(
            type("Context", (), {"invoked_subcommand": None})(),
            "test",
            None,
            None,
            None,
            str(tmp_path),
            False,
            False,
        )
    assert error.value.exit_code == 1
    assert "Synthetic failure" in capsys.readouterr().out


def test_interactive_failure_keeps_prompt(monkeypatch, capsys):
    monkeypatch.setattr(agent, "ClaudeSDKClient", FailedClient)
    inputs = iter(["test", "quit"])
    monkeypatch.setattr(agent.console, "input", lambda _: next(inputs))
    asyncio.run(agent.run_interactive_session())
    output = capsys.readouterr().out
    assert "Synthetic failure" in output
    assert "Goodbye" in output


def test_development_dependencies():
    config = tomllib.loads(Path("pyproject.toml").read_text())
    dev = config["project"]["optional-dependencies"]["dev"]
    assert "pytest" in dev and "black" in dev


def test_native_prerequisite_documented():
    readme = Path("README.md").read_text()
    assert "brew install libmagic" in readme
    assert "apt-get install libmagic1" in readme


def test_pdf_without_dependency(tmp_path, monkeypatch):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"sample")
    monkeypatch.setattr(file_analyzer, "HAS_PYMUPDF", False)
    result = file_analyzer.analyze_file(str(path))
    assert not result["analysis_ready"]
    assert not result["text_content"]
    assert "PyMuPDF" in result["extraction_error"]


def test_blank_pdf_without_rendered_image(tmp_path, monkeypatch):
    path = tmp_path / "blank.pdf"
    with file_analyzer.fitz.open() as document:
        document.new_page()
        document.save(path)
    monkeypatch.setattr(file_analyzer, "extract_pdf_first_page_image", lambda _: None)
    result = file_analyzer.analyze_file(str(path))
    assert not result["text_content"]
    assert not result["analysis_ready"]


@pytest.mark.parametrize("use_new_parent", [False, True])
@pytest.mark.parametrize("explicit_destination", [False, True])
@pytest.mark.parametrize("symlink", [False, True])
def test_batch_preview_directory_move(
    tmp_path, use_new_parent, explicit_destination, symlink
):
    target = tmp_path / "documents"
    target.mkdir()
    (target / "doc.txt").write_text("sample")
    alias = tmp_path / "alias"
    if symlink:
        alias.symlink_to(target.name, target_is_directory=True)
    else:
        target.rename(alias)
    parent = tmp_path / ("archive" if use_new_parent else "alias")
    second = {"file_path": str(parent / "doc.txt"), "new_name": "renamed"}
    if explicit_destination:
        second["destination_dir"] = str(parent)
    (alias / "marker.txt").write_text("marker")
    renames = [
        {"file_path": str(alias / "marker.txt"), "new_name": "cached"},
        {"file_path": str(alias), "new_name": "archive"},
        second,
    ]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    assert alias.is_dir() and not (tmp_path / "archive").exists()
    actual = file_renamer.apply_batch_rename(renames)
    assert (
        preview["success_count"]
        == actual["success_count"]
        == (3 if use_new_parent else 2)
    )
    for predicted, applied in zip(preview["results"], actual["results"]):
        assert ("error" in predicted) == ("error" in applied)
        if "error" not in predicted:
            assert predicted["new_path"] == applied["new_path"]


def test_case_policy_ignores_path_equality(tmp_path):
    class CaseIgnoringPath(type(tmp_path)):
        def __eq__(self, other):
            return str(self).casefold() == str(other).casefold()

        def __hash__(self):
            return hash(str(self).casefold())

    (tmp_path / "Sample.txt").write_text("sample")
    directory = CaseIgnoringPath(tmp_path)
    expected = not (tmp_path / "sAMPLE.TXT").exists()
    assert file_renamer._case_sensitive(directory) is expected


def test_preview_cache_preserves_spelling(tmp_path, monkeypatch):
    class CaseIgnoringPath(type(tmp_path)):
        def __eq__(self, other):
            return str(self).casefold() == str(other).casefold()

        def __hash__(self):
            return hash(str(self).casefold())

    monkeypatch.setattr(file_renamer, "_case_sensitive", lambda _: True)
    state = file_renamer._PreviewState()
    upper = CaseIgnoringPath(tmp_path / "Receipt.txt")
    lower = CaseIgnoringPath(tmp_path / "receipt.txt")
    assert state.key(upper) != state.key(lower)


def test_batch_preview_parent_case_aliases(tmp_path):
    destination = tmp_path / "Folder"
    destination.mkdir()
    alternate = tmp_path / "fOLDER"
    if not alternate.is_dir():
        pytest.skip("Requires case-insensitive directory lookup")
    (destination / "Sample.txt").write_text("case-policy evidence")
    renames = []
    for index, parent in enumerate([destination, alternate]):
        source = tmp_path / f"source{index}.txt"
        source.write_text("sample")
        renames.append(
            {
                "file_path": str(source),
                "new_name": "report",
                "destination_dir": str(parent),
            }
        )
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == 2
    assert [r["new_path"] for r in preview["results"]] == [
        r["new_path"] for r in actual["results"]
    ]
    assert preview["results"][1]["has_conflict"]


@pytest.mark.parametrize("sensitive", [False, True])
def test_preview_keeps_directory_identity_separate(tmp_path, monkeypatch, sensitive):
    class CaseIgnoringPath(type(tmp_path)):
        def __eq__(self, other):
            return str(self).casefold() == str(other).casefold()

        def __hash__(self):
            return hash(str(self).casefold())

        def resolve(self, *args, **kwargs):
            return self

    def policy(directory):
        return sensitive if directory.name == "A" else True

    monkeypatch.setattr(file_renamer, "_case_sensitive", policy)
    state = file_renamer._PreviewState()
    upper = CaseIgnoringPath(tmp_path / "A" / "Report.txt")
    lower = CaseIgnoringPath(tmp_path / "a" / "Report.txt")
    assert state.key(upper) != state.key(lower)
    assert state.key(lower) != state.key(lower.with_name("report.txt"))


@pytest.mark.parametrize("cache_child", [False, True])
@pytest.mark.parametrize("explicit_destination", [False, True])
def test_batch_preview_file_replaces_moved_directory(
    tmp_path, cache_child, explicit_destination
):
    directory = tmp_path / "folder"
    directory.mkdir()
    child = directory / "child.txt"
    child.write_text("sample")
    replacement = tmp_path / "replacement"
    replacement.write_text("sample")
    renames = []
    if cache_child:
        renames.append({"file_path": str(child), "new_name": "cached"})
        child = directory / "cached.txt"
    renames.extend(
        [
            {"file_path": str(directory), "new_name": "archive"},
            {"file_path": str(replacement), "new_name": "folder"},
            {"file_path": str(child), "new_name": "renamed"},
        ]
    )
    if explicit_destination:
        source = tmp_path / "other.txt"
        source.write_text("sample")
        renames[-1] = {
            "file_path": str(source),
            "new_name": "renamed",
            "destination_dir": str(directory),
        }
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == len(renames) - 1
    message = (
        "Destination directory not found" if explicit_destination else "File not found"
    )
    assert message in preview["results"][-1]["error"]
    assert message in actual["results"][-1]["error"]


def test_batch_preview_rejects_existing_file_destination(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("sample")
    destination = tmp_path / "destination"
    destination.write_text("unchanged")
    renames = [
        {
            "file_path": str(source),
            "new_name": "rejected",
            "destination_dir": str(destination),
        },
        {"file_path": str(source), "new_name": "accepted"},
    ]
    preview = file_renamer.apply_batch_rename(renames, dry_run=True)
    assert source.read_text() == "sample"
    actual = file_renamer.apply_batch_rename(renames)
    assert preview["success_count"] == actual["success_count"] == 1
    assert preview["failure_count"] == actual["failure_count"] == 1
    assert preview["results"][0]["error"] == actual["results"][0]["error"]
    assert preview["results"][1]["new_path"] == actual["results"][1]["new_path"]
    assert destination.read_text() == "unchanged"
