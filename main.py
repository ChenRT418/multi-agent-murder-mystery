"""控制台入口 + 可复用的对局服务层。

分层：
    llm.py        —— 只负责调模型
    agents.py     —— Agent 行为
    memory_store  —— 世界状态（可 to_dict/from_dict）
    main.py       —— Game：编排 + 消息出口 + 结构化动作入口

Web 化只需要这两样（真人动作入口已随网站清理删除，自动对局直接调方法）：
    game = Game(ws, out=sink)                 # sink 收结构化消息
    game.save() / Game.load()
"""
import asyncio
import json
import os
import random
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional

import llm
import media_store
import referee_brain as rb
import script_check
from agents import CharacterAgent, DMAgent, JudgeAgent
from memory_store import WorldState

BASE_DIR = Path(__file__).resolve().parent
SAVE_DIR = BASE_DIR / "saves"

# Windows 控制台默认 cp936，print 里的 ✅🕸️ 会直接抛 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        if (_stream.encoding or "").lower().replace("-", "") != "utf8":
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HELP = """指令：
  bag                      查看背包
  next                     推进阶段
  state                    查看局面
  trace                    看最近几次 AI 发言的完整链路
  cost                     看本局 token 消耗
  save [路径]              存档（默认 saves/quicksave.json）
  load <路径>              读档
  models / ping            模型自检
  quit                     退出

角色 id：{ids}"""


class Game:
    """一局对局。所有输出走 self.out()，默认打印，Web 端换成推送。"""

    def __init__(self, ws: WorldState, out: Optional[Callable[[Dict], None]] = None,
                 player_name: str = "玩家"):
        self.ws = ws
        self.dm = DMAgent(ws)
        self.judge = JudgeAgent()
        self.agents: Dict[str, CharacterAgent] = {}
        self.killer_id = ws.killer_id()
        self.reacted_clues: set = set()
        self._sink = out
        # 玩家表：player_id -> 显示名（未认领角色时用）
        self.players: Dict[str, str] = {"player": player_name}
        # 认领表：player_id -> character_id。被认领的角色不再由 AI 扮演
        self.assign: Dict[str, str] = {}
        self._rr = -1
        # 结构化消息流：Web 端可以直接按 seq 增量推，不用解析文本
        self.log: List[Dict] = []

    # ---------- 消息出口 ----------
    def out(self, text: str, kind: str = "info", to: str = "all", **data) -> None:
        """to="all" 广播；to=player_id 只推该玩家。"""
        data["to"] = to
        rec = {"seq": len(self.log), "kind": kind, "text": text, "data": data}
        self.log.append(rec)
        if self._sink:
            self._sink(rec)
        else:
            print(text)

    def _can_see(self, rec: Dict, player: str) -> bool:
        """一条记录能不能推给 pid=player 的连接。

        to="all" 广播；to=player 本人直达。私聊（kind="whisper"，
        to/frm 装的是角色 id，不是 pid）单独算：观战者（没认领任何角色，
        role_of 为 None）能看到全部私聊；坐席玩家只能看到自己参与的
        pair（to 或 frm 是自己的角色）。其余私密记录一律不推。
        """
        to = rec["data"].get("to")
        if to in ("all", player):
            return True
        if rec.get("kind") != "whisper":
            return False
        role = self.role_of(player)
        if role is None:
            return True          # 观战者：全部私聊可见
        return to == role or rec["data"].get("frm") == role

    def drain(self, since: int = 0, player: Optional[str] = None) -> List[Dict]:
        """取增量。给了 player 就过滤掉不属于他的私密消息
        （观战者照 _can_see 拿到全部私聊，坐席玩家只拿自己参与的）。"""
        msgs = self.log[since:]
        if player is None:
            return msgs
        return [m for m in msgs if self._can_see(m, player)]

    # ---------- 裁判门禁 ----------
    def _referee_gate(self, actor: str, channel: str, text: str,
                      target: str = "") -> tuple:
        """所有玩家文本先过裁判：直连裁判 / 提示词注入 / 场外信息一律拦。

        私聊也走这里，但裁判只记录内容用于查串供，不干涉正常私聊。
        """
        v = rb.adjudicate(rb.event(
            actor, channel, text, target=target,
            phase=self.ws.phase, round=self.ws.round,
            actor_role=self.role_of(actor) or "player"))
        if v["verdict"] in ("deny", "refuse", "redact"):
            return False, v["message"] or rb.CONTACT_REFUSAL
        return True, ""

    def _referee_block(self, actor: str, message: str) -> None:
        self.out(message, "error", to=actor, referee=True)

    # ---------- 基础 ----------
    def agent(self, cid: str) -> CharacterAgent:
        if cid not in self.agents:
            self.agents[cid] = CharacterAgent(cid, self.ws)
        return self.agents[cid]

    def _ids(self) -> str:
        return "、".join(f"{cid}={c['name']}" for cid, c in self.ws.agents.items())

    @property
    def ai_roles(self) -> List[str]:
        """还没被真人认领的角色，由 AI 扮演。"""
        taken = set(self.assign.values())
        return [cid for cid in self.ws.agents if cid not in taken]

    def role_of(self, actor: str) -> Optional[str]:
        return self.assign.get(actor)

    def player_of(self, role: str) -> Optional[str]:
        for pid, r in self.assign.items():
            if r == role:
                return pid
        return None

    def claim(self, actor: str, role: str) -> tuple:
        """认领角色。凶手不开放给玩家，返回 (ok, 原因)。"""
        if role not in self.ws.agents:
            return False, f"没有角色 {role}"
        if role in self.assign.values():
            return False, f"{role} 已被别人认领"
        if self.ws.is_killer(role):
            return False, "这个角色不能由玩家扮演"
        self.assign[actor] = role
        self.agents.pop(role, None)   # 后续不再由 AI 接管
        # 剧本预分配给这个角色的线索，跟着座位一起交给真人
        role_bag = self.ws.bags.pop(role, [])
        if role_bag:
            mine = self.ws.bag_of(actor)
            for cid in role_bag:
                if cid not in mine:
                    mine.append(cid)
                self.ws.clue_holds.setdefault(
                    cid, {"owner": actor, "round": self.ws.round})
        return True, "ok"


    def clue_card(self, cid: str) -> Dict:
        """线索卡片：把 media id 换成前端可直接渲染的 URL。"""
        card = self.ws.clue_card(cid)
        card["media"] = media_store.resolve(card["media"])
        return card

    def _owner_name(self, owner: str) -> str:
        if owner in self.ws.agents:
            return self.ws.agents[owner].get("name", owner)
        return self.players.get(owner, owner)

    def dm_dispatch(self) -> int:
        """DM 按剧本计划发线索：到点就发，公池或私下递。"""
        if not self.ws.rules.get("dm_release", True):
            return 0
        sent = 0
        for cid in self.ws.due_clues():
            d = self.ws.clues[cid].get("dm") or {}
            target = d.get("to") or "all"
            if target == "random" and self.ws.agents:
                # 转人卡等：随机发给一名角色（阵营转换卡应私下发放，不进公池）
                target = random.choice(list(self.ws.agents))
            if target in ("all", "*"):
                if not self.ws.release_clue(cid, "all"):
                    continue
                self.out(self.dm.announce_clue(cid), "clue",
                         clue_id=cid, public=True, dm=True, clue=self.clue_card(cid))
            else:
                owner = self.player_of(target) or target
                if not self.ws.release_clue(cid, owner):
                    continue
                # 真人拿着就只发给他；AI 拿着就广播，观众才看得见发生了什么
                to_private = owner in self.assign
                to = owner if to_private else "all"
                name = self._owner_name(owner)
                self.out(self.dm.hand_clue(cid, name, self_view=to_private), "clue",
                         to=to, clue_id=cid, private=True, dm=True,
                         private_to=None if to_private else target,
                         clue=self.clue_card(cid))
            sent += 1
        return sent

    def enforce_clues(self) -> int:
        """裁判执行公开规则：到期或超量的线索强制进公池。"""
        forced = self.judge.enforce_clues(self.ws)
        for it in forced:
            who = self._owner_name(it["owner"])
            self.out(f"⚖️【裁判】{who} 手上的「{it['name']}」{it['reason']}，已强制公示。",
                     "clue", public=True, clue_id=it["cid"], forced=True,
                     clue=self.clue_card(it["cid"]))
        return len(forced)

    def push_acts(self, to: str = "all") -> None:
        """任何动作后都可能触发分幕解锁；一条片段一条消息，前端好做卡片。"""
        for act in self.dm.flush_acts():
            title = act.get("title") or act.get("act_id") or "剧本片段"
            self.out((act.get("text") or "").strip(), "act", to=to,
                     title=title, act_id=act.get("act_id"))

    # ---------- 阶段流转 ----------
    def goto_next(self, actor: str = "player") -> None:
        chk = self.judge.check("next", self.ws)
        if not chk.allowed:
            self.out(f"⛔ {chk.reason}", "error", to=actor)
            return

        prev = self.ws.phase
        phase = self.ws.next_phase()
        self.out(f"✅ 阶段：{phase}（第 {self.ws.round} 轮）", "system",
                 phase=phase, round=self.ws.round)

        line = self.dm.phase_line()
        if line:
            self.out(line, "dm")
        if phase == "public_chat" and self.ws.round >= self.ws.recommended_rounds():
            # 引擎层通用提醒：终轮公聊就把进出路线对一遍（与 autoplay._enter 一致）
            # vote_hint 开关关了时 route_hint() 返回 ""，不发。
            _hint = self.dm.route_hint()
            if _hint:
                self.out(_hint, "dm")
        self.enforce_clues()
        self.dm_dispatch()
        self.push_acts()

        if phase == "vote" and prev != "vote":
            self.out(f"\n🗳️ 投票阶段：vote <角色id>　候选：{self._ids()}", "system")
            _hint = self.dm.vote_hint()
            if _hint:
                self.out(_hint, "dm")
        if phase == "end":
            self.out(self.dm.recap(), "ending",
                     ending_key=(self.ws.result or {}).get("ending_key"))

    # ---------- 动作 ----------



    def do_request_clue(self, text: str, actor: str = "player") -> None:
        """玩家回合内找 DM 要线索。次数与阶段由裁判卡。"""
        ok, why = self._referee_gate(actor, "action", text)
        if not ok:
            self._referee_block(actor, why)
            return
        chk = self.judge.check("request_clue", self.ws, actor=actor, content=text)
        if not chk.allowed:
            self.out(f"⛔ {chk.reason}", "error", to=actor)
            return
        is_ai = actor in self.ws.agents
        vis_to = actor if self.role_of(actor) else "all"
        self.out("  …你向 DM 打听线索", "thinking", to=actor)
        cid, payload = self.ws.request_clue(actor, text)
        if not cid:
            reason = ("本轮索要次数已用完" if payload == "quota"
                      else "DM 手里没有更多能给你的线索了")
            self.out(f"🎩【DM】{reason}", "dm", to=vis_to)
            return
        self.out(self.dm.hand_clue(cid, self._owner_name(actor), self_view=not is_ai),
                 "clue", to=vis_to, clue_id=cid, private=True, dm=True, holder=actor,
                 private_to=None if vis_to != "all" else actor,
                 clue=self.clue_card(cid))
        if vis_to != "all":
            self.out("   （这条只有你看到；公开请点背包里的线索）", "system", to=vis_to)
        self.push_acts()





    def show_state(self, actor: str = "player") -> None:
        ws = self.ws
        lines = [
            f"阶段 {ws.phase} | 轮次 {ws.round}",
            f"背包（私有）：{ws.bag_lines(actor) or '空'}",
            f"公池（已公示）：{ws.public_clue_lines() or '无'}",
            f"已下发剧本：{ws.player_unlocked_acts or '无'}",
            "规则：每轮可向 DM 要 "
            f"{ws.rules.get('requests_per_round')} 次线索 | 最多私藏 "
            f"{ws.rules.get('max_private_clues')} 条 | 必须公开的线索最多压 "
            f"{ws.rules.get('hide_rounds')} 轮",
            f"DM 待发：{len(ws.due_clues())} 条",
        ]
        vis_nodes, vis_edges = ws.graph_view(actor)
        lines.append(f"图谱：{len(ws.graph_nodes)} 节点 / {len(ws.graph_edges)} 边"
                     f"（你可见 {len(vis_nodes)} / {len(vis_edges)}）")
        lines.append(f"公聊：{len(ws.global_chat_history)} 条 | 投票：{ws.votes or '未投'}")
        if ws.asks:
            board = "、".join(f"{ws.agents[k]['name']}×{v}" for k, v in ws.pressure_board().items())
            lines.append(f"被质询：{board}")
        self.out("\n".join(lines), "state", to=actor)

    def show_trace(self, n: int = 3, actor: str = "player") -> None:
        traces = []
        for a in self.agents.values():
            traces.extend(a.trace_log[-n:])
        if not traces:
            self.out("还没有 AI 发言记录", "state", to=actor)
            return
        for i, t in enumerate(traces, 1):
            block = [f"--- #{i} {t.get('agent')} @ {t.get('phase')} ---",
                     f"  初稿：{t.get('draft')}",
                     f"  破绽分：{t.get('score')}　建议：{t.get('suggestion')}",
                     f"  校验：{t.get('validated') or t.get('rejected')}"]
            if t.get("fallback"):
                block.append("  已走兜底台词")
            if t.get("final") and t.get("final") != t.get("draft"):
                block.append(f"  终稿：{t.get('final')}")
            self.out("\n".join(block), "trace", to=actor)

    # ---------- 结构化动作（Web 入口） ----------
    def save(self, path: Optional[str] = None, extra: Optional[Dict] = None) -> Path:
        """原子保存：先写同目录临时文件再 os.replace，崩在写一半时旧文件还在。

        payload 顶层：world / session / log（消息流，恢复后 hello 的 history
        就是它，seq=len(log) 自然续上）；extra 是调用方给的顶层字段
        （Room.snapshot 传 room/auto），原样并进 payload。
        """
        p = Path(path) if path else (SAVE_DIR / "quicksave.json")
        if not p.is_absolute():
            p = BASE_DIR / p
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "world": self.ws.to_dict(),
            "session": {
                "players": self.players,
                "assign": self.assign,
                "reacted_clues": sorted(self.reacted_clues),
                "lines": {cid: a.lines_by_channel for cid, a in self.agents.items()},
            },
            "log": [dict(r) for r in self.log],
        }
        if extra:
            payload.update(dict(extra))
        tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            raise
        return p

    @classmethod
    def load(cls, path, out: Optional[Callable[[Dict], None]] = None) -> "Game":
        p = Path(path) if path else (SAVE_DIR / "quicksave.json")
        if not p.is_absolute():
            p = BASE_DIR / p
        payload = json.loads(p.read_text(encoding="utf-8"))
        ws = WorldState.from_dict(payload["world"])
        game = cls(ws, out=out)
        sess = payload.get("session") or {}
        game.players.update(sess.get("players") or {})
        game.assign = dict(sess.get("assign") or {})
        for role in game.assign.values():
            game.agents.pop(role, None)
        game.reacted_clues = set(sess.get("reacted_clues") or [])
        for cid, lines in (sess.get("lines") or {}).items():
            if cid in ws.agents:
                game.agent(cid).lines_by_channel = {k: list(v) for k, v in lines.items()}
        # 消息流：恢复后 drain(0) 就是快照时的 history；新记录 seq=len(log) 续上。
        # 不认识的顶层键（如 room/auto）直接忽略。
        log = payload.get("log")
        game.log = [dict(r) for r in log] if isinstance(log, list) else []
        return game

    # ---------- 控制台指令 ----------
    async def handle(self, cmd: str, arg: str, actor: str = "player") -> bool:
        """返回 False 表示退出对局。"""
        if cmd == "quit":
            return False

        if cmd in ("help", "?"):
            self.out(HELP.format(ids=self._ids()), "state", to=actor)
        elif cmd == "next":
            self.goto_next(actor)
        elif cmd == "state":
            self.show_state(actor)
        elif cmd == "trace":
            self.show_trace(actor=actor)
        elif cmd == "bag":
            self.out("🎒 背包：" + ("\n  ".join(self.ws.bag_lines(actor)) or "空"),
                     "state", to=actor)
        elif cmd == "cost":
            text = "💰 " + llm.usage_summary()
            bs = llm.budget_status()
            if bs:
                text += "\n" + bs
            self.out(text, "state", to=actor)
        elif cmd == "models":
            await llm.print_models()
        elif cmd == "ping":
            await llm.ping_models()
        elif cmd == "save":
            try:
                p = self.save(arg or None)
                self.out(f"💾 已存档：{p}", "system", to=actor)
            except Exception as e:
                self.out(f"❌ 存档失败：{type(e).__name__}: {e}", "error", to=actor)
        else:
            self.out("❌ 未知指令，输入 help 查看", "error", to=actor)
        return True


def new_game(script_path: Optional[Path] = None,
             out: Optional[Callable[[Dict], None]] = None,
             player_name: str = "玩家") -> Game:
    ws = WorldState()
    ws.load_yaml_script(script_path or (BASE_DIR / "sample_script.yaml"))
    return Game(ws, out=out, player_name=player_name)


def new_game_from_db(db, script_id: str,
                     out: Optional[Callable[[Dict], None]] = None,
                     player_name: str = "玩家") -> Game:
    """用流程数据库里已确认的剧本建一局（由裁判编排驱动）。"""
    import referee_director
    ws = WorldState()
    report = referee_director.load_worldstate(db, script_id, ws)
    if not report.get("ok"):
        raise ValueError(report.get("reason") or "数据库剧本加载失败")
    game = Game(ws, out=out, player_name=player_name)
    game.db_script_id = script_id      # 供 Room 创建裁判编排器
    return game


async def console_loop(script_path: Optional[Path] = None) -> None:
    game = new_game(script_path)
    ws = game.ws
    if not ws.killer_id():
        print("❌ 剧本里没有 identity=ai_killer 的角色")
        return

    print("\n===== 剧本杀多 Agent 控制台 =====")
    print(HELP.format(ids=game._ids()))
    print(f"AI 凶手：{ws.agents[game.killer_id]['name']}（{game.killer_id}）\n")

    opening = game.dm.phase_narration()
    if opening:
        print(opening)

    while True:
        try:
            raw = (await asyncio.to_thread(input, "\n> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n👋 退出")
            break
        if not raw:
            continue
        parts = raw.split(maxsplit=1)
        cmd, arg = parts[0], (parts[1] if len(parts) > 1 else "")

        if cmd == "load":
            try:
                game = Game.load(arg or None)
                print(f"✅ 已读档：{arg or 'saves/quicksave.json'}")
                print(f"   阶段 {game.ws.phase} | 轮次 {game.ws.round} | "
                      f"凶手 {game.ws.killer_id()}")
            except Exception as e:
                print(f"❌ 读档失败：{type(e).__name__}: {e}")
            continue

        try:
            keep = await game.handle(cmd, arg)
        except Exception as e:
            print(f"⚠️ 本次动作失败，对局继续：{type(e).__name__}: {e}")
            keep = True
        if not keep:
            break


if __name__ == "__main__":
    args = list(sys.argv[1:])
    if "--check" in args:
        idx = args.index("--check")
        target = args[idx + 1] if len(args) > idx + 1 else "sample_script.yaml"
        sys.exit(0 if script_check.report(target) else 1)
    if not llm.check_key():
        sys.exit(1)
    script = Path(args[0]) if args and not args[0].startswith("-") else None
    asyncio.run(console_loop(script))
