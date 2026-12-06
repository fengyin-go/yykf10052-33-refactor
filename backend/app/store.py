"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            # 动作原回执独立登记，写入复用当前业务事务连接，事务回滚时回执一并回滚。
            db.execute(
                "CREATE TABLE IF NOT EXISTS action_receipts "
                "(no TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def _receipt_db(self):
        active = self.active.get()
        if active is not None:
            return active[0], False
        return self.connect(), True

    def save_receipt(self, receipt: dict) -> None:
        """登记动作原回执；处于业务事务内时复用同一连接，随事务一起提交或回滚。"""
        db, owns = self._receipt_db()
        try:
            db.execute(
                "INSERT INTO action_receipts VALUES (?,?)",
                (receipt["receipt_no"], json.dumps(receipt, ensure_ascii=False)),
            )
        finally:
            if owns:
                db.close()

    def next_receipt_seq(self) -> int:
        db, owns = self._receipt_db()
        try:
            return int(db.execute("SELECT COUNT(*) FROM action_receipts").fetchone()[0]) + 1
        finally:
            if owns:
                db.close()

    def find_receipt(self, receipt_no: str) -> dict | None:
        db, owns = self._receipt_db()
        try:
            row = db.execute(
                "SELECT payload FROM action_receipts WHERE no=?", (receipt_no,)
            ).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            if owns:
                db.close()

    def all_receipts(self) -> list[dict]:
        db, owns = self._receipt_db()
        try:
            rows = db.execute("SELECT payload FROM action_receipts ORDER BY rowid").fetchall()
        finally:
            if owns:
                db.close()
        return [json.loads(encoded) for encoded, in rows]

    def receipts_for(self, module: str, entry_id: int) -> list[dict]:
        return [
            receipt for receipt in self.all_receipts()
            if receipt.get("module") == module and receipt.get("entry_id") == entry_id
        ]

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
