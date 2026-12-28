import asyncio
import json
import logging
import os
import sqlite3
from pathlib import Path
from sqlite3 import Connection, Cursor
from typing import Any, Dict, List, Set, Tuple

from openwpm.types import VisitId

from .storage_providers import StructuredStorageProvider, TableName

SCHEMA_FILE = os.path.join(os.path.dirname(__file__), "schema.sql")


class SQLiteStorageProvider(StructuredStorageProvider):
    db: Connection
    cur: Cursor

    def __init__(self, db_path: Path) -> None:
        super().__init__()
        self.db_path = db_path
        self._sql_counter = 0
        self._sql_commit_time = 0
        # All visits share one transaction
        self._uncommitted_visits: Set[VisitId] = set()
        self._rolled_back_visits: Set[VisitId] = set()
        self.logger = logging.getLogger("openwpm")

    async def init(self) -> None:
        # Commits run in a thread, so that a slow disk doesn't stop storage from
        # reading. While records come in, the lock guards the connection.
        self._lock = asyncio.Lock()
        self.db = sqlite3.connect(str(self.db_path), check_same_thread=False)
        # Otherwise a big transaction is partly written before its commit
        self.db.execute("PRAGMA cache_spill = OFF")
        self.cur = self.db.cursor()
        self._create_tables()

    def _create_tables(self) -> None:
        """Create tables (if this is a new database)"""
        with open(SCHEMA_FILE, "r") as f:
            self.db.executescript(f.read())
        # CREATE TABLE IF NOT EXISTS leaves a database created before v0.40.0
        # without this column, and every stealth record would fail to insert.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(javascript)")}
        if "receiver" not in columns:
            self.db.execute("ALTER TABLE javascript ADD COLUMN receiver TEXT")
        self.db.commit()

    def _check_for_rollback(self) -> None:
        """SQLite itself rolls back on some errors, e.g. a full disk"""
        if not self.db.in_transaction:
            self._rolled_back_visits |= self._uncommitted_visits
            self._uncommitted_visits.clear()

    async def flush_cache(self) -> None:
        # Shielded: the thread goes on after a cancellation, so the lock must be kept
        await asyncio.shield(self._flush())

    async def _flush(self) -> None:
        async with self._lock:
            await self._commit()

    async def _commit(self) -> None:
        self._check_for_rollback()
        await asyncio.to_thread(self.db.commit)
        self._uncommitted_visits.clear()

    async def store_record(
        self, table: TableName, visit_id: VisitId, record: Dict[str, Any]
    ) -> None:
        """Submit a record to be stored
        The storing might not happen immediately
        """
        assert self.cur is not None
        statement, args = self._generate_insert(table=table, data=record)
        for i in range(len(args)):
            if isinstance(args[i], bytes):
                args[i] = str(args[i], errors="ignore")
            elif callable(args[i]):
                args[i] = str(args[i])
            elif type(args[i]) == dict:
                args[i] = json.dumps(args[i])
        async with self._lock:
            self._check_for_rollback()
            self.cur.execute(statement, args)
            self._uncommitted_visits.add(visit_id)
            self._sql_counter += 1

    @staticmethod
    def _generate_insert(
        table: TableName, data: Dict[str, Any]
    ) -> Tuple[str, List[Any]]:
        """Generate a SQL query from `record`"""
        statement = "INSERT INTO %s (" % table
        value_str = "VALUES ("
        values = list()
        first = True
        for field, value in data.items():
            statement += "" if first else ", "
            statement += field
            value_str += "?" if first else ",?"
            values.append(value)
            first = False
        statement = statement + ") " + value_str + ")"
        return statement, values

    def execute_statement(self, statement: str) -> None:
        self.cur.execute(statement)
        self.db.commit()

    async def finalize_visit_id(
        self, visit_id: VisitId, interrupted: bool = False
    ) -> None:
        async with self._lock:
            await self._finalize_visit_id(visit_id, interrupted)

    async def _finalize_visit_id(self, visit_id: VisitId, interrupted: bool) -> None:
        self._check_for_rollback()
        if interrupted:
            self.logger.warning("Visit with visit_id %d got interrupted", visit_id)
            try:
                await self._mark_incomplete(visit_id)
            except sqlite3.Error:
                if not self.db.in_transaction:
                    # The entry alone may still fit on a full disk
                    self._check_for_rollback()
                    await self._mark_incomplete(visit_id)
                raise
            return
        if visit_id in self._rolled_back_visits:
            self._rolled_back_visits.remove(visit_id)
            raise RuntimeError("Records were rolled back")
        await self._commit()

    async def _mark_incomplete(self, visit_id: VisitId) -> None:
        self.cur.execute("INSERT INTO incomplete_visits VALUES (?)", (visit_id,))
        await self._commit()

    async def shutdown(self) -> None:
        self.db.commit()
        self.db.close()
