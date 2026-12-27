
import logging
import os
import re
import subprocess
import tempfile
import httpx

from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from django.core.management import call_command
from django.conf import settings

from .database_backup import (
    BUCKET_NAME,
    MAX_BACKUP_SIZE,
    get_backup_manifest,
)


logger = logging.getLogger(__name__)

RESTORE_TIMEOUT = 600

BACKUP_FILENAME_PATTERN = re.compile(
    r"^aksyon-db-\d{8}T\d{6}Z-[a-f0-9]{8}\.dump$"
)


class RestoreError(Exception):
    """Raised when a database restore cannot be completed."""


class RestoreRejected(Exception):
    """Raised when a restore request fails a safety check."""


def get_database_connection():
    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        raise RestoreError("DATABASE_URL is not configured.")

    parsed_url = urlparse(database_url)

    if parsed_url.scheme not in ("postgres", "postgresql"):
        raise RestoreError("DATABASE_URL is not a PostgreSQL URL.")

    if not all([
        parsed_url.hostname,
        parsed_url.username,
        parsed_url.path.strip("/"),
    ]):
        raise RestoreError(
            "DATABASE_URL is missing required connection details."
        )

    ssl_mode = parse_qs(parsed_url.query).get(
        "sslmode",
        ["require"],
    )[0]

    if ssl_mode not in ("require", "verify-ca", "verify-full"):
        raise RestoreError(
            "Database connections must use SSL."
        )

    return {
        "host": parsed_url.hostname,
        "port": str(parsed_url.port or 5432),
        "username": unquote(parsed_url.username),
        "password": unquote(parsed_url.password or ""),
        "database": unquote(parsed_url.path.lstrip("/")),
        "ssl_mode": ssl_mode,
    }


def get_postgres_environment(config):
    env = os.environ.copy()

    env["PGPASSWORD"] = config["password"]
    env["PGSSLMODE"] = config["ssl_mode"]
    env["PGCONNECT_TIMEOUT"] = "15"

    return env


def restore_database_backup(filename):
    if not isinstance(filename, str) or not (
        BACKUP_FILENAME_PATTERN.fullmatch(filename)
    ):
        raise RestoreRejected("Invalid backup filename.")

    if not settings.SUPABASE_URL or not settings.SUPABASE_SECRET_KEY:
        raise RestoreError(
            "Supabase storage credentials are not configured."
        )

    config = get_database_connection()
    env = get_postgres_environment(config)

    def get_log_tail(log_file, limit=4000):
        log_file.seek(0, os.SEEK_END)
        size = log_file.tell()

        log_file.seek(max(0, size - limit))
        return log_file.read().decode("utf-8", errors="replace")

    with tempfile.TemporaryDirectory(
        prefix="aksyon-restore-"
    ) as temp_dir:

        dump_path = Path(temp_dir) / filename

        # Download the backup directly into a temporary file.
        storage_url = (
            f"{settings.SUPABASE_URL.rstrip('/')}"
            f"/storage/v1/object/"
            f"{quote(BUCKET_NAME, safe='')}/"
            f"{quote(filename, safe='')}"
        )

        headers = {
            "apikey": settings.SUPABASE_SECRET_KEY,
            "Authorization": (
                f"Bearer {settings.SUPABASE_SECRET_KEY}"
            ),
        }

        downloaded_size = 0

        try:
            with httpx.stream(
                "GET",
                storage_url,
                headers=headers,
                timeout=httpx.Timeout(60.0, connect=15.0),
            ) as response:

                response.raise_for_status()

                content_length = response.headers.get(
                    "content-length"
                )

                if content_length:
                    if int(content_length) > MAX_BACKUP_SIZE:
                        raise RestoreError(
                            "The selected backup exceeds "
                            "the permitted size."
                        )

                with dump_path.open("wb") as backup_file:

                    for chunk in response.iter_bytes(
                        chunk_size=1024 * 1024
                    ):
                        if not chunk:
                            continue

                        downloaded_size += len(chunk)

                        if downloaded_size > MAX_BACKUP_SIZE:
                            raise RestoreError(
                                "The selected backup exceeds "
                                "the permitted size."
                            )

                        backup_file.write(chunk)

        except RestoreError:
            raise

        except httpx.HTTPStatusError as exc:
            logger.exception(
                "Supabase rejected the backup download."
            )

            raise RestoreError(
                "Could not download the selected backup."
            ) from exc

        except (httpx.RequestError, OSError, ValueError) as exc:
            logger.exception(
                "Could not download the selected backup."
            )

            raise RestoreError(
                "Could not download the selected backup."
            ) from exc

        if downloaded_size == 0:
            raise RestoreError("The selected backup is empty.")

        # Validate the archive before touching the database.
        try:
            with tempfile.TemporaryFile() as error_log:
                validation = subprocess.run(
                    [
                        "pg_restore",
                        "--list",
                        str(dump_path),
                    ],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=error_log,
                    timeout=60,
                    check=False,
                )

                if validation.returncode != 0:
                    logger.error(
                        "Backup validation failed: %s",
                        get_log_tail(error_log),
                    )

                    raise RestoreError(
                        "The selected backup failed archive validation."
                    )

        except subprocess.TimeoutExpired as exc:
            raise RestoreError(
                "Backup archive validation timed out."
            ) from exc

        except OSError as exc:
            raise RestoreError(
                "Could not validate the backup archive."
            ) from exc

        command = [
            "pg_restore",
            "--host", config["host"],
            "--port", config["port"],
            "--username", config["username"],
            "--dbname", config["database"],
            "--no-password",
            "--schema=public",
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--single-transaction",
            "--exit-on-error",
            str(dump_path),
        ]

        try:
            with tempfile.TemporaryFile() as error_log:
                result = subprocess.run(
                    command,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=error_log,
                    timeout=RESTORE_TIMEOUT,
                    check=False,
                )

                if result.returncode != 0:
                    logger.error(
                        "Database restore failed with exit code %s: %s",
                        result.returncode,
                        get_log_tail(error_log),
                    )

                    raise RestoreError(
                        "Database restoration failed. "
                        "PostgreSQL rolled back the restore transaction."
                    )

        except subprocess.TimeoutExpired as exc:
            raise RestoreError(
                "Database restoration timed out. "
                "PostgreSQL rolled back the restore transaction."
            ) from exc

        except OSError as exc:
            raise RestoreError(
                "Could not run pg_restore."
            ) from exc

    # This command is deliberately outside the pg_restore transaction.
    # It resets the built-in privileged admin password from environment
    # variables after the database has been successfully restored.
    try:
        call_command(
            "create_privileged_admin",
            verbosity=0,
        )

    except Exception:
        logger.exception(
            "Database restore succeeded, but privileged admin "
            "bootstrap verification failed."
        )

        # Do not report the database restore as failed here.
        # The pg_restore transaction has already committed.
        return {
            "filename": filename,
            "message": "Database restored successfully.",
            "admin_bootstrap_warning": (
                "The database was restored, but privileged admin "
                "verification failed. Check the server logs."
            ),
        }

    return {
        "filename": filename,
        "message": "Database restored successfully.",
    }
