"""What can stop a migration run."""


class MigrationError(Exception):
    """A run was refused or a file failed; the message says which, in one line."""
