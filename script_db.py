"""流程数据库：裁判 Agent 的权威剧本流程来源（SQLite 单文件，零部署）。

设计目标
--------
裁判 Agent 是唯一写入者；DM 只能**只读**；玩家只看得到 DM 发给自己的那一轮。
本模块只负责存取，**不做权限判断**——权限在 referee_director.py 里统一把关。

表一览
------
scripts        剧本元数据 + 编译状态
dm_steps       裁判编排的每一步动作（核心表）
clues          线索池
dm_lines       DM 每轮发言稿（可带条件）
assets_extra   非线索物料：地图 / 道具 / 音频 / 照片
vote_rules     投票规则（哪轮投、怎么算）
module_config  模块开关与参数（每剧本一套）
conditions     条件分支（若…则…）
compile_log    编译/人工确认日志
role_scripts   角色分轮剧本（图片 OCR 转 MD 后存这里）
script_grants  角色剧本发放审计（谁在何时把哪轮发给了谁）
"""
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# 数据库位置：默认项目根目录 scripts.db，可用 MM_SCRIPT_DB 覆盖（测试隔离用）
_ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("MM_SCRIPT_DB") or (_ROOT / "scripts.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS scripts (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    source_file   TEXT,
    source_hash   TEXT,
    player_count  INTEGER,
    killer_count  INTEGER,
    rounds        INTEGER DEFAULT 4,
    meta_json     TEXT DEFAULT '{}',
    tags_json     TEXT DEFAULT '[]',
    status        TEXT DEFAULT 'draft',      -- draft / confirmed / archived
    compiled_at   REAL,
    created_at    REAL
);

CREATE TABLE IF NOT EXISTS characters (
    script_id     TEXT NOT NULL,
    role_id       TEXT NOT NULL,
    name          TEXT,
    identity      TEXT DEFAULT 'civilian',   -- killer / civilian / npc
    secret        TEXT DEFAULT '',
    background    TEXT DEFAULT '',
    alibi         TEXT DEFAULT '',
    goals_json    TEXT DEFAULT '[]',
    extra_json    TEXT DEFAULT '{}',
    PRIMARY KEY (script_id, role_id)
);

CREATE TABLE IF NOT EXISTS dm_steps (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id     TEXT NOT NULL,
    round         INTEGER DEFAULT 1,
    phase         TEXT DEFAULT 'search',
    seq           INTEGER DEFAULT 0,
    action_type   TEXT NOT NULL,             -- speak/give_clue/show_image/play_audio/npc_enter/public_task/grant_script/vote/custom
    payload_json  TEXT DEFAULT '{}',
    condition_json TEXT DEFAULT '{}',
    note          TEXT
);
CREATE INDEX IF NOT EXISTS ix_steps ON dm_steps(script_id, round, phase, seq);

CREATE TABLE IF NOT EXISTS clues (
    id            TEXT NOT NULL,
    script_id     TEXT NOT NULL,
    number        INTEGER,
    name          TEXT,
    content       TEXT,
    source        TEXT,
    batch         INTEGER,
    visibility    TEXT DEFAULT 'public',     -- public / must_public / private
    holder_rule   TEXT DEFAULT 'all',        -- all / role:<id> / random / on_request
    media_id      TEXT,
    is_internal   INTEGER DEFAULT 0,
    extra_json    TEXT DEFAULT '{}',
    PRIMARY KEY (script_id, id)
);
CREATE INDEX IF NOT EXISTS ix_clues ON clues(script_id, batch);

CREATE TABLE IF NOT EXISTS dm_lines (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id     TEXT NOT NULL,
    round         INTEGER DEFAULT 1,
    phase         TEXT DEFAULT 'read',
    scenario      TEXT DEFAULT '',
    text          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assets_extra (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id     TEXT NOT NULL,
    type          TEXT NOT NULL,             -- map / prop / audio / photo / npc
    round         INTEGER DEFAULT 1,
    trigger       TEXT DEFAULT 'phase_start',
    name          TEXT,
    media_id      TEXT,
    payload_json  TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS vote_rules (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id     TEXT NOT NULL,
    round         INTEGER DEFAULT 1,
    enabled       INTEGER DEFAULT 1,
    quorum        INTEGER DEFAULT 0,
    multiple_rounds INTEGER DEFAULT 0,
    tally_rule    TEXT DEFAULT 'plurality',
    extra_json    TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS module_config (
    script_id     TEXT NOT NULL,
    module_id     TEXT NOT NULL,
    enabled       INTEGER DEFAULT 1,
    params_json   TEXT DEFAULT '{}',
    model         TEXT,
    PRIMARY KEY (script_id, module_id)
);

CREATE TABLE IF NOT EXISTS conditions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id     TEXT NOT NULL,
    step_id       INTEGER,
    expr          TEXT NOT NULL,             -- 如 clue_shown:clue_03 / asked:role_a>=2
    action_json   TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS compile_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id     TEXT NOT NULL,
    level         TEXT DEFAULT 'info',       -- info / warn / error / confirm
    message       TEXT NOT NULL,
    resolved      INTEGER DEFAULT 0,         -- 0=待确认，1=已批量/逐条通过
    created_at    REAL
);

CREATE TABLE IF NOT EXISTS role_scripts (
    script_id     TEXT NOT NULL,
    role_id       TEXT NOT NULL,
    round         INTEGER NOT NULL,
    content_md    TEXT DEFAULT '',
    tasks_md      TEXT DEFAULT '',
    source_asset_id TEXT,
    status        TEXT DEFAULT 'draft',      -- draft / confirmed
    PRIMARY KEY (script_id, role_id, round)
);

CREATE TABLE IF NOT EXISTS score_cards (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id       TEXT NOT NULL,
    script_id     TEXT,
    role_id       TEXT NOT NULL,
    name          TEXT,
    total         REAL DEFAULT 0,
    rank          INTEGER DEFAULT 0,
    dims_json     TEXT DEFAULT '{}',
    reasons_json  TEXT DEFAULT '{}',
    llm_used      INTEGER DEFAULT 0,
    created_at    REAL
);
CREATE INDEX IF NOT EXISTS ix_scores ON score_cards(room_id, rank);

CREATE TABLE IF NOT EXISTS script_grants (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id       TEXT NOT NULL,
    script_id     TEXT,
    round         INTEGER NOT NULL,
    role_id       TEXT NOT NULL,
    granted_by    TEXT DEFAULT 'referee',
    granted_at    REAL,
    status        TEXT DEFAULT 'granted'
);
CREATE INDEX IF NOT EXISTS ix_grants ON script_grants(room_id, role_id, round);
"""


def _now() -> float:
    return time.time()


def _dumps(v: Any) -> str:
    return json.dumps(v or {}, ensure_ascii=False)


def _loads(s: Optional[str]) -> Any:
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        return {}


class ScriptDB:
    """流程数据库。所有方法返回 plain dict / list，便于直接 JSON 化。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path or DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    # ---------- 基础设施 ----------
    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.path))
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def _init(self) -> None:
        with self._conn() as c:
            c.executescript(SCHEMA)
            # 老库迁移：缺列则补（保证旧 scripts.db 能直接用）
            for table, col, ddl in (
                    ("scripts", "tags_json", "TEXT DEFAULT '[]'"),
                    ("compile_log", "resolved", "INTEGER DEFAULT 0")):
                cols = [r[1] for r in c.execute(
                    f"PRAGMA table_info({table})").fetchall()]
                if col not in cols:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    @staticmethod
    def _row(r: sqlite3.Row) -> Dict:
        return {k: r[k] for k in r.keys()}

    # ---------- scripts ----------
    def upsert_script(self, sid: str, name: str, **kw) -> Dict:
        meta = kw.pop("meta", None)
        tags = kw.pop("tags", None)
        with self._conn() as c:
            old = c.execute("SELECT id FROM scripts WHERE id=?", (sid,)).fetchone()
            if old:
                clauses = [f"{k}=?" for k in kw if k in {
                    "source_file", "source_hash", "player_count", "killer_count",
                    "rounds", "status", "compiled_at"}]
                vals = [kw[k] for k in kw if k in {
                    "source_file", "source_hash", "player_count", "killer_count",
                    "rounds", "status", "compiled_at"}]
                if meta is not None:
                    clauses.append("meta_json=?")
                    vals.append(_dumps(meta))
                if tags is not None:
                    clauses.append("tags_json=?")
                    vals.append(json.dumps(list(tags), ensure_ascii=False))
                if clauses:
                    c.execute(
                        f"UPDATE scripts SET {', '.join(clauses)} WHERE id=?",
                        (*vals, sid))
            else:
                c.execute(
                    "INSERT INTO scripts(id,name,source_file,source_hash,player_count,"
                    "killer_count,rounds,meta_json,tags_json,status,compiled_at,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, name, kw.get("source_file"), kw.get("source_hash"),
                     kw.get("player_count"), kw.get("killer_count"),
                     kw.get("rounds", 4), _dumps(meta or {}),
                     json.dumps(list(tags or []), ensure_ascii=False),
                     kw.get("status", "draft"), kw.get("compiled_at", _now()), _now()))
        return self.get_script(sid) or {}

    @staticmethod
    def _tags_of(row: Dict) -> List[str]:
        raw = row.pop("tags_json", "[]")
        try:
            tags = json.loads(raw or "[]")
        except Exception:
            tags = []
        return [str(t) for t in tags] if isinstance(tags, list) else []

    def get_script(self, sid: str) -> Optional[Dict]:
        with self._conn() as c:
            r = c.execute("SELECT * FROM scripts WHERE id=?", (sid,)).fetchone()
        if not r:
            return None
        d = self._row(r)
        d["meta"] = _loads(d.pop("meta_json", "{}"))
        d["tags"] = self._tags_of(d)
        return d

    def list_scripts(self, status: Optional[str] = None,
                     tag: Optional[str] = None) -> List[Dict]:
        sql = "SELECT * FROM scripts"
        args: tuple = ()
        if status:
            sql += " WHERE status=?"
            args = (status,)
        sql += " ORDER BY created_at DESC"
        with self._conn() as c:
            out = []
            for r in c.execute(sql, args).fetchall():
                d = self._row(r)
                d["meta"] = _loads(d.pop("meta_json", "{}"))
                d["tags"] = self._tags_of(d)
                if tag and tag not in d["tags"]:
                    continue
                out.append(d)
            return out

    def confirm_script(self, sid: str) -> bool:
        with self._conn() as c:
            cur = c.execute("UPDATE scripts SET status='confirmed' WHERE id=?", (sid,))
            return cur.rowcount > 0

    # ---------- 维护 ----------
    def reset_script_data(self, sid: str) -> None:
        """清空某剧本的派生数据（编译前调用，保证重复编译不累加）。

        保留 scripts 元数据与 script_grants 审计（审计是历史，不能删）。
        """
        tables = ("characters", "dm_steps", "clues", "dm_lines", "assets_extra",
                  "vote_rules", "module_config", "conditions", "role_scripts",
                  "compile_log")
        with self._conn() as c:
            for t in tables:
                c.execute(f"DELETE FROM {t} WHERE script_id=?", (sid,))

    # ---------- characters ----------
    def add_character(self, sid: str, role_id: str, name: str = "",
                      identity: str = "civilian", secret: str = "",
                      background: str = "", alibi: str = "",
                      goals: Optional[list] = None, extra: Optional[Dict] = None) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO characters(script_id,role_id,name,identity,"
                "secret,background,alibi,goals_json,extra_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (sid, role_id, name or role_id, identity, secret, background, alibi,
                 _dumps(goals or []), _dumps(extra)))

    def characters(self, sid: str) -> List[Dict]:
        with self._conn() as c:
            out = []
            for r in c.execute(
                    "SELECT * FROM characters WHERE script_id=? ORDER BY role_id",
                    (sid,)).fetchall():
                d = self._row(r)
                d["goals"] = _loads(d.pop("goals_json", "[]"))
                d["extra"] = _loads(d.pop("extra_json", "{}"))
                out.append(d)
            return out

    # ---------- dm_steps ----------
    def add_step(self, sid: str, action_type: str, round: int = 1,
                 phase: str = "search", seq: int = 0,
                 payload: Optional[Dict] = None,
                 condition: Optional[Dict] = None, note: str = "") -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO dm_steps(script_id,round,phase,seq,action_type,"
                "payload_json,condition_json,note) VALUES(?,?,?,?,?,?,?,?)",
                (sid, round, phase, seq, action_type, _dumps(payload),
                 _dumps(condition), note))
            return int(cur.lastrowid)

    def steps(self, sid: str, round: Optional[int] = None,
              phase: Optional[str] = None) -> List[Dict]:
        sql = "SELECT * FROM dm_steps WHERE script_id=?"
        args: list = [sid]
        if round is not None:
            sql += " AND round=?"
            args.append(round)
        if phase:
            sql += " AND phase=?"
            args.append(phase)
        sql += " ORDER BY round, phase, seq, id"
        with self._conn() as c:
            out = []
            for r in c.execute(sql, tuple(args)).fetchall():
                d = self._row(r)
                d["payload"] = _loads(d.pop("payload_json", "{}"))
                d["condition"] = _loads(d.pop("condition_json", "{}"))
                out.append(d)
            return out

    # ---------- clues ----------
    def add_clue(self, sid: str, cid: str, name: str, content: str = "", **kw) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO clues(id,script_id,number,name,content,source,"
                "batch,visibility,holder_rule,media_id,is_internal,extra_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, sid, kw.get("number"), name, content, kw.get("source"),
                 kw.get("batch"), kw.get("visibility", "public"),
                 kw.get("holder_rule", "all"), kw.get("media_id"),
                 1 if kw.get("is_internal") else 0, _dumps(kw.get("extra"))))

    def clues(self, sid: str, batch: Optional[int] = None) -> List[Dict]:
        sql = "SELECT * FROM clues WHERE script_id=?"
        args: list = [sid]
        if batch is not None:
            sql += " AND batch=?"
            args.append(batch)
        sql += " ORDER BY number, id"
        with self._conn() as c:
            out = []
            for r in c.execute(sql, tuple(args)).fetchall():
                d = self._row(r)
                d["extra"] = _loads(d.pop("extra_json", "{}"))
                out.append(d)
            return out

    # ---------- dm_lines ----------
    def add_line(self, sid: str, text: str, round: int = 1,
                 phase: str = "read", scenario: str = "") -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO dm_lines(script_id,round,phase,scenario,text) "
                "VALUES(?,?,?,?,?)", (sid, round, phase, scenario, text))
            return int(cur.lastrowid)

    def lines(self, sid: str, round: Optional[int] = None) -> List[Dict]:
        sql = "SELECT * FROM dm_lines WHERE script_id=?"
        args: list = [sid]
        if round is not None:
            sql += " AND round=?"
            args.append(round)
        sql += " ORDER BY round, id"
        with self._conn() as c:
            return [self._row(r) for r in c.execute(sql, tuple(args)).fetchall()]

    # ---------- assets_extra ----------
    def add_asset(self, sid: str, type_: str, name: str = "", round: int = 1,
                  trigger: str = "phase_start", media_id: Optional[str] = None,
                  payload: Optional[Dict] = None) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO assets_extra(script_id,type,round,trigger,name,media_id,"
                "payload_json) VALUES(?,?,?,?,?,?,?)",
                (sid, type_, round, trigger, name, media_id, _dumps(payload)))
            return int(cur.lastrowid)

    def assets(self, sid: str, round: Optional[int] = None) -> List[Dict]:
        sql = "SELECT * FROM assets_extra WHERE script_id=?"
        args: list = [sid]
        if round is not None:
            sql += " AND round=?"
            args.append(round)
        sql += " ORDER BY round, id"
        with self._conn() as c:
            out = []
            for r in c.execute(sql, tuple(args)).fetchall():
                d = self._row(r)
                d["payload"] = _loads(d.pop("payload_json", "{}"))
                out.append(d)
            return out

    # ---------- 物料：绑定素材 / 查询 ----------
    def set_asset_media(self, sid: str, name: str, media_id: str,
                        round: Optional[int] = None) -> int:
        """给同名物料绑定素材 id；没有该物料就新建一条（type 由调用方给默认）。"""
        sql = "UPDATE assets_extra SET media_id=? WHERE script_id=? AND name=?"
        args: list = [media_id, sid, name]
        if round is not None:
            sql += " AND round=?"
            args.append(round)
        with self._conn() as c:
            cur = c.execute(sql, tuple(args))
            return int(cur.rowcount or 0)

    def delete_asset(self, sid: str, asset_id: int) -> bool:
        """删除一条物料（只限该剧本，防止误删别人的）。"""
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM assets_extra WHERE id=? AND script_id=?", (asset_id, sid))
            return bool(cur.rowcount)

    def find_assets(self, sid: str, name: str = "",
                    round: Optional[int] = None) -> List[Dict]:
        sql = "SELECT * FROM assets_extra WHERE script_id=?"
        args: list = [sid]
        if name:
            sql += " AND name=?"
            args.append(name)
        if round is not None:
            sql += " AND round=?"
            args.append(round)
        sql += " ORDER BY round, id"
        with self._conn() as c:
            out = []
            for r in c.execute(sql, tuple(args)).fetchall():
                d = self._row(r)
                d["payload"] = _loads(d.pop("payload_json", "{}"))
                out.append(d)
            return out

    # ---------- vote_rules ----------
    def set_vote_rule(self, sid: str, round: int, enabled: bool = True,
                      quorum: int = 0, multiple_rounds: bool = False,
                      tally_rule: str = "plurality", extra: Optional[Dict] = None) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM vote_rules WHERE script_id=? AND round=?", (sid, round))
            c.execute(
                "INSERT INTO vote_rules(script_id,round,enabled,quorum,multiple_rounds,"
                "tally_rule,extra_json) VALUES(?,?,?,?,?,?,?)",
                (sid, round, 1 if enabled else 0, quorum,
                 1 if multiple_rounds else 0, tally_rule, _dumps(extra)))

    def vote_rules(self, sid: str) -> List[Dict]:
        with self._conn() as c:
            out = []
            for r in c.execute(
                    "SELECT * FROM vote_rules WHERE script_id=? ORDER BY round",
                    (sid,)).fetchall():
                d = self._row(r)
                d["extra"] = _loads(d.pop("extra_json", "{}"))
                out.append(d)
            return out

    # ---------- module_config ----------
    def set_module(self, sid: str, module_id: str, enabled: bool = True,
                   params: Optional[Dict] = None, model: Optional[str] = None) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO module_config(script_id,module_id,enabled,"
                "params_json,model) VALUES(?,?,?,?,?)",
                (sid, module_id, 1 if enabled else 0, _dumps(params), model))

    def modules(self, sid: str) -> Dict[str, Dict]:
        with self._conn() as c:
            out = {}
            for r in c.execute(
                    "SELECT * FROM module_config WHERE script_id=?", (sid,)).fetchall():
                d = self._row(r)
                out[d["module_id"]] = {
                    "enabled": bool(d["enabled"]),
                    "params": _loads(d.pop("params_json", "{}")),
                    "model": d["model"],
                }
            return out

    # ---------- conditions ----------
    def add_condition(self, sid: str, expr: str, action: Dict,
                      step_id: Optional[int] = None) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO conditions(script_id,step_id,expr,action_json) "
                "VALUES(?,?,?,?)", (sid, step_id, expr, _dumps(action)))
            return int(cur.lastrowid)

    def conditions(self, sid: str) -> List[Dict]:
        with self._conn() as c:
            out = []
            for r in c.execute(
                    "SELECT * FROM conditions WHERE script_id=? ORDER BY id",
                    (sid,)).fetchall():
                d = self._row(r)
                d["action"] = _loads(d.pop("action_json", "{}"))
                out.append(d)
            return out

    # ---------- compile_log ----------
    def log(self, sid: str, message: str, level: str = "info") -> None:
        with self._conn() as c:
            c.execute("INSERT INTO compile_log(script_id,level,message,created_at) "
                      "VALUES(?,?,?,?)", (sid, level, message, _now()))

    def logs(self, sid: str) -> List[Dict]:
        with self._conn() as c:
            return [self._row(r) for r in c.execute(
                "SELECT * FROM compile_log WHERE script_id=? ORDER BY id", (sid,)).fetchall()]

    def resolve_logs(self, sid: str, log_ids: Optional[List[int]] = None,
                     all_confirm: bool = False) -> int:
        """把待确认日志标记为已处理，返回实际标记的条数。
        all_confirm 时只处理 level='confirm' 的行；传 ids 时只处理该剧本的指定 id。"""
        with self._conn() as c:
            if all_confirm:
                cur = c.execute(
                    "UPDATE compile_log SET resolved=1 WHERE script_id=? "
                    "AND level='confirm' AND (resolved IS NULL OR resolved=0)",
                    (sid,))
            elif log_ids:
                ids = [int(i) for i in log_ids]
                if not ids:
                    return 0
                marks = ",".join("?" for _ in ids)
                cur = c.execute(
                    f"UPDATE compile_log SET resolved=1 WHERE script_id=? "
                    f"AND id IN ({marks}) AND (resolved IS NULL OR resolved=0)",
                    (sid, *ids))
            else:
                return 0
            return int(cur.rowcount or 0)

    def unresolved_confirm_count(self, sid: str) -> int:
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM compile_log WHERE script_id=? "
                "AND level='confirm' AND (resolved IS NULL OR resolved=0)",
                (sid,)).fetchone()
            return int(row["n"])

    # ---------- role_scripts（角色分轮剧本）----------
    def add_role_script(self, sid: str, role_id: str, round: int,
                        content_md: str = "", tasks_md: str = "",
                        source_asset_id: Optional[str] = None,
                        status: str = "draft") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO role_scripts(script_id,role_id,round,"
                "content_md,tasks_md,source_asset_id,status) VALUES(?,?,?,?,?,?,?)",
                (sid, role_id, round, content_md, tasks_md, source_asset_id, status))

    def role_script(self, sid: str, role_id: str, round: int) -> Optional[Dict]:
        with self._conn() as c:
            r = c.execute(
                "SELECT * FROM role_scripts WHERE script_id=? AND role_id=? AND round=?",
                (sid, role_id, round)).fetchone()
        return self._row(r) if r else None

    def role_scripts_of(self, sid: str, role_id: str) -> List[Dict]:
        with self._conn() as c:
            return [self._row(r) for r in c.execute(
                "SELECT * FROM role_scripts WHERE script_id=? AND role_id=? ORDER BY round",
                (sid, role_id)).fetchall()]

    def roles_with_scripts(self, sid: str) -> List[str]:
        """哪些角色在库里已有剧本。"""
        with self._conn() as c:
            rows = c.execute(
                "SELECT DISTINCT role_id FROM role_scripts WHERE script_id=? ORDER BY role_id",
                (sid,)).fetchall()
            return [r["role_id"] for r in rows]

    def confirm_role_scripts(self, sid: str, role_id: Optional[str] = None) -> int:
        with self._conn() as c:
            if role_id:
                cur = c.execute(
                    "UPDATE role_scripts SET status='confirmed' "
                    "WHERE script_id=? AND role_id=?", (sid, role_id))
            else:
                cur = c.execute(
                    "UPDATE role_scripts SET status='confirmed' WHERE script_id=?", (sid,))
            return cur.rowcount

    # ---------- script_grants（发放审计）----------
    def grant(self, room_id: str, script_id: Optional[str], round: int,
              role_id: str, granted_by: str = "referee") -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO script_grants(room_id,script_id,round,role_id,granted_by,"
                "granted_at,status) VALUES(?,?,?,?,?,?, 'granted')",
                (room_id, script_id, round, role_id, granted_by, _now()))
            return int(cur.lastrowid)

    def is_granted(self, room_id: str, role_id: str, round: int) -> bool:
        with self._conn() as c:
            r = c.execute(
                "SELECT 1 FROM script_grants WHERE room_id=? AND role_id=? AND round=? "
                "AND status='granted' LIMIT 1", (room_id, role_id, round)).fetchone()
            return bool(r)

    def granted_rounds(self, room_id: str, role_id: str) -> List[int]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT DISTINCT round FROM script_grants WHERE room_id=? AND role_id=? "
                "AND status='granted' ORDER BY round", (room_id, role_id)).fetchall()
            return [int(r["round"]) for r in rows]

    def grants(self, room_id: str) -> List[Dict]:
        with self._conn() as c:
            return [self._row(r) for r in c.execute(
                "SELECT * FROM script_grants WHERE room_id=? ORDER BY granted_at",
                (room_id,)).fetchall()]

    # ---------- score_cards（评分，仅主持人可见）----------
    def save_scores(self, room_id: str, cards: List[Dict],
                    script_id: Optional[str] = None, llm_used: bool = False) -> int:
        with self._conn() as c:
            c.execute("DELETE FROM score_cards WHERE room_id=?", (room_id,))
            for i, card in enumerate(cards, 1):
                rank_val = int(card.get("rank") or 0) or i   # 兜底：没名次就按传入顺序
                c.execute(
                    "INSERT INTO score_cards(room_id,script_id,role_id,name,total,rank,"
                    "dims_json,reasons_json,llm_used,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (room_id, script_id, card.get("role_id"), card.get("name"),
                     float(card.get("total") or 0), rank_val,
                     _dumps(card.get("dims")), _dumps(card.get("reasons")),
                     1 if llm_used else 0, _now()))
            return len(cards)

    def scores_of(self, room_id: str) -> List[Dict]:
        with self._conn() as c:
            out = []
            for r in c.execute(
                    "SELECT * FROM score_cards WHERE room_id=? ORDER BY rank, total DESC",
                    (room_id,)).fetchall():
                d = self._row(r)
                d["dims"] = _loads(d.pop("dims_json", "{}"))
                d["reasons"] = _loads(d.pop("reasons_json", "{}"))
                d["llm_used"] = bool(d.get("llm_used"))
                out.append(d)
            return out

    # ---------- 汇总 ----------
    def stats(self, sid: str) -> Dict:
        with self._conn() as c:
            def n(table: str) -> int:
                row = c.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE script_id=?", (sid,)
                ).fetchone()
                return int(row["n"])
            return {
                "script": self.get_script(sid),
                "characters": n("characters"),
                "steps": n("dm_steps"),
                "clues": n("clues"),
                "lines": n("dm_lines"),
                "assets": n("assets_extra"),
                "role_scripts": n("role_scripts"),
                "conditions": n("conditions"),
            }