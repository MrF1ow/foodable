"""The migration files on disk: ``db/migrations/<14 digits>_<name>.sql``."""

from dataclasses import dataclass
from pathlib import Path

from foodable_api.migrate.errors import MigrationError
from foodable_api.version import repo_root

VERSION_LENGTH = 14


@dataclass(frozen=True, slots=True)
class MigrationFile:
    version: str
    name: str
    path: Path

    @property
    def label(self) -> str:
        return f"{self.version}_{self.name}"

    def text(self) -> str:
        """The file exactly as written: UTF-8, line endings untouched.

        ``Path.read_text`` would turn a CRLF into a LF, and the text goes into the
        ledger's ``statements`` column, which must hold what the Bun runner wrote.
        """
        return read_sql(self.path)


def read_sql(path: Path) -> str:
    """A SQL file as UTF-8 text with its line endings as written.

    One leading BOM is dropped, as ``Bun.file().text()`` does for the Bun runner:
    Postgres would otherwise get U+FEFF as the first character of the statement,
    and the ledger's ``statements`` would differ from what that runner wrote.
    """
    text = path.read_bytes().decode("utf-8")
    return text.removeprefix("\ufeff")


def migrations_dir() -> Path:
    return repo_root() / "db" / "migrations"


def bootstrap_path() -> Path:
    return repo_root() / "db" / "bootstrap.sql"


def list_migration_files(directory: Path | None = None) -> list[MigrationFile]:
    """Every ``*.sql`` file of the folder, in file-name order (the apply order).

    Two files with one version are refused, naming both. The ledger is keyed by
    version, so the second would run under the first's row (or not at all).
    """
    folder = migrations_dir() if directory is None else directory
    names = sorted(
        entry.name
        for entry in folder.iterdir()
        # As the Bun runner's glob: no dotfiles, no folders.
        if entry.name.endswith(".sql")
        and not entry.name.startswith(".")
        and entry.is_file()
    )
    files = [
        MigrationFile(
            version=name.removesuffix(".sql")[:VERSION_LENGTH],
            name=name.removesuffix(".sql")[VERSION_LENGTH + 1 :],
            path=folder / name,
        )
        for name in names
    ]
    seen: dict[str, MigrationFile] = {}
    for file in files:
        first = seen.setdefault(file.version, file)
        if first is not file:
            raise MigrationError(
                f"Two migration files share version {file.version}: "
                f"{first.path.name} and {file.path.name}"
            )
    return files
