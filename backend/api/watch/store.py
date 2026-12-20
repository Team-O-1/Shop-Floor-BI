from contextlib import closing, contextmanager
import json
import sqlite3
from uuid import uuid4

from .models import Packet


class Archive:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS letterheads(
                    owner TEXT, rule TEXT, data BLOB, PRIMARY KEY(owner,rule));
                CREATE TABLE IF NOT EXISTS notebooks(
                    id TEXT PRIMARY KEY, owner TEXT, kind TEXT, content TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE INDEX IF NOT EXISTS notebooks_owner ON notebooks(owner,kind,created);
                CREATE TABLE IF NOT EXISTS rules(
                    id TEXT PRIMARY KEY, owner TEXT, kind TEXT, name TEXT, config TEXT, since TEXT,
                    enabled INTEGER DEFAULT 1, UNIQUE(owner,kind,name));
                CREATE TABLE IF NOT EXISTS reports(
                    id TEXT PRIMARY KEY, owner TEXT, kind TEXT, ref TEXT, slot TEXT, end_at TEXT,
                    meta TEXT, packet TEXT, xlsx BLOB, docx BLOB, UNIQUE(owner,kind,ref,slot));
                CREATE INDEX IF NOT EXISTS reports_recent ON reports(owner,kind,end_at);
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def letterhead(self, owner, rule, data=None):
        with self.connect() as db:
            if data:
                db.execute("INSERT INTO letterheads VALUES(?,?,?)", (owner, rule, data))
            row = db.execute("SELECT data FROM letterheads WHERE owner=? AND rule=?", (owner, rule)).fetchone()
            return row[0] if row else None

    def add(self, owner, kind, config, since):
        uid = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM rules WHERE owner=? AND kind=?", (owner, kind)).fetchone()[0] >= 24:
                raise ValueError("Можно сохранить до 24 записей каждого типа в профиле.")
            try:
                db.execute("INSERT INTO rules(id,owner,kind,name,config,since) VALUES(?,?,?,?,?,?)",
                           (uid, owner, kind, config["name"].casefold(), json.dumps(config), since))
            except sqlite3.IntegrityError:
                raise ValueError("Такое название уже занято. Выберите другое.") from None
        return uid

    def switch(self, owner, uid, enabled):
        with self.connect() as db:
            return db.execute("UPDATE rules SET enabled=? WHERE owner=? AND id=? AND kind='template'",
                              (int(enabled), owner, uid)).rowcount

    def rules(self, owner=None):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM rules WHERE owner=?" if owner else
                              "SELECT * FROM rules WHERE enabled=1", (owner,) if owner else ()).fetchall()
        return [dict(row, config=json.loads(row["config"]), enabled=bool(row["enabled"])) for row in rows]

    def save(self, owner, kind, ref, slot, end, info, packet, files):
        uid = uuid4().hex
        meta = {**info, "formats": packet.response.publication.formats, "title": packet.response.publication.title}
        with self.connect() as db:
            row = db.execute("""
                INSERT INTO reports VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(owner,kind,ref,slot) DO UPDATE SET
                    end_at=excluded.end_at,meta=excluded.meta,packet=excluded.packet,xlsx=excluded.xlsx,docx=excluded.docx
                RETURNING id
            """, (uid, owner, kind, ref, slot, end, json.dumps(meta), packet.model_dump_json(),
                  files.get("xlsx"), files.get("docx"))).fetchone()
            return row[0]

    def summaries(self, owner, kind, ref="", limit=100):
        with self.connect() as db:
            rows = db.execute("""
                SELECT id,kind,slot,ref,end_at,meta FROM reports WHERE owner=? AND kind=? AND ref=?
                ORDER BY end_at DESC,coalesce(json_extract(meta,'$.machine'),'S-102') LIMIT ?
            """, (owner, kind, ref, limit)).fetchall()
        return [{**json.loads(r["meta"]), "id": r["id"], "slot": r["slot"], "kind": r["kind"],
                 "ref": r["ref"], "end": r["end_at"]} for r in rows]

    def get(self, owner, uid, field="packet", *, include_control=True):
        if field not in ("packet", "xlsx", "docx"):
            raise ValueError("Unsupported report field")
        with self.connect() as db:
            row = db.execute(f"SELECT {field}, kind, owner FROM reports WHERE id=? AND owner IN ('',?)",
                             (uid, owner)).fetchone()
        if not row or not row[field]:
            return None
        if not include_control and row["kind"] in {"review", "pair"} and not row["owner"]:
            return None
        return Packet.model_validate_json(row[field]) if field == "packet" else row[field]

    def report_info(self, owner, uid):
        with self.connect() as db:
            row = db.execute("SELECT kind,meta FROM reports WHERE id=? AND owner IN ('',?)", (uid, owner)).fetchone()
        return dict(json.loads(row["meta"]), kind=row["kind"]) if row else None
