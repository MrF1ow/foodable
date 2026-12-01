"""migrate/files.py: reading ``db/migrations`` the way the Bun runner did."""

from pathlib import Path

import pytest

from foodable_api.migrate.errors import MigrationError
from foodable_api.migrate.files import (
    MigrationFile,
    bootstrap_path,
    list_migration_files,
    migrations_dir,
)


def test_parses_version_and_name(tmp_path: Path) -> None:
    (tmp_path / "20260101120000_first_step.sql").write_text("select 1;")
    assert list_migration_files(tmp_path) == [
        MigrationFile(
            version="20260101120000",
            name="first_step",
            path=tmp_path / "20260101120000_first_step.sql",
        )
    ]


def test_the_label_is_the_file_name_without_the_extension(tmp_path: Path) -> None:
    (tmp_path / "20260101120000_first_step.sql").write_text("select 1;")
    assert [f.label for f in list_migration_files(tmp_path)] == [
        "20260101120000_first_step"
    ]


def test_files_come_back_in_file_name_order(tmp_path: Path) -> None:
    for name in ("20260102000000_b", "20260101000100_c", "20260101000000_a"):
        (tmp_path / f"{name}.sql").write_text("select 1;")
    assert [f.label for f in list_migration_files(tmp_path)] == [
        "20260101000000_a",
        "20260101000100_c",
        "20260102000000_b",
    ]


def test_two_files_with_one_version_are_refused_naming_both(tmp_path: Path) -> None:
    (tmp_path / "29990101000000_create_qa_one.sql").write_text("select 1;")
    (tmp_path / "29990101000000_create_qa_two.sql").write_text("select 2;")
    (tmp_path / "29990101000100_create_qa_three.sql").write_text("select 3;")
    with pytest.raises(MigrationError) as raised:
        list_migration_files(tmp_path)
    message = str(raised.value)
    assert "29990101000000" in message
    assert "29990101000000_create_qa_one.sql" in message
    assert "29990101000000_create_qa_two.sql" in message
    assert "qa_three" not in message


def test_only_sql_files_count_and_dotfiles_and_folders_do_not(tmp_path: Path) -> None:
    (tmp_path / "20260101000000_real.sql").write_text("select 1;")
    (tmp_path / "20260101000100_notes.md").write_text("not sql")
    (tmp_path / ".20260101000200_hidden.sql").write_text("select 1;")
    (tmp_path / "20260101000300_folder.sql").mkdir()
    assert [f.label for f in list_migration_files(tmp_path)] == ["20260101000000_real"]


def test_text_keeps_line_endings_and_utf8(tmp_path: Path) -> None:
    # The ledger stores the file text, so a CRLF must not become a LF.
    body = b"-- caf\xc3\xa9\r\nselect 1;\r\n"
    (tmp_path / "20260101000000_crlf.sql").write_bytes(body)
    (file,) = list_migration_files(tmp_path)
    assert file.text() == body.decode("utf-8")
    assert "\r\n" in file.text()


def test_text_drops_one_leading_bom_like_the_bun_runner(tmp_path: Path) -> None:
    # Bun.file().text() strips a UTF-8 BOM, so the ledger holds the text without it,
    # and Postgres never sees U+FEFF at the start of the statement.
    (tmp_path / "20260101000000_bom.sql").write_bytes(b"\xef\xbb\xbfselect 1;\r\n")
    (file,) = list_migration_files(tmp_path)
    assert file.text() == "select 1;\r\n"


def test_text_drops_only_the_first_of_two_boms(tmp_path: Path) -> None:
    (tmp_path / "20260101000000_bom.sql").write_bytes(
        b"\xef\xbb\xbf\xef\xbb\xbfselect 1;"
    )
    (file,) = list_migration_files(tmp_path)
    assert file.text() == "\ufeffselect 1;"


def test_a_bom_inside_the_file_stays(tmp_path: Path) -> None:
    (tmp_path / "20260101000000_bom.sql").write_bytes(b"select '\xef\xbb\xbf';")
    (file,) = list_migration_files(tmp_path)
    assert file.text() == "select '\ufeff';"


def test_a_file_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    # Known difference: the Bun runner wrote U+FFFD for the bad bytes instead.
    (tmp_path / "20260101000000_latin.sql").write_bytes(b"select 'caf\xe9';")
    (file,) = list_migration_files(tmp_path)
    with pytest.raises(UnicodeDecodeError):
        file.text()


def test_the_default_folder_is_the_repos_db_migrations() -> None:
    assert migrations_dir().name == "migrations"
    assert (migrations_dir().parent / "bootstrap.sql") == bootstrap_path()
    assert bootstrap_path().is_file()
    assert len(list_migration_files()) > 50
