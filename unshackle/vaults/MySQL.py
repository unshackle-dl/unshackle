from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pymysql
from pymysql.cursors import DictCursor

from unshackle.core.config import config
from unshackle.core.vault import Vault, is_null_key


class MySQL(Vault):
    """Key Vault using a remotely-accessed mysql database connection."""

    bulk_writes = True
    batch_lookup = True
    has_tables = True

    def __init__(
        self, name: str, host: str, database: str, username: str, no_push: bool = False, **kwargs: Any
    ) -> None:
        """
        All extra arguments given through **kwargs will be sent to pymysql.connect.
        Use this to give more specific connection information.
        """
        super().__init__(name, no_push)
        self.slug = f"{host}:{database}:{username}"
        for timeout in ("connect_timeout", "read_timeout", "write_timeout"):
            kwargs.setdefault(timeout, config.vault_timeout or 10)
        kwargs["autocommit"] = True
        self.conn_factory = ConnectionFactory(
            dict(host=host, db=database, user=username, cursorclass=DictCursor, **kwargs)
        )

        self.permissions = self.get_permissions()
        if not self.has_permission("SELECT"):
            raise PermissionError(f"MySQL vault {self.slug} has no SELECT permission.")

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        return self.find_keys([kid], service)[kid]

    def find_keys(self, kids: Iterable[UUID | str], service: str) -> dict[UUID | str, str | None]:
        """Ask for every KID in one statement, because the lookups of one connection run one after another."""
        names = {kid: kid.hex if isinstance(kid, UUID) else kid for kid in kids}
        table = self.resolve_table(service) if names else None
        if not table:
            return dict.fromkeys(names)

        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"SELECT `kid`, `key_` FROM `{table}` WHERE `key_`!=%s AND `kid` IN ({','.join(['%s'] * len(names))})",
                ("0" * 32, *names.values()),
            )
            rows = cursor.fetchall()
        found: dict[str, str] = {}
        for row in rows:
            found.setdefault(row["kid"].lower(), row["key_"])
        return {kid: found.get(name.lower()) for kid, name in names.items()}

    def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
        table = self.resolve_table(service)
        if not table:
            return None

        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"SELECT `kid`, `key_` FROM `{table}` WHERE `key_`!=%s",
                ("0" * 32,),
            )
            rows = cursor.fetchall()
        for row in rows:
            yield row["kid"], row["key_"]

    def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
        if is_null_key(key):
            raise ValueError("You cannot add a NULL Content Key to a Vault.")

        service = self.resolve_table(service) or service

        if not self.has_permission("INSERT", table=service):
            raise PermissionError(f"MySQL vault {self.slug} has no INSERT permission.")

        if not self.has_table(service):
            try:
                self.create_table(service)
            except PermissionError:
                return False

        if isinstance(kid, UUID):
            kid = kid.hex

        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"SELECT `id` FROM `{service}` WHERE `kid`=%s AND `key_`=%s",
                (kid, key),
            )
            if not cursor.fetchone():
                cursor.execute(
                    f"INSERT INTO `{service}` (kid, key_) VALUES (%s, %s)",
                    (kid, key),
                )
        return True

    def add_keys(self, service: str, kid_keys: dict[UUID | str, str]) -> int:
        for key in kid_keys.values():
            if is_null_key(key):
                raise ValueError("You cannot add a NULL Content Key to a Vault.")

        service = self.resolve_table(service) or service

        if not self.has_permission("INSERT", table=service):
            raise PermissionError(f"MySQL vault {self.slug} has no INSERT permission.")

        if not self.has_table(service):
            try:
                self.create_table(service)
            except PermissionError:
                return 0

        if not isinstance(kid_keys, dict):
            raise ValueError(f"The kid_keys provided is not a dictionary, {kid_keys!r}")
        if not all(isinstance(kid, (str, UUID)) and isinstance(key_, str) for kid, key_ in kid_keys.items()):
            raise ValueError("Expecting dict with Key of str/UUID and value of str.")

        if any(isinstance(kid, UUID) for kid, key_ in kid_keys.items()):
            kid_keys = {kid.hex if isinstance(kid, UUID) else kid: key_ for kid, key_ in kid_keys.items()}

        if not kid_keys:
            return 0

        with self.conn_factory.cursor() as cursor:
            existing_kids: set[str] = set()
            kid_list = list(kid_keys)
            for i in range(0, len(kid_list), 10000):
                batch = kid_list[i : i + 10000]
                placeholders = ",".join(["%s"] * len(batch))
                cursor.execute(f"SELECT kid FROM `{service}` WHERE kid IN ({placeholders})", batch)
                existing_kids.update(row["kid"].lower() for row in cursor.fetchall())

            new_keys = {
                (str(kid).lower(), key.lower()): (kid, key)
                for kid, key in kid_keys.items()
                if str(kid).lower() not in existing_kids
            }
            if not new_keys:
                return 0

            cursor.executemany(
                f"INSERT INTO `{service}` (kid, key_) VALUES (%s, %s)",
                new_keys.values(),
            )
        return len(new_keys)

    def get_services(self) -> Iterator[str]:
        with self.conn_factory.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            tables = cursor.fetchall()
        for table in tables:
            # each entry has a key named `Tables_in_<db name>`
            yield list(table.values())[0]

    def resolve_table(self, name: str) -> str | None:
        """
        Get the actual Table name matching `name` case-insensitively, if it exists.

        The UPPER() comparison is explicit so the result does not depend on the server's
        `lower_case_table_names` setting. Where both spellings exist, exact case wins.
        """
        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES"
                " WHERE TABLE_SCHEMA=%s AND UPPER(TABLE_NAME)=UPPER(%s)",
                (cursor.connection.db, name),
            )
            names = [list(row.values())[0] for row in cursor.fetchall()]

        if name in names:
            return name
        return names[0] if names else None

    def has_table(self, name: str) -> bool:
        """Return True if the Vault has a Table with the specified name."""
        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                "SELECT count(TABLE_NAME) FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
                (cursor.connection.db, name),
            )
            row = cursor.fetchone()
        assert row is not None  # COUNT() always returns one row
        return list(row.values())[0] == 1

    def create_table(self, name: str) -> None:
        """Make a Table with the specified name if it does not exist yet."""
        if self.has_table(name):
            return

        if not self.has_permission("CREATE"):
            raise PermissionError(f"MySQL vault {self.slug} has no CREATE permission.")

        with self.conn_factory.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS `{name}` (
                  id          int AUTO_INCREMENT PRIMARY KEY,
                  kid         VARCHAR(64) NOT NULL,
                  key_        VARCHAR(64) NOT NULL,
                  UNIQUE(kid, key_)
                );
                """
            )

    def get_permissions(self) -> list:
        """Get and parse Grants to a more usable list tuple array."""
        with self.conn_factory.cursor() as cursor:
            cursor.execute("SHOW GRANTS")
            grants = [next(iter(x.values())) for x in cursor.fetchall()]
        grants = [tuple(x[6:].split(" TO ")[0].split(" ON ")) for x in grants]
        return [
            (
                list(map(str.strip, perms.replace("ALL PRIVILEGES", "*").split(","))),
                location.replace("`", "").split("."),
            )
            for perms, location in grants
        ]

    def has_permission(self, operation: str, database: str | None = None, table: str | None = None) -> bool:
        """Return True if the current connection has a specific permission."""
        grants = [x for x in self.permissions if x[0] == ["*"] or operation.upper() in x[0]]
        if grants and database:
            grants = [x for x in grants if x[1][0] in (database, "*")]
        if grants and table:
            grants = [x for x in grants if x[1][1] in (table, "*")]
        return bool(grants)


class ConnectionFactory:
    """One connection per vault, shared by every thread, because a vault lookup runs on a new thread each time.

    A pymysql connection is not thread-safe, so each cursor holds the lock until it closes. The cursor pings a
    connection idle for PING_AFTER seconds first, since a NAT or VPN can drop it silently. A failed connect raises
    ConnectionError, so Vaults skips the vault for the rest of the run.
    """

    PING_AFTER = 10.0

    def __init__(self, con: dict) -> None:
        self._con = con
        self._conn: pymysql.Connection[DictCursor] | None = None
        self._lock = threading.RLock()
        self._used = 0.0

    @contextmanager
    def cursor(self) -> Iterator[DictCursor]:
        with self._lock:
            try:
                if self._conn is None:
                    self._conn = pymysql.connect(**self._con)
                elif time.monotonic() - self._used > self.PING_AFTER:
                    self._conn.ping(reconnect=True)
            except pymysql.err.OperationalError as e:
                raise ConnectionError(str(e)) from e
            try:
                with self._conn.cursor() as cursor:
                    yield cursor
            finally:
                self._used = time.monotonic()
