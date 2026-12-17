"""FastAPI 服务：房间管理 + WebSocket 推送。

这一层只做 IO 与路由，对局逻辑全在 main.Game 里，不重复实现。

启动：
    python -m uvicorn server:app --port 8001
浏览器打开 http://127.0.0.1:8001 有自带的测试页。
"""
import asyncio
import base64
import copy
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import unquote_to_bytes

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import yaml
import card_split
import doc_clue_split
import clocktower
import werewolf
import zhajinhua
import paodekuai
import doudizhu
import texas
import mahjong
import card_combos
import llm
import media_store
import referee_brain as rb
import pixel_art
import script_check
import script_db
import referee_director
import role_script_ocr
import manual_compiler
import model_settings
import modules
import providers
import scorer
from autoplay import AutoPlay
from main import BASE_DIR, Game, new_game, new_game_from_db

app = FastAPI(title="剧本杀多 Agent", version="0.1")

WEB_DIR = BASE_DIR / "web"
AVATAR_DIR = WEB_DIR / "avatars"
ROOMS: Dict[str, "Room"] = {}
MAX_ROOMS = 20


def clue_payload(ws, cid: str) -> Dict:
    """线索卡片：media id -> 前端 URL。"""
    card = ws.clue_card(cid)
    card["media"] = media_store.resolve(card["media"])
    return card


class AutoIn(BaseModel):
    # 0 = 按剧本自动推导（线索最大轮 / meta.rounds）；正数 = 手动指定
    rounds: int = Field(0, ge=0, le=30, description="推进几轮后投票；0=按剧本轮数")
    delay: float = Field(0.4, ge=0, le=5, description="每步间隔秒数，方便观战")
    # 每轮互动密度：公聊轮数 / 每人搜证次数 / 私聊时长（秒） / 质询次数
    chat_rounds: int = Field(2, ge=1, le=6, description="每轮公聊让所有角色依次说几遍")
    search_times: int = Field(3, ge=1, le=8, description="每人每轮搜证次数")
    private_time_limit: int = Field(120, ge=0, le=3600,
                                    description="每轮私聊时长秒数；0=跳过私聊")
    ask_times: int = Field(2, ge=1, le=6, description="每轮质询次数")
    round_time_limit: int = Field(180, ge=0, le=3600,
                                  description="每轮对话时间上限秒数；0=不限时")


class CreateRoomIn(BaseModel):
    script: str = Field("sample_script.yaml", description="剧本文件名（相对项目根目录）")
    script_id: Optional[str] = Field(None, max_length=64,
                                     description="改用流程数据库剧本时给这个，优先于 script")
    player_name: str = Field("玩家", max_length=20)
    # 角色23杀：game_type="werewolf" 时按 werewolf_config 生成剧本（不走 script/script_id）
    # 血染钟楼：game_type="clocktower" 时按 clocktower_config 生成剧本（同上）
    game_type: str = Field("murder", description="murder=剧本杀，werewolf=角色23杀，clocktower=血染钟楼，zhajinhua=炸金花，paodekuai=跑得快，doudizhu=斗地主，texas=德州扑克，mahjong=麻将")
    werewolf_config: Optional[Dict] = Field(
        None, description="角色23杀配置 {players, wolves, seer, witch, hunter}")
    clocktower_config: Optional[Dict] = Field(
        None, description="血染钟楼配置 {players}，剧本固定 Trouble Brewing")
    zhajinhua_config: Optional[Dict] = Field(
        None, description="炸金花配置 {players, hands, seat_models?}")
    paodekuai_config: Optional[Dict] = Field(
        None, description="跑得快配置 {hands, seat_models?}（固定 3 人）")
    doudizhu_config: Optional[Dict] = Field(
        None, description="斗地主配置 {hands, seat_models?}（固定 3 人）")
    texas_config: Optional[Dict] = Field(
        None, description="德州配置 {players, hands, small_blind, start_chips, betting, seat_models?}")
    mahjong_config: Optional[Dict] = Field(
        None, description="麻将配置 {hands, dingque, cap_fan, mode, seat_models?}（固定 4 人）")


class Room:
    """一个房间 = 一个 Game + 若干 WebSocket 连接。

    Game 的 out 回调是同步的，这里转成异步队列，由 _pump 广播，
    避免在 LLM 调用栈里直接 await 网络写。
    """

    def __init__(self, rid: str, script_path: Optional[Path], player_name: str,
                 script_id: Optional[str] = None,
                 werewolf_config: Optional[Dict] = None,
                 clocktower_config: Optional[Dict] = None):
        self.id = rid
        self.token = secrets.token_urlsafe(18)
        self.script_path = script_path
        self.script_id = script_id
        self.werewolf_config = dict(werewolf_config or {})
        self.clocktower_config = dict(clocktower_config or {})
        self.created = time.time()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        if script_id:
            # 数据库剧本：由裁判编排驱动
            self.game = new_game_from_db(DIRECTOR_DB, script_id,
                                         out=self._enqueue, player_name=player_name)
            stem = script_id
            # 模块设置：进房即解析，规则类立刻生效（轮数/行动力）
            self.settings = modules.settings(DIRECTOR_DB, script_id,
                                             self.game.ws.script_meta)
            modules.apply_to_ws(self.game.ws, self.settings)
            # 模型/预算配置是进程级全局（llm.CONFIG / llm.BUDGET），多房间共用是
            # 已知限制，与 USAGE 全局同理，ROADMAP 里已有记录。
            llm.configure_from_settings(self.settings)
            _budget = int(self.settings.get("token_budget") or 0)
            if _budget > 0:
                llm.set_token_budget(
                    _budget, self.settings.get("downgrade_on_exceed", True))
        else:
            self.game = new_game(script_path, out=self._enqueue, player_name=player_name)
            stem = script_path.stem if script_path else "script"
            self.settings = {}
        if self.werewolf_config:
            # 角色23杀配置进 WorldState（夜晚按它认身份；随快照持久化）
            self.game.ws.wolf_config = dict(self.werewolf_config)
        if self.clocktower_config:
            # 血染钟楼配置进 WorldState（Grimoire 角色表 + 账本；随快照持久化）
            self.game.ws.ct_config = dict(self.clocktower_config)
            self.game.ws.ct_demon = ((self.clocktower_config.get("grimoire") or {})
                                     .get("demon") or "imp")
        self.mode = (self.game.ws.script_meta.get("mode") or "pvp").lower()
        self.avatar_stem = stem
        ensure_avatars(stem, self.game.ws)
        self.auto: Optional[AutoPlay] = None
        self.auto_task: Optional[asyncio.Task] = None
        # 模型快照：建房时把当时的 agent 模型/参数配置记下来，局内只读；
        # 改设置只对新开的局生效（见 /api/model-settings 的 409 守卫）。
        self.model_snapshot = llm.snapshot_agent_config()
        # 本局模型用量（calls/tokens，按模型分），对局结束时固化，供 meta() 展示
        self._model_usage: Dict = {}
        # start_auto 时记下的自动对局参数（快照里要带上，供启动恢复续跑用；
        # 不依赖 self.auto，_run_auto 的 finally 会把它置 None）
        self._auto_params: Dict = {}
        # 续跑代次：每次 start_auto(resume=True) +1，供 meta()/截图器识别
        # “重放的阶段”；Room.restore 时归零（每轮服务器启动重新计）。
        self.resume_count = 0
        self._pump_task = asyncio.create_task(self._pump())
        opening = self.game.dm.phase_line()
        if opening:
            self.game.out(opening, "dm")
        self.game.push_acts()

    # ---------- 消息 ----------
    def _enqueue(self, rec: Dict) -> None:
        self.queue.put_nowait(rec)

    def _visible(self, rec: Dict, player: str) -> bool:
        # 私聊按 Game._can_see 算：观战者看全部，坐席玩家只看自己参与的 pair；
        # 其余记录 to="all" 或 to=本人才能推。
        return self.game._can_see(rec, player)

    async def _pump(self) -> None:
        while True:
            rec = await self.queue.get()
            dead = []
            for pid, ws in list(self.conns.items()):
                if not self._visible(rec, pid):
                    continue
                try:
                    await ws.send_json({"type": "message", **rec})
                except Exception:
                    dead.append(pid)
            for pid in dead:
                self.conns.pop(pid, None)

    async def broadcast_all(self, text: str, kind: str = "system") -> None:
        self.game.out(text, kind)

    async def handle(self, payload: Dict, player: str) -> Dict:
        """处理一条客户端消息，返回 ack/error。"""
        t = payload.get("type")
        if t == "next":
            async with self.lock:
                self.game.goto_next(player)
            return {"type": "ack", "ok": True}
        if t in ("state", "trace", "cost"):
            async with self.lock:
                await self.game.handle(t, "", player)
            return {"type": "ack", "ok": True}
        return {"type": "error", "message": f"未知消息类型 {t}"}

    # ---------- 自动快照 ----------
    def snapshot(self) -> Path:
        """把本房间落盘到 saves/{rid}.json（原子写，见 Game.save）。

        extra 顶层字段：room（恢复房间身份用：token / script_id /
        script_path / created）和 auto（启动恢复续跑用的对局参数）。
        只在自动对局的阶段边界由 AutoPlay._snapshot() 调；失败会抛给
        调用方（_snapshot 只打印警告，不会把对局搞崩）。
        """
        return self.game.save(
            f"saves/{self.id}.json",
            extra={
                "room": {
                    "token": self.token,
                    "script_id": self.script_id,
                    "script_path": str(self.script_path) if self.script_path else None,
                    "created": self.created,
                },
                "auto": dict(getattr(self, "_auto_params", {}) or {}),
                "model_snapshot": getattr(self, "model_snapshot", None),
            })

    # ---------- 自动对局 ----------
    def effective_rounds(self, rounds: int) -> int:
        """rounds<=0 时按剧本推导，否则用调用方指定值。"""
        script_rounds = self.game.ws.recommended_rounds()
        return script_rounds if rounds <= 0 else max(1, rounds)

    async def start_auto(self, rounds: int = 0, delay: float = 0.4,
                         chat_rounds: int = 2, search_times: int = 3,
                         private_time_limit: float = 120.0, ask_times: int = 2,
                         round_time_limit: float = 180.0,
                         resume: bool = False) -> bool:
        if self.auto_task and not self.auto_task.done():
            return False
        if resume:
            self.resume_count = getattr(self, "resume_count", 0) + 1

        # 模块配置：只在"请求没有显式覆盖"时生效。
        # 判定方式——请求值等于接口默认值，就视为调用方没指定（前端通常也只发默认值）。
        s = self.settings or {}

        def _mod(req, default, key):
            if key not in s:
                return req
            try:
                same = abs(float(req) - float(default)) < 1e-9
            except (TypeError, ValueError):
                same = req == default
            return s[key] if same else req

        rounds = _mod(rounds, 0, "rounds")
        chat_rounds = _mod(chat_rounds, 2, "chat_rounds")
        search_times = _mod(search_times, 3, "search_times")
        private_time_limit = _mod(private_time_limit, 120.0, "private_time_limit")
        ask_times = _mod(ask_times, 2, "ask_times")
        round_time_limit = _mod(round_time_limit, 180.0, "round_time_limit")

        effective = self.effective_rounds(rounds)
        actors = max(1, len(self.game.ws.agents))
        # 模型调用预算按"轮数 × 每轮调用量"放大，避免密度/轮数增加后过早收尾。
        # 每人每轮：公聊 think 1 + speak（作答+反思+校验≈3）= 每轮 4 次；
        # 公聊前结构化核对 2 次；投票提名 1 次 + 分摊表决约 1 次；质询 2 次；
        # 私聊每 20 秒约 5 次（选目标 1 + 回复作答/反思/校验 + 可能的重问），
        # 外加图谱/复盘。
        private_calls = int(max(0, private_time_limit) // 20) * 5 if private_time_limit > 0 else 0
        per_round = actors * (chat_rounds * 4 + 2 + 2) + ask_times * 2 + private_calls + 2
        if self.game.ws.is_werewolf():
            # 夜晚调用：角色23商量 + 定刀 + 预言家 + 角色22（结构化核对那 2 次不花了，抵一部分）
            per_round += 8
        if self.game.ws.is_clocktower():
            # 夜晚调用：毒药师 + 僧侣 + 间谍 + 角色21 + 信息角色 2~4 次 + 守鸦人/掘墓人
            # （结构化核对那 2 次不花了，抵一部分）；白天：杀手 + 提名 3 次 ×
            # （提名 1 + 辩护 1 + 表决 N）+ 幽灵票
            per_round += 60
        max_calls = max(1000, effective * per_round + 20)
        # 模块改完后新开的自动局也要生效：重新应用 token 预算
        _budget = int((self.settings or {}).get("token_budget") or 0)
        if _budget > 0:
            llm.set_token_budget(
                _budget, (self.settings or {}).get("downgrade_on_exceed", True))
        director = None
        if getattr(self, "script_id", None):
            director = referee_director.RefereeDirector(
                DIRECTOR_DB, self.script_id, room_id=self.id, game=self.game,
                settings=self.settings)
        self._auto_params = {
            "rounds": effective, "delay": delay,
            "chat_rounds": chat_rounds, "search_times": search_times,
            "private_time_limit": private_time_limit, "ask_times": ask_times,
            "round_time_limit": round_time_limit, "max_calls": max_calls,
        }
        # 角色23杀用独立的经验 key "werewolf"：经验沉淀不混进剧本杀。
        # 血染钟楼同理，用 "clocktower"。
        auto_script_id = self.script_id or (
            "clocktower" if self.game.ws.is_clocktower()
            else ("werewolf" if self.game.ws.is_werewolf() else None))
        self.auto = AutoPlay(self.game, rounds=effective, delay=delay,
                             chat_rounds=chat_rounds, search_times=search_times,
                             private_time_limit=private_time_limit, ask_times=ask_times,
                             round_time_limit=round_time_limit,
                             max_calls=max_calls, director=director,
                             script_id=auto_script_id, room_id=self.id,
                             on_snapshot=self.snapshot)
        self.auto_task = asyncio.create_task(self._run_auto(resume=resume))
        return True

    async def _run_auto(self, resume: bool = False) -> None:
        try:
            await self.auto.run(resume=resume)
        except Exception as e:
            self.game.out(f"⚠️ 自动对局中断：{type(e).__name__}: {e}", "error")
        finally:
            if self.auto is not None:
                try:
                    self._model_usage = copy.deepcopy(
                        getattr(self.auto, "_room_usage", {}) or {})
                except Exception:
                    pass
            self.auto = None
            await self._auto_score()

    async def _auto_score(self) -> None:
        """对局结束自动评分（默认规则版，零模型调用）。仅存库，不推给玩家。"""
        try:
            ws = self.game.ws
            if not (ws.result or {}).get("ending_key"):
                return
            s = self.settings or {}
            if not s.get("score_enabled", True):
                self.game.out("📋【裁判】评分模块已关闭，本局不生成评分", "system")
                return
            use_llm = bool(s.get("score_use_llm", False))
            report = await scorer.score_game(ws, ws.result, use_llm=use_llm)
            DIRECTOR_DB.save_scores(self.id, report["cards"],
                                    script_id=self.script_id,
                                    llm_used=report.get("llm_used", False))
            self.game.out("📋【裁判】本局评分已生成（仅主持人可见）", "system", scored=True)
        except Exception as e:
            self.game.out(f"⚠️ 评分失败：{type(e).__name__}: {e}", "warn")

    def auto_running(self) -> bool:
        return bool(self.auto_task and not self.auto_task.done())

    def auto_seat(self, player: str) -> Optional[str]:
        """给新玩家安排一个还没人演的 NPC 角色；没有就旁观。"""
        if self.mode == "auto":
            return None          # 自动对局里观众只坐板凳，不抢角色
        mine = self.game.role_of(player)
        if mine:
            return mine
        for cid in self.game.ai_roles:
            if self.game.ws.is_killer(cid):
                continue
            ok, _ = self.game.claim(player, cid)
            if ok:
                return cid
        return None

    @classmethod
    def restore(cls, rid: str, game: Game, token: str,
                script_path: Optional[Path], script_id: Optional[str],
                created: float,
                model_snapshot: Optional[Dict] = None) -> "Room":
        """从快照恢复房间：用 __new__ 绕开 __init__，手动填字段。

        绝不能走 __init__：它会新建 Game、发开场 phase_line、push_acts，
        恢复的房间开场会重发。恢复只做：接管已读档的 game、重算 settings
        （与 __init__ 同样的方式）、起 _pump、调 ensure_avatars。
        不发开场 phase_line，不 push_acts（快照的 log 里已经有了）。
        _pump 需要事件循环；同步测试上下文里没有 loop 时先记 None，
        不因此让恢复失败。
        """
        self = cls.__new__(cls)
        self.id = rid
        self.token = token
        self.script_path = script_path
        self.script_id = script_id
        self.created = created
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        self.game = game
        self._auto_params: Dict = {}
        self.resume_count = 0
        # 恢复的房间沿用建房时的模型快照（局内只读）；没有快照的旧存档
        # 用当前进程配置。apply 会改进程级全局，多房间恢复时最后一个
        # 胜出，与模块 settings 的已知限制一致。
        self.model_snapshot = model_snapshot or llm.snapshot_agent_config()
        self._model_usage: Dict = {}
        llm.apply_agent_snapshot(self.model_snapshot)
        if script_id:
            # 数据库剧本：与 __init__ 同样的 settings 重算（规则/预算是进程级
            # 全局：恢复多个房间时最后一个会覆盖前面的，已知限制，与现有
            # 行为一致，不修）。
            self.settings = modules.settings(DIRECTOR_DB, script_id,
                                             game.ws.script_meta)
            modules.apply_to_ws(game.ws, self.settings)
            llm.configure_from_settings(self.settings)
            _budget = int(self.settings.get("token_budget") or 0)
            if _budget > 0:
                llm.set_token_budget(
                    _budget, self.settings.get("downgrade_on_exceed", True))
            stem = script_id
        else:
            self.settings = {}
            stem = script_path.stem if script_path else "script"
        self.mode = (game.ws.script_meta.get("mode") or "pvp").lower()
        self.avatar_stem = stem
        ensure_avatars(stem, game.ws)
        self.auto: Optional[AutoPlay] = None
        self.auto_task: Optional[asyncio.Task] = None
        game._sink = self._enqueue
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        self._pump_task = loop.create_task(self._pump()) if loop is not None else None
        return self

    def _live_model_usage(self) -> Dict:
        """本局模型用量：进行中读 auto 的实时计数，打完读固化的 _model_usage。"""
        if self.auto is not None:
            try:
                return copy.deepcopy(getattr(self.auto, "_room_usage", {}) or {})
            except Exception:
                return {}
        return copy.deepcopy(getattr(self, "_model_usage", {}) or {})

    def meta(self) -> Dict:
        """只给前端看该看的：不含凶手、不含未公示线索名。"""
        ws = self.game.ws
        return {
            "room": self.id,
            "script": (self.script_path.name if self.script_path
                       else f"db:{self.script_id}"),
            "phase": ws.phase,
            "round": ws.round,
            "seq": len(self.game.log),
            "characters": {cid: c["name"] for cid, c in ws.agents.items()},
            "avatars": {cid: f"/assets/avatars/{self.avatar_stem}__{cid}.png"
                        for cid in ws.agents},
            "public_clues": [ws.clues[cid]["name"] for cid in ws.public_clues if cid in ws.clues],
            "public_clue_items": [
                clue_payload(ws, cid) for cid in ws.public_clues if cid in ws.clues
            ],
            "rules": ws.rules,
            "modules": {k: v for k, v in (self.settings or {}).items()
                        if k != "modules"},
            "dm_pending": len(ws.due_clues()),
            "online": list(self.conns),
            # 座位表：角色 -> 玩家；没被认领的角色由 AI 扮演
            "seats": {role: pid for pid, role in self.game.assign.items()},
            "ai_roles": self.game.ai_roles,
            "mode": self.mode,
            "script_rounds": ws.recommended_rounds(),
            "auto_running": self.auto_running(),
            "resume_count": getattr(self, "resume_count", 0),
            "model_snapshot": getattr(self, "model_snapshot", None),
            "model_usage": self._live_model_usage(),
            "game_type": (self.game.ws.script_meta or {}).get("game_type") or "murder",
            "werewolf_config": (getattr(self, "werewolf_config", None)
                                or (self.game.ws.wolf_config or {})),
        }

    async def reload_clients(self) -> None:
        """读档后 seq 归零，必须让客户端重置，否则新消息会被当成旧消息丢掉。"""
        for pid, ws in list(self.conns.items()):
            try:
                await ws.send_json({
                    "type": "reset",
                    "seq": len(self.game.log),
                    "history": self.game.drain(0, pid),
                    "meta": self.meta(),
                })
            except Exception:
                self.conns.pop(pid, None)


# ============================================================
# 炸金花房间（独立于剧本杀 Game 引擎，规则在 zhajinhua.py）
# ============================================================

class _ZjWS:
    """给炸金花房间套的最小 WorldState 门面：只喂 ws  plumbing 用到的字段
    （agents/phase/round/script_meta/rules），不参与任何剧本杀逻辑。"""

    def __init__(self, names):
        self.agents = {f"p{i + 1}": {"name": nm} for i, nm in enumerate(names)}
        self.phase = "zhajinhua"
        self.round = 1
        self.script_meta = {"game_type": "zhajinhua", "mode": "auto"}
        self.rules = {}


class _ZjGame:
    """最小 Game 门面：log/out/drain/role_of，消息一律全员可见（旁观上帝视角）。"""

    def __init__(self, room, names):
        self.ws = _ZjWS(names)
        self.log: List[Dict] = []
        self.assign: Dict = {}
        self.ai_roles = list(self.ws.agents)
        self._room = room

    def out(self, text: str, kind: str = "info", to: str = "all", **data) -> None:
        data["to"] = to
        rec = {"seq": len(self.log), "kind": kind, "text": text, "data": data}
        self.log.append(rec)
        self._room._enqueue(rec)

    def _can_see(self, rec: Dict, player: str) -> bool:
        return True

    def drain(self, since: int = 0, player: Optional[str] = None) -> List[Dict]:
        return self.log[since:]

    def role_of(self, player: str):
        return None


class ZhajinhuaRoom:
    """炸金花房间：一个系列（多局）+ 跨局筹码账，AI 全座位自动对局。

    与 Room 的接口面对齐（meta/handle/start_auto/auto_running/auto_seat/
    broadcast_all/conns/token），ws plumbing 可直接复用；不支持存档/读档
    （v1：系列在内存里跑完，事件全量落 zhajinhua_rooms/{rid}.jsonl）。
    """

    def __init__(self, rid: str, cfg: Dict, player_name: str):
        self.id = rid
        self.token = secrets.token_urlsafe(18)
        self.script_path = None
        self.script_id = None
        self.werewolf_config: Dict = {}
        self.clocktower_config: Dict = {}
        self.zhajinhua_config = dict(cfg)
        self.paodekuai_config: Dict = {}
        self.doudizhu_config: Dict = {}
        self.texas_config: Dict = {}
        self.mahjong_config: Dict = {}
        self.created = time.time()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        self.mode = "auto"
        self.settings: Dict = {}
        n = cfg["players"]
        self.names = zhajinhua.NAMES[:n]
        self.game = _ZjGame(self, self.names)
        self.model_snapshot = llm.snapshot_agent_config()
        self._model_usage: Dict = {}
        self.auto = None
        self.auto_task: Optional[asyncio.Task] = None
        self._auto_params: Dict = {}
        self.resume_count = 0
        self.result: Optional[Dict] = None
        # 牌桌展示状态（由事件流维护，前端 meta.zhajinhua 直接读）
        self.state: Dict = {
            "status": "waiting", "hand_no": 0,
            "total_hands": cfg["hands"], "pot": 0, "tier": 1, "round": 0,
            "current": None, "dealer": None,
            "seats": [{"name": nm, "cards": "", "hand_name": "",
                       "folded": False, "seen": False,
                       "chips": cfg.get("start_chips", zhajinhua.START_CHIPS),
                       "contributed": 0} for nm in self.names],
            "settlement": None,
        }
        self._reasons: Dict[int, str] = {}
        tdir = BASE_DIR / "zhajinhua_rooms"
        tdir.mkdir(parents=True, exist_ok=True)
        self._transcript_path = tdir / f"{rid}.jsonl"
        self._transcript = open(self._transcript_path, "a", encoding="utf-8")
        self._pump_task = asyncio.create_task(self._pump())
        self.game.out(f"🃏 炸金花系列已建房：{n} 人 × {cfg['hands']} 局，"
                      f"每人 {cfg.get('start_chips', zhajinhua.START_CHIPS)} 筹码。"
                      f"点「开始」自动对局。", "dm")

    # ---------- 消息 ----------
    def _enqueue(self, rec: Dict) -> None:
        self.queue.put_nowait(rec)

    async def _pump(self) -> None:
        while True:
            rec = await self.queue.get()
            dead = []
            for pid, ws in list(self.conns.items()):
                try:
                    await ws.send_json({"type": "message", **rec})
                except Exception:
                    dead.append(pid)
            for pid in dead:
                self.conns.pop(pid, None)

    async def broadcast_all(self, text: str, kind: str = "system") -> None:
        self.game.out(text, kind)

    def auto_seat(self, player: str):
        return None

    def auto_running(self) -> bool:
        return bool(self.auto_task and not self.auto_task.done())

    async def handle(self, payload: Dict, player: str) -> Dict:
        t = payload.get("type")
        if t == "state":
            st = self.state
            txt = (f"🃏 炸金花 第 {st['hand_no']}/{st['total_hands']} 局，"
                   f"底池 {st['pot']}，注档 {st['tier']}；" +
                   "，".join(f"{s['name']} {s['chips']}"
                             for s in st["seats"]))
            self.game.out(txt, "system")
            return {"type": "ack", "ok": True}
        if t == "next":
            return {"type": "ack", "ok": True}
        return {"type": "error", "message": f"未知消息类型 {t}"}

    # ---------- 事件流 → 日志/状态/转录 ----------
    def _on_event(self, ev: Dict) -> None:
        try:
            self._transcript.write(
                json.dumps(ev, ensure_ascii=False, default=str) + "\n")
            self._transcript.flush()
        except Exception:
            pass
        t = ev.get("type")
        st = self.state
        if t == "series_start":
            st["status"] = "running"
            self.game.out(f"🃏 炸金花系列开始：{ev['players']} 人，"
                          f"共 {ev['hands']} 局，每人 {ev['start_chips']} 筹码，"
                          f"输光自动补仓。", "dm")
        elif t == "hand_start":
            st["hand_no"] = ev["hand_no"]
            st["pot"] = ev["pot"]
            st["tier"] = 1
            st["round"] = 1
            st["dealer"] = ev["dealer"]
            st["current"] = (ev["dealer"] + 1) % len(st["seats"])
            for s, seat in enumerate(st["seats"]):
                seat["cards"] = ev["hands"][s]
                seat["hand_name"] = (ev.get("hand_names") or {}).get(s, "")
                seat["folded"] = False
                seat["seen"] = False
                seat["contributed"] = self.zhajinhua_config.get(
                    "ante", zhajinhua.ANTE)
                seat["chips"] -= seat["contributed"]
            self.game.ws.round = ev["hand_no"]
            self.game.out(ev["text"], "dm")
            self.game.out("发牌（上帝视角）：" + "；".join(
                f"{self.names[s]} {ev['hands'][s]}" for s in range(len(st["seats"]))),
                "system")
        elif t == "decision":
            if ev.get("reason"):
                self._reasons[ev["seat"]] = ev["reason"]
            if ev.get("fallback"):
                self.game.out(f"⚠️ {self.names[ev['seat']]} 模型输出非法，"
                              f"已按安全兜底行动（{ev.get('reason', '')}）", "warn")
        elif t == "action":
            seat = st["seats"][ev["seat"]]
            if ev["kind"] == "look":
                seat["seen"] = True
            if ev["kind"] == "fold":
                seat["folded"] = True
            if ev.get("paid"):
                seat["chips"] -= ev["paid"]
                seat["contributed"] += ev["paid"]
                st["pot"] += ev["paid"]
            if ev.get("loser") is not None:
                st["seats"][ev["loser"]]["folded"] = True
            if ev.get("tier"):
                st["tier"] = ev["tier"]
            if ev.get("pot_after") is not None:
                st["pot"] = ev["pot_after"]
            reason = self._reasons.pop(ev["seat"], "")
            txt = ev["text"] + (f"（{reason}）" if reason else "")
            self.game.out(txt, "speech", speaker=self.names[ev["seat"]])
            st["current"] = ev.get("current")
        elif t == "showdown":
            self.game.out(ev["text"], "dm")
        elif t == "rebuy":
            st["seats"][ev["seat"]]["chips"] = self.zhajinhua_config.get(
                "start_chips", zhajinhua.START_CHIPS)
            self.game.out(ev["text"], "system")
        elif t == "hand_end":
            st["pot"] = 0
            for s, seat in enumerate(st["seats"]):
                seat["chips"] = ev["chips_after"][s]
            self.game.out(ev["text"], "dm")
        elif t == "series_end":
            st["status"] = "done"
            st["settlement"] = ev["settlement"]
            self.game.ws.phase = "end"
            lines = ["🏁 炸金花系列结束，总账："]
            for r in ev["settlement"]:
                lines.append(
                    f"{r['name']}：筹码 {r['chips']}，净收益 {r['net']:+d}，"
                    f"赢 {r['hands_won']} 局，补仓 {r['rebuys']} 次")
            self.game.out("\n".join(lines), "dm")

    # ---------- 自动对局 ----------
    async def start_auto(self, delay: float = 0.4, **_kw) -> bool:
        if self.auto_running():
            return False
        if self.state["status"] == "done":
            return False
        self.auto = object()  # 占用标记（_live_usage_entries 只判 None）
        self.auto_task = asyncio.create_task(self._run(delay))
        return True

    async def _run(self, delay: float) -> None:
        counter: Dict[str, int] = {"calls": 0}
        self._usage_counter = counter
        try:
            with llm.room_usage(counter):
                decide = zhajinhua.make_llm_decider(
                    self.zhajinhua_config, self._on_event)
                self.result = await zhajinhua.play_series(
                    self.zhajinhua_config, decide, self._on_event,
                    delay=delay)
        except Exception as e:
            self.game.out(f"⚠️ 炸金花对局中断：{type(e).__name__}: {e}", "error")
            self.state["status"] = "done"
            self.game.ws.phase = "end"
        finally:
            try:
                self._model_usage = llm.normalize_usage(counter)
            except Exception:
                pass
            self.auto = None

    def _live_model_usage(self) -> Dict:
        if self.auto is not None and getattr(self, "_usage_counter", None):
            try:
                return llm.normalize_usage(self._usage_counter)
            except Exception:
                return {}
        return copy.deepcopy(self._model_usage or {})

    def meta(self) -> Dict:
        ws = self.game.ws
        return {
            "room": self.id,
            "script": "zhajinhua",
            "phase": ws.phase,
            "round": ws.round,
            "seq": len(self.game.log),
            "characters": {cid: c["name"] for cid, c in ws.agents.items()},
            "avatars": {},
            "public_clues": [],
            "public_clue_items": [],
            "rules": {},
            "modules": {},
            "dm_pending": 0,
            "online": list(self.conns),
            "seats": {},
            "ai_roles": self.game.ai_roles,
            "mode": self.mode,
            "script_rounds": self.zhajinhua_config["hands"],
            "auto_running": self.auto_running(),
            "resume_count": 0,
            "model_snapshot": self.model_snapshot,
            "model_usage": self._live_model_usage(),
            "game_type": "zhajinhua",
            "werewolf_config": {},
            "zhajinhua_config": self.zhajinhua_config,
            "zhajinhua": self.state,
        }


# ============================================================
# 跑得快房间（独立于剧本杀 Game 引擎，规则在 paodekuai.py）
# ============================================================

class _PdkWS:
    """给跑得快房间套的最小 WorldState 门面（同 _ZjWS，只喂 plumbing）。"""

    def __init__(self, names):
        self.agents = {f"p{i + 1}": {"name": nm} for i, nm in enumerate(names)}
        self.phase = "paodekuai"
        self.round = 1
        self.script_meta = {"game_type": "paodekuai", "mode": "auto"}
        self.rules = {}


class _PdkGame:
    """最小 Game 门面：log/out/drain/role_of，消息一律全员可见（旁观上帝视角）。"""

    def __init__(self, room, names):
        self.ws = _PdkWS(names)
        self.log: List[Dict] = []
        self.assign: Dict = {}
        self.ai_roles = list(self.ws.agents)
        self._room = room

    def out(self, text: str, kind: str = "info", to: str = "all", **data) -> None:
        data["to"] = to
        rec = {"seq": len(self.log), "kind": kind, "text": text, "data": data}
        self.log.append(rec)
        self._room._enqueue(rec)

    def _can_see(self, rec: Dict, player: str) -> bool:
        return True

    def drain(self, since: int = 0, player: Optional[str] = None) -> List[Dict]:
        return self.log[since:]

    def role_of(self, player: str):
        return None


class PaodekuaiRoom:
    """跑得快房间：一个系列（多局）+ 累计总分，AI 全座位自动对局。

    与 ZhajinhuaRoom 同一套接口面（meta/handle/start_auto/auto_running/
    conns/token），ws plumbing 直接复用；不支持存档/读档（系列在内存里
    跑完，事件全量落 paodekuai_rooms/{rid}.jsonl）。
    """

    def __init__(self, rid: str, cfg: Dict, player_name: str):
        self.id = rid
        self.token = secrets.token_urlsafe(18)
        self.script_path = None
        self.script_id = None
        self.werewolf_config: Dict = {}
        self.clocktower_config: Dict = {}
        self.zhajinhua_config: Dict = {}
        self.paodekuai_config = dict(cfg)
        self.doudizhu_config: Dict = {}
        self.texas_config: Dict = {}
        self.mahjong_config: Dict = {}
        self.created = time.time()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        self.mode = "auto"
        self.settings: Dict = {}
        self.names = paodekuai.NAMES[:]
        self.game = _PdkGame(self, self.names)
        self.model_snapshot = llm.snapshot_agent_config()
        self._model_usage: Dict = {}
        self.auto = None
        self.auto_task: Optional[asyncio.Task] = None
        self._auto_params: Dict = {}
        self.resume_count = 0
        self.result: Optional[Dict] = None
        # 牌桌展示状态（由事件流维护，前端 meta.paodekuai 直接读）
        self.state: Dict = {
            "status": "waiting", "hand_no": 0,
            "total_hands": cfg["hands"], "current": None,
            "last_play": "", "last_seat": None,
            "seats": [{"name": nm, "cards": "", "count": 0, "score": 0,
                       "report": False} for nm in self.names],
            "settlement": None,
        }
        self._reasons: Dict[int, str] = {}
        tdir = BASE_DIR / "paodekuai_rooms"
        tdir.mkdir(parents=True, exist_ok=True)
        self._transcript_path = tdir / f"{rid}.jsonl"
        self._transcript = open(self._transcript_path, "a", encoding="utf-8")
        self._pump_task = asyncio.create_task(self._pump())
        self.game.out(f"🏃 跑得快系列已建房：3 人 × {cfg['hands']} 局，"
                      f"48 张牌每人 16 张，持黑桃3 先出。点「开始」自动对局。",
                      "dm")

    # ---------- 消息 ----------
    def _enqueue(self, rec: Dict) -> None:
        self.queue.put_nowait(rec)

    async def _pump(self) -> None:
        while True:
            rec = await self.queue.get()
            dead = []
            for pid, ws in list(self.conns.items()):
                try:
                    await ws.send_json({"type": "message", **rec})
                except Exception:
                    dead.append(pid)
            for pid in dead:
                self.conns.pop(pid, None)

    async def broadcast_all(self, text: str, kind: str = "system") -> None:
        self.game.out(text, kind)

    def auto_seat(self, player: str):
        return None

    def auto_running(self) -> bool:
        return bool(self.auto_task and not self.auto_task.done())

    async def handle(self, payload: Dict, player: str) -> Dict:
        t = payload.get("type")
        if t == "state":
            st = self.state
            txt = (f"🏃 跑得快 第 {st['hand_no']}/{st['total_hands']} 局；" +
                   "，".join(f"{s['name']} 剩 {s['count']} 张 总分 {s['score']}"
                             for s in st["seats"]))
            self.game.out(txt, "system")
            return {"type": "ack", "ok": True}
        if t == "next":
            return {"type": "ack", "ok": True}
        return {"type": "error", "message": f"未知消息类型 {t}"}

    # ---------- 事件流 → 日志/状态/转录 ----------
    def _on_event(self, ev: Dict) -> None:
        try:
            self._transcript.write(
                json.dumps(ev, ensure_ascii=False, default=str) + "\n")
            self._transcript.flush()
        except Exception:
            pass
        t = ev.get("type")
        st = self.state
        if t == "series_start":
            st["status"] = "running"
            self.game.out(f"🏃 跑得快系列开始：3 人，共 {ev['hands']} 局，"
                          f"先出完者胜，其余按剩余张数扣分，累计总分定名次。",
                          "dm")
        elif t == "hand_start":
            st["hand_no"] = ev["hand_no"]
            st["current"] = ev["first_player"]
            st["last_play"] = ""
            st["last_seat"] = None
            for s, seat in enumerate(st["seats"]):
                seat["cards"] = ev["hands"][s]
                seat["count"] = 16
                seat["report"] = False
            self.game.ws.round = ev["hand_no"]
            self.game.out(ev["text"], "dm")
            self.game.out("发牌（上帝视角）：" + "；".join(
                f"{self.names[s]} {ev['hands'][s]}"
                for s in range(len(st["seats"]))), "system")
        elif t == "decision":
            if ev.get("reason"):
                self._reasons[ev["seat"]] = ev["reason"]
            if ev.get("fallback"):
                self.game.out(f"⚠️ {self.names[ev['seat']]} 模型输出非法，"
                              f"已按安全兜底行动（{ev.get('reason', '')}）",
                              "warn")
        elif t == "action":
            seat = st["seats"][ev["seat"]]
            if ev["kind"] == "play":
                played = (ev.get("cards") or "").split()
                cur = seat["cards"].split() if seat["cards"] else []
                for c in played:
                    if c in cur:
                        cur.remove(c)
                seat["cards"] = " ".join(cur)
                seat["count"] = ev.get("remaining", len(cur))
                seat["report"] = bool(ev.get("report"))
                st["last_play"] = (
                    f"{card_combos.TYPE_NAMES.get(ev.get('play_type'), '')} "
                    f"{ev.get('cards', '')}")
                st["last_seat"] = ev["seat"]
            reason = self._reasons.pop(ev["seat"], "")
            txt = ev["text"] + (f"（{reason}）" if reason else "")
            self.game.out(txt, "speech", speaker=self.names[ev["seat"]])
            st["current"] = None if st["status"] == "done" else \
                (ev["seat"] + 1) % len(st["seats"])
            if ev.get("winner") is not None:
                st["current"] = None
        elif t == "hand_end":
            for s, seat in enumerate(st["seats"]):
                seat["score"] = ev["totals_after"][s]
                seat["count"] = ev["remaining"][s]
            self.game.out(ev["text"], "dm")
        elif t == "series_end":
            st["status"] = "done"
            st["settlement"] = ev["settlement"]
            st["current"] = None
            self.game.ws.phase = "end"
            lines = ["🏁 跑得快系列结束，总分榜："]
            for r in ev["settlement"]:
                lines.append(f"{r['name']}：总分 {r['score']}，"
                             f"赢 {r['hands_won']} 局")
            self.game.out("\n".join(lines), "dm")

    # ---------- 自动对局 ----------
    async def start_auto(self, delay: float = 0.4, **_kw) -> bool:
        if self.auto_running():
            return False
        if self.state["status"] == "done":
            return False
        self.auto = object()  # 占用标记（_live_usage_entries 只判 None）
        self.auto_task = asyncio.create_task(self._run(delay))
        return True

    async def _run(self, delay: float) -> None:
        counter: Dict[str, int] = {"calls": 0}
        self._usage_counter = counter
        try:
            with llm.room_usage(counter):
                decide = paodekuai.make_llm_decider(
                    self.paodekuai_config, self._on_event)
                self.result = await paodekuai.play_series(
                    self.paodekuai_config, decide, self._on_event,
                    delay=delay)
        except Exception as e:
            self.game.out(f"⚠️ 跑得快对局中断：{type(e).__name__}: {e}",
                          "error")
            self.state["status"] = "done"
            self.game.ws.phase = "end"
        finally:
            try:
                self._model_usage = llm.normalize_usage(counter)
            except Exception:
                pass
            self.auto = None

    def _live_model_usage(self) -> Dict:
        if self.auto is not None and getattr(self, "_usage_counter", None):
            try:
                return llm.normalize_usage(self._usage_counter)
            except Exception:
                return {}
        return copy.deepcopy(self._model_usage or {})

    def meta(self) -> Dict:
        ws = self.game.ws
        return {
            "room": self.id,
            "script": "paodekuai",
            "phase": ws.phase,
            "round": ws.round,
            "seq": len(self.game.log),
            "characters": {cid: c["name"] for cid, c in ws.agents.items()},
            "avatars": {},
            "public_clues": [],
            "public_clue_items": [],
            "rules": {},
            "modules": {},
            "dm_pending": 0,
            "online": list(self.conns),
            "seats": {},
            "ai_roles": self.game.ai_roles,
            "mode": self.mode,
            "script_rounds": self.paodekuai_config["hands"],
            "auto_running": self.auto_running(),
            "resume_count": 0,
            "model_snapshot": self.model_snapshot,
            "model_usage": self._live_model_usage(),
            "game_type": "paodekuai",
            "werewolf_config": {},
            "paodekuai_config": self.paodekuai_config,
            "paodekuai": self.state,
        }


# ============================================================
# 斗地主房间（独立于剧本杀 Game 引擎，规则在 doudizhu.py）
# ============================================================

class _DdzWS:
    """给斗地主房间套的最小 WorldState 门面（同 _PdkWS，只喂 plumbing）。"""

    def __init__(self, names):
        self.agents = {f"p{i + 1}": {"name": nm} for i, nm in enumerate(names)}
        self.phase = "doudizhu"
        self.round = 1
        self.script_meta = {"game_type": "doudizhu", "mode": "auto"}
        self.rules = {}


class _DdzGame:
    """最小 Game 门面：log/out/drain/role_of，消息一律全员可见（旁观上帝视角）。"""

    def __init__(self, room, names):
        self.ws = _DdzWS(names)
        self.log: List[Dict] = []
        self.assign: Dict = {}
        self.ai_roles = list(self.ws.agents)
        self._room = room

    def out(self, text: str, kind: str = "info", to: str = "all", **data) -> None:
        data["to"] = to
        rec = {"seq": len(self.log), "kind": kind, "text": text, "data": data}
        self.log.append(rec)
        self._room._enqueue(rec)

    def _can_see(self, rec: Dict, player: str) -> bool:
        return True

    def drain(self, since: int = 0, player: Optional[str] = None) -> List[Dict]:
        return self.log[since:]

    def role_of(self, player: str):
        return None


class DoudizhuRoom:
    """斗地主房间：一个系列（多局）+ 累计总分，AI 全座位自动对局。

    与 PaodekuaiRoom 同一套接口面（meta/handle/start_auto/auto_running/
    conns/token），ws plumbing 直接复用；不支持存档/读档（系列在内存里
    跑完，事件全量落 doudizhu_rooms/{rid}.jsonl）。
    """

    def __init__(self, rid: str, cfg: Dict, player_name: str):
        self.id = rid
        self.token = secrets.token_urlsafe(18)
        self.script_path = None
        self.script_id = None
        self.werewolf_config: Dict = {}
        self.clocktower_config: Dict = {}
        self.zhajinhua_config: Dict = {}
        self.paodekuai_config: Dict = {}
        self.doudizhu_config = dict(cfg)
        self.texas_config: Dict = {}
        self.mahjong_config: Dict = {}
        self.created = time.time()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        self.mode = "auto"
        self.settings: Dict = {}
        self.names = doudizhu.NAMES[:]
        self.game = _DdzGame(self, self.names)
        self.model_snapshot = llm.snapshot_agent_config()
        self._model_usage: Dict = {}
        self._decider_stats: Dict = {}
        self.auto = None
        self.auto_task: Optional[asyncio.Task] = None
        self._auto_params: Dict = {}
        self.resume_count = 0
        self.result: Optional[Dict] = None
        # 牌桌展示状态（由事件流维护，前端 meta.doudizhu 直接读）
        self.state: Dict = {
            "status": "waiting", "hand_no": 0,
            "total_hands": cfg["hands"], "phase": "waiting",
            "landlord": None, "bid": 0, "bottom": "",
            "highest_bid": 0, "current": None,
            "last_play": "", "last_seat": None,
            "seats": [{"name": nm, "cards": "", "count": 0, "score": 0,
                       "report": False, "landlord": False}
                      for nm in self.names],
            "settlement": None, "last_breakdown": None,
        }
        self._reasons: Dict[int, str] = {}
        tdir = BASE_DIR / "doudizhu_rooms"
        tdir.mkdir(parents=True, exist_ok=True)
        self._transcript_path = tdir / f"{rid}.jsonl"
        self._transcript = open(self._transcript_path, "a", encoding="utf-8")
        self._pump_task = asyncio.create_task(self._pump())
        self.game.out(f"🎴 斗地主系列已建房：3 人 × {cfg['hands']} 局，"
                      f"54 张牌每人 17 张 + 3 张底牌，叫分定地主。"
                      f"点「开始」自动对局。", "dm")

    # ---------- 消息 ----------
    def _enqueue(self, rec: Dict) -> None:
        self.queue.put_nowait(rec)

    async def _pump(self) -> None:
        while True:
            rec = await self.queue.get()
            dead = []
            for pid, ws in list(self.conns.items()):
                try:
                    await ws.send_json({"type": "message", **rec})
                except Exception:
                    dead.append(pid)
            for pid in dead:
                self.conns.pop(pid, None)

    async def broadcast_all(self, text: str, kind: str = "system") -> None:
        self.game.out(text, kind)

    def auto_seat(self, player: str):
        return None

    def auto_running(self) -> bool:
        return bool(self.auto_task and not self.auto_task.done())

    async def handle(self, payload: Dict, player: str) -> Dict:
        t = payload.get("type")
        if t == "state":
            st = self.state
            txt = (f"🎴 斗地主 第 {st['hand_no']}/{st['total_hands']} 局；" +
                   "，".join(f"{s['name']} 剩 {s['count']} 张 总分 {s['score']}"
                             for s in st["seats"]))
            self.game.out(txt, "system")
            return {"type": "ack", "ok": True}
        if t == "next":
            return {"type": "ack", "ok": True}
        return {"type": "error", "message": f"未知消息类型 {t}"}

    # ---------- 事件流 → 日志/状态/转录 ----------
    def _on_event(self, ev: Dict) -> None:
        try:
            self._transcript.write(
                json.dumps(ev, ensure_ascii=False, default=str) + "\n")
            self._transcript.flush()
        except Exception:
            pass
        t = ev.get("type")
        st = self.state
        if t == "series_start":
            st["status"] = "running"
            self.game.out(f"🎴 斗地主系列开始：3 人，共 {ev['hands']} 局，"
                          f"叫分定地主，炸弹/王炸/春天翻倍，累计总分定名次。",
                          "dm")
        elif t == "deal":
            st["hand_no"] = ev["hand_no"]
            st["phase"] = "bidding"
            st["landlord"] = None
            st["bid"] = 0
            st["bottom"] = ev["bottom"]
            st["highest_bid"] = 0
            st["current"] = ev["first_bidder"]
            st["last_play"] = ""
            st["last_seat"] = None
            for s, seat in enumerate(st["seats"]):
                seat["cards"] = ev["hands"][s]
                seat["count"] = 17
                seat["report"] = False
                seat["landlord"] = False
            self.game.ws.round = ev["hand_no"]
            self.game.out(ev["text"], "dm")
            self.game.out("发牌（上帝视角）：" + "；".join(
                f"{self.names[s]} {ev['hands'][s]}"
                for s in range(len(st["seats"]))), "system")
        elif t == "decision":
            if ev.get("reason"):
                self._reasons[ev["seat"]] = ev["reason"]
            if ev.get("fallback"):
                self.game.out(f"⚠️ {self.names[ev['seat']]} 模型输出非法，"
                              f"已按安全兜底行动（{ev.get('reason', '')}）",
                              "warn")
        elif t == "bid_action":
            if ev["bid"] > st["highest_bid"]:
                st["highest_bid"] = ev["bid"]
            reason = self._reasons.pop(ev["seat"], "")
            txt = ev["text"] + (f"（{reason}）" if reason else "")
            self.game.out(txt, "speech", speaker=self.names[ev["seat"]])
            st["current"] = None if ev.get("bidding_done") else \
                (ev["seat"] + 1) % len(st["seats"])
        elif t in ("redeal", "forced_landlord"):
            self.game.out(ev["text"], "system")
        elif t == "landlord":
            st["phase"] = "playing"
            st["landlord"] = ev["landlord"]
            st["bid"] = ev["bid"]
            st["bottom"] = ev["bottom"]
            st["current"] = ev["landlord"]
            for s, seat in enumerate(st["seats"]):
                seat["cards"] = ev["hands"][s]
                seat["count"] = len(ev["hands"][s].split())
                seat["landlord"] = (s == ev["landlord"])
            self.game.out(ev["text"], "dm")
        elif t == "action":
            seat = st["seats"][ev["seat"]]
            if ev["kind"] == "play":
                played = (ev.get("cards") or "").split()
                cur = seat["cards"].split() if seat["cards"] else []
                for c in played:
                    if c in cur:
                        cur.remove(c)
                seat["cards"] = " ".join(cur)
                seat["count"] = ev.get("remaining", len(cur))
                seat["report"] = bool(ev.get("report"))
                st["last_play"] = (
                    f"{card_combos.TYPE_NAMES.get(ev.get('play_type'), '')} "
                    f"{ev.get('cards', '')}")
                st["last_seat"] = ev["seat"]
            reason = self._reasons.pop(ev["seat"], "")
            txt = ev["text"] + (f"（{reason}）" if reason else "")
            self.game.out(txt, "speech", speaker=self.names[ev["seat"]])
            st["current"] = (ev["seat"] + 1) % len(st["seats"])
            if ev.get("winner") is not None:
                st["current"] = None
        elif t == "hand_end":
            st["last_breakdown"] = ev.get("breakdown")
            for s, seat in enumerate(st["seats"]):
                seat["score"] = ev["totals_after"][s]
                seat["count"] = ev["remaining"][s]
            self.game.out(ev["text"], "dm")
        elif t == "series_end":
            st["status"] = "done"
            st["phase"] = "done"
            st["settlement"] = ev["settlement"]
            st["current"] = None
            self.game.ws.phase = "end"
            lines = ["🏁 斗地主系列结束，总分榜："]
            for r in ev["settlement"]:
                lines.append(f"{r['name']}：总分 {r['score']}，"
                             f"胜 {r['hands_won']} 局，"
                             f"当地主 {r['landlord_hands']} 次"
                             f"（胜 {r['landlord_wins']} 次）")
            self.game.out("\n".join(lines), "dm")

    # ---------- 自动对局 ----------
    async def start_auto(self, delay: float = 0.4, **_kw) -> bool:
        if self.auto_running():
            return False
        if self.state["status"] == "done":
            return False
        self.auto = object()  # 占用标记（_live_usage_entries 只判 None）
        self.auto_task = asyncio.create_task(self._run(delay))
        return True

    async def _run(self, delay: float) -> None:
        counter: Dict[str, int] = {"calls": 0}
        self._usage_counter = counter
        try:
            with llm.room_usage(counter):
                decide_bid, decide_play, stats = doudizhu.make_llm_decider(
                    self.doudizhu_config, self._on_event)
                self._decider_stats = stats
                self.result = await doudizhu.play_series(
                    self.doudizhu_config, decide_bid, decide_play,
                    self._on_event, delay=delay)
        except Exception as e:
            self.game.out(f"⚠️ 斗地主对局中断：{type(e).__name__}: {e}",
                          "error")
            self.state["status"] = "done"
            self.game.ws.phase = "end"
        finally:
            try:
                self._model_usage = llm.normalize_usage(counter)
            except Exception:
                pass
            self.auto = None

    def _live_model_usage(self) -> Dict:
        if self.auto is not None and getattr(self, "_usage_counter", None):
            try:
                return llm.normalize_usage(self._usage_counter)
            except Exception:
                return {}
        return copy.deepcopy(self._model_usage or {})

    def meta(self) -> Dict:
        ws = self.game.ws
        return {
            "room": self.id,
            "script": "doudizhu",
            "phase": ws.phase,
            "round": ws.round,
            "seq": len(self.game.log),
            "characters": {cid: c["name"] for cid, c in ws.agents.items()},
            "avatars": {},
            "public_clues": [],
            "public_clue_items": [],
            "rules": {},
            "modules": {},
            "dm_pending": 0,
            "online": list(self.conns),
            "seats": {},
            "ai_roles": self.game.ai_roles,
            "mode": self.mode,
            "script_rounds": self.doudizhu_config["hands"],
            "auto_running": self.auto_running(),
            "resume_count": 0,
            "model_snapshot": self.model_snapshot,
            "model_usage": self._live_model_usage(),
            "game_type": "doudizhu",
            "werewolf_config": {},
            "doudizhu_config": self.doudizhu_config,
            "doudizhu": self.state,
            "doudizhu_stats": self._decider_stats,
        }


# ============================================================
# 德州扑克房间（独立于剧本杀 Game 引擎，规则在 texas.py）
# ============================================================

class _TxWS:
    """给德州房间套的最小 WorldState 门面（同 _ZjWS，只喂 plumbing）。"""

    def __init__(self, names):
        self.agents = {f"p{i + 1}": {"name": nm} for i, nm in enumerate(names)}
        self.phase = "texas"
        self.round = 1
        self.script_meta = {"game_type": "texas", "mode": "auto"}
        self.rules = {}


class _TxGame:
    """最小 Game 门面：log/out/drain/role_of，消息一律全员可见。"""

    def __init__(self, room, names):
        self.ws = _TxWS(names)
        self.log: List[Dict] = []
        self.assign: Dict = {}
        self.ai_roles = list(self.ws.agents)
        self._room = room

    def out(self, text: str, kind: str = "info", to: str = "all", **data) -> None:
        data["to"] = to
        rec = {"seq": len(self.log), "kind": kind, "text": text, "data": data}
        self.log.append(rec)
        self._room._enqueue(rec)

    def _can_see(self, rec: Dict, player: str) -> bool:
        return True

    def drain(self, since: int = 0, player: Optional[str] = None) -> List[Dict]:
        return self.log[since:]

    def role_of(self, player: str):
        return None


class TexasRoom:
    """德州扑克房间：一个系列（多局）+ 跨局筹码账，AI 全座位自动对局。

    与 ZhajinhuaRoom 同一套接口面；不支持存档/读档（系列在内存里跑完，
    事件全量落 texas_rooms/{rid}.jsonl）。
    """

    def __init__(self, rid: str, cfg: Dict, player_name: str):
        self.id = rid
        self.token = secrets.token_urlsafe(18)
        self.script_path = None
        self.script_id = None
        self.werewolf_config: Dict = {}
        self.clocktower_config: Dict = {}
        self.zhajinhua_config: Dict = {}
        self.paodekuai_config: Dict = {}
        self.doudizhu_config: Dict = {}
        self.texas_config = dict(cfg)
        self.mahjong_config: Dict = {}
        self.created = time.time()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        self.mode = "auto"
        self.settings: Dict = {}
        n = cfg["players"]
        self.names = texas.NAMES[:n]
        self.game = _TxGame(self, self.names)
        self.model_snapshot = llm.snapshot_agent_config()
        self._model_usage: Dict = {}
        self.auto = None
        self.auto_task: Optional[asyncio.Task] = None
        self._auto_params: Dict = {}
        self.resume_count = 0
        self.result: Optional[Dict] = None
        self.state: Dict = {
            "status": "waiting", "hand_no": 0,
            "total_hands": cfg["hands"], "street": "", "pot": 0,
            "current": None, "button": None, "board": [],
            "last_winners": [],
            "seats": [{"name": nm, "cards": "", "chips": cfg["start_chips"],
                       "contributed": 0, "total_contrib": 0,
                       "folded": False, "allin": False, "is_button": False,
                       "is_sb": False, "is_bb": False, "last_action": ""}
                      for nm in self.names],
            "settlement": None,
        }
        self._reasons: Dict[int, str] = {}
        tdir = BASE_DIR / "texas_rooms"
        tdir.mkdir(parents=True, exist_ok=True)
        self._transcript_path = tdir / f"{rid}.jsonl"
        self._transcript = open(self._transcript_path, "a", encoding="utf-8")
        self._pump_task = asyncio.create_task(self._pump())
        self.game.out(f"🎰 德州扑克系列已建房：{n} 人 × {cfg['hands']} 局，"
                      f"盲注 {cfg['small_blind']}/{cfg['big_blind']}，"
                      f"每人 {cfg['start_chips']} 筹码"
                      f"（{'限注' if cfg['betting'] == 'limit' else '无限注'}）。"
                      f"点「开始」自动对局。", "dm")

    def _enqueue(self, rec: Dict) -> None:
        self.queue.put_nowait(rec)

    async def _pump(self) -> None:
        while True:
            rec = await self.queue.get()
            dead = []
            for pid, ws in list(self.conns.items()):
                try:
                    await ws.send_json({"type": "message", **rec})
                except Exception:
                    dead.append(pid)
            for pid in dead:
                self.conns.pop(pid, None)

    async def broadcast_all(self, text: str, kind: str = "system") -> None:
        self.game.out(text, kind)

    def auto_seat(self, player: str):
        return None

    def auto_running(self) -> bool:
        return bool(self.auto_task and not self.auto_task.done())

    async def handle(self, payload: Dict, player: str) -> Dict:
        t = payload.get("type")
        if t == "state":
            st = self.state
            txt = (f"🎰 德州 第 {st['hand_no']}/{st['total_hands']} 局，"
                   f"底池 {st['pot']}，公共牌 "
                   f"{' '.join(st['board']) or '—'}；" +
                   "，".join(f"{s['name']} {s['chips']}"
                             for s in st["seats"]))
            self.game.out(txt, "system")
            return {"type": "ack", "ok": True}
        if t == "next":
            return {"type": "ack", "ok": True}
        return {"type": "error", "message": f"未知消息类型 {t}"}

    def _on_event(self, ev: Dict) -> None:
        try:
            self._transcript.write(
                json.dumps(ev, ensure_ascii=False, default=str) + "\n")
            self._transcript.flush()
        except Exception:
            pass
        t = ev.get("type")
        st = self.state
        if t == "series_start":
            st["status"] = "running"
            self.game.out(f"🎰 德州系列开始：{ev['players']} 人，"
                          f"共 {ev['hands']} 局，盲注 "
                          f"{ev['small_blind']}/{ev['big_blind']}，"
                          f"{'限注' if ev['betting'] == 'limit' else '无限注'}，"
                          f"输光自动补仓。", "dm")
        elif t == "rebuy":
            st["seats"][ev["seat"]]["chips"] = self.texas_config["start_chips"]
            self.game.out(ev["text"], "system")
        elif t == "hand_start":
            st["hand_no"] = ev["hand_no"]
            st["street"] = "preflop"
            st["pot"] = ev["pot"]
            st["board"] = []
            st["button"] = ev["button"]
            st["current"] = ev.get("current")
            st["last_winners"] = []
            for s, seat in enumerate(st["seats"]):
                paid_blind = max(0, seat["chips"] - ev["stacks"][s])
                seat["cards"] = ev["hands"][s]
                seat["chips"] = ev["stacks"][s]
                seat["contributed"] = paid_blind
                seat["total_contrib"] = paid_blind
                seat["folded"] = False
                seat["allin"] = False
                seat["is_button"] = s == ev["button"]
                seat["is_sb"] = s == ev["sb_seat"]
                seat["is_bb"] = s == ev["bb_seat"]
                seat["last_action"] = ""
            self.game.ws.round = ev["hand_no"]
            self.game.out(ev["text"], "dm")
            self.game.out("发底牌（上帝视角）：" + "；".join(
                f"{self.names[s]} {ev['hands'][s]}"
                for s in range(len(st["seats"]))), "system")
        elif t == "blinds":
            self.game.out(ev["text"], "system")
        elif t == "decision":
            if ev.get("reason"):
                self._reasons[ev["seat"]] = ev["reason"]
            if ev.get("fallback"):
                self.game.out(f"⚠️ {self.names[ev['seat']]} 模型输出非法，"
                              f"已按安全兜底行动（{ev.get('reason', '')}）",
                              "warn")
        elif t == "action":
            seat = st["seats"][ev["seat"]]
            paid = ev.get("paid") or 0
            seat["chips"] -= paid
            seat["contributed"] += paid
            seat["total_contrib"] += paid
            if ev["kind"] == "fold":
                seat["folded"] = True
            if seat["chips"] == 0 and not seat["folded"]:
                seat["allin"] = True
            seat["last_action"] = ev["kind"]
            st["pot"] = ev.get("pot_after", st["pot"])
            st["current"] = ev.get("current")
            reason = self._reasons.pop(ev["seat"], "")
            txt = ev["text"] + (f"（{reason}）" if reason else "")
            self.game.out(txt, "speech", speaker=self.names[ev["seat"]])
        elif t == "street":
            st["street"] = ev["street"]
            st["board"] = ev["board"].split() if ev.get("board") else []
            st["current"] = ev.get("current")
            for seat in st["seats"]:
                seat["contributed"] = 0
            self.game.out(ev["text"], "dm")
        elif t == "showdown":
            self.game.out(ev["text"], "dm")
        elif t == "fold_end":
            if ev.get("text"):
                self.game.out(ev["text"], "dm")
        elif t == "hand_end":
            st["pot"] = 0
            st["last_winners"] = ev["winners"]
            for s, seat in enumerate(st["seats"]):
                seat["chips"] = ev["chips_after"][s]
            self.game.out(ev["text"], "dm")
        elif t == "series_end":
            st["status"] = "done"
            st["settlement"] = ev["settlement"]
            self.game.ws.phase = "end"
            lines = ["🏁 德州系列结束，总账："]
            for r in ev["settlement"]:
                lines.append(
                    f"{r['name']}：筹码 {r['chips']}，净收益 {r['net']:+d}，"
                    f"赢 {r['hands_won']} 局，补仓 {r['rebuys']} 次")
            self.game.out("\n".join(lines), "dm")

    async def start_auto(self, delay: float = 0.4, **_kw) -> bool:
        if self.auto_running():
            return False
        if self.state["status"] == "done":
            return False
        self.auto = object()
        self.auto_task = asyncio.create_task(self._run(delay))
        return True

    async def _run(self, delay: float) -> None:
        counter: Dict[str, int] = {"calls": 0}
        self._usage_counter = counter
        try:
            with llm.room_usage(counter):
                decide = texas.make_llm_decider(
                    self.texas_config, self._on_event)
                self.result = await texas.play_series(
                    self.texas_config, decide, self._on_event, delay=delay)
        except Exception as e:
            self.game.out(f"⚠️ 德州对局中断：{type(e).__name__}: {e}", "error")
            self.state["status"] = "done"
            self.game.ws.phase = "end"
        finally:
            try:
                self._model_usage = llm.normalize_usage(counter)
            except Exception:
                pass
            self.auto = None

    def _live_model_usage(self) -> Dict:
        if self.auto is not None and getattr(self, "_usage_counter", None):
            try:
                return llm.normalize_usage(self._usage_counter)
            except Exception:
                return {}
        return copy.deepcopy(self._model_usage or {})

    def meta(self) -> Dict:
        ws = self.game.ws
        return {
            "room": self.id,
            "script": "texas",
            "phase": ws.phase,
            "round": ws.round,
            "seq": len(self.game.log),
            "characters": {cid: c["name"] for cid, c in ws.agents.items()},
            "avatars": {},
            "public_clues": [],
            "public_clue_items": [],
            "rules": {},
            "modules": {},
            "dm_pending": 0,
            "online": list(self.conns),
            "seats": {},
            "ai_roles": self.game.ai_roles,
            "mode": self.mode,
            "script_rounds": self.texas_config["hands"],
            "auto_running": self.auto_running(),
            "resume_count": 0,
            "model_snapshot": self.model_snapshot,
            "model_usage": self._live_model_usage(),
            "game_type": "texas",
            "werewolf_config": {},
            "texas_config": self.texas_config,
            "texas": self.state,
        }


# ============================================================
# 麻将房间（独立于剧本杀 Game 引擎，规则在 mahjong.py）
# ============================================================

class _MjWS:
    """给麻将房间套的最小 WorldState 门面（同 _ZjWS，只喂 plumbing）。"""

    def __init__(self, names):
        self.agents = {f"p{i + 1}": {"name": nm} for i, nm in enumerate(names)}
        self.phase = "mahjong"
        self.round = 1
        self.script_meta = {"game_type": "mahjong", "mode": "auto"}
        self.rules = {}


class _MjGame:
    """最小 Game 门面：log/out/drain/role_of，消息一律全员可见。"""

    def __init__(self, room, names):
        self.ws = _MjWS(names)
        self.log: List[Dict] = []
        self.assign: Dict = {}
        self.ai_roles = list(self.ws.agents)
        self._room = room

    def out(self, text: str, kind: str = "info", to: str = "all", **data) -> None:
        data["to"] = to
        rec = {"seq": len(self.log), "kind": kind, "text": text, "data": data}
        self.log.append(rec)
        self._room._enqueue(rec)

    def _can_see(self, rec: Dict, player: str) -> bool:
        return True

    def drain(self, since: int = 0, player: Optional[str] = None) -> List[Dict]:
        return self.log[since:]

    def role_of(self, player: str):
        return None


class MahjongRoom:
    """麻将（四川血战到底）房间：一个系列（多局）+ 累计总分，AI 全座位
    自动对局。与 ZhajinhuaRoom 同一套接口面；不支持存档/读档（系列在
    内存里跑完，事件全量落 mahjong_rooms/{rid}.jsonl）。牌桌状态由
    _on_event 从引擎 HandState 快照刷新（决策器 set_state 钩子捕获）。"""

    def __init__(self, rid: str, cfg: Dict, player_name: str):
        self.id = rid
        self.token = secrets.token_urlsafe(18)
        self.script_path = None
        self.script_id = None
        self.werewolf_config: Dict = {}
        self.clocktower_config: Dict = {}
        self.zhajinhua_config: Dict = {}
        self.paodekuai_config: Dict = {}
        self.doudizhu_config: Dict = {}
        self.texas_config: Dict = {}
        self.mahjong_config = dict(cfg)
        self.created = time.time()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.conns: Dict[str, WebSocket] = {}
        self.seen: set = set()
        self.lock = asyncio.Lock()
        self.mode = "auto"
        self.settings: Dict = {}
        self.names = list(mahjong.NAMES)
        self.game = _MjGame(self, self.names)
        self.model_snapshot = llm.snapshot_agent_config()
        self._model_usage: Dict = {}
        self.auto = None
        self.auto_task: Optional[asyncio.Task] = None
        self._auto_params: Dict = {}
        self.resume_count = 0
        self.result: Optional[Dict] = None
        self._hand = None        # 当前 HandState（set_state 钩子捕获）
        self.state: Dict = {
            "status": "waiting", "hand_no": 0,
            "total_hands": cfg["hands"], "dealer": None, "current": None,
            "wall": 0, "last_discard": None, "last_discard_seat": None,
            "seats": [{"name": nm, "tiles": "", "tiles_count": 0,
                       "melds": "", "river": "", "river_count": 0,
                       "missing": None, "missing_name": "", "hu": False,
                       "hu_text": "", "score": 0, "total": 0,
                       "last_action": ""} for nm in self.names],
            "settlement": None,
        }
        self._reasons: Dict[int, str] = {}
        self._totals = [0] * mahjong.PLAYERS
        tdir = BASE_DIR / "mahjong_rooms"
        tdir.mkdir(parents=True, exist_ok=True)
        self._transcript_path = tdir / f"{rid}.jsonl"
        self._transcript = open(self._transcript_path, "a", encoding="utf-8")
        self._pump_task = asyncio.create_task(self._pump())
        self.game.out(f"🀄 麻将（四川血战到底）系列已建房：4 人 × "
                      f"{cfg['hands']} 局，"
                      f"{'定缺开' if cfg['dingque'] else '定缺关'}，"
                      f"封顶番 {'不限' if cfg['cap_fan'] == 0 else cfg['cap_fan']}，"
                      f"{'血战到底' if cfg['mode'] == 'blood' else '一胡即止'}。"
                      f"点「开始」自动对局。", "dm")

    def _enqueue(self, rec: Dict) -> None:
        self.queue.put_nowait(rec)

    async def _pump(self) -> None:
        while True:
            rec = await self.queue.get()
            dead = []
            for pid, ws in list(self.conns.items()):
                try:
                    await ws.send_json({"type": "message", **rec})
                except Exception:
                    dead.append(pid)
            for pid in dead:
                self.conns.pop(pid, None)

    async def broadcast_all(self, text: str, kind: str = "system") -> None:
        self.game.out(text, kind)

    def auto_seat(self, player: str):
        return None

    def auto_running(self) -> bool:
        return bool(self.auto_task and not self.auto_task.done())

    async def handle(self, payload: Dict, player: str) -> Dict:
        t = payload.get("type")
        if t == "state":
            st = self.state
            txt = (f"🀄 麻将 第 {st['hand_no']}/{st['total_hands']} 局，"
                   f"牌墙剩 {st['wall']} 张；" +
                   "，".join(f"{s['name']} 总分 {s['total']}"
                             for s in st["seats"]))
            self.game.out(txt, "system")
            return {"type": "ack", "ok": True}
        if t == "next":
            return {"type": "ack", "ok": True}
        return {"type": "error", "message": f"未知消息类型 {t}"}

    def _sync_from_hand(self) -> None:
        """从引擎 HandState 快照刷新牌桌状态（手牌/副露/牌河/分数）。"""
        hand = self._hand
        if hand is None:
            return
        st = self.state
        st["wall"] = len(hand.wall)
        st["dealer"] = hand.dealer
        for s, seat in enumerate(st["seats"]):
            seat["tiles"] = mahjong.tiles_text(hand.hands[s])
            seat["tiles_count"] = len(hand.hands[s])
            seat["melds"] = hand.melds_text_of(s)
            seat["river"] = mahjong.tiles_text(hand.rivers[s])
            seat["river_count"] = len(hand.rivers[s])
            seat["missing"] = hand.missing[s]
            seat["missing_name"] = (mahjong.SUIT_NAMES[hand.missing[s]]
                                    if hand.missing[s] is not None else "")
            seat["hu"] = hand.hu[s]
            if hand.hu[s] and hand.hu_info[s]:
                info = hand.hu_info[s]
                seat["hu_text"] = (f"{'·'.join(info['names'])} "
                                   f"{info['fan']} 番")
            seat["score"] = hand.scores[s]
            seat["total"] = self._totals[s] + hand.scores[s]

    def _on_event(self, ev: Dict) -> None:
        try:
            self._transcript.write(
                json.dumps(ev, ensure_ascii=False, default=str) + "\n")
            self._transcript.flush()
        except Exception:
            pass
        t = ev.get("type")
        st = self.state
        if t == "series_start":
            st["status"] = "running"
            self.game.out(f"🀄 麻将系列开始：4 人共 {ev['hands']} 局，"
                          f"{'定缺' if ev['dingque'] else '不定缺'}，"
                          f"封顶番 "
                          f"{'不限' if ev['cap_fan'] == 0 else ev['cap_fan']}，"
                          f"{'血战到底' if ev['mode'] == 'blood' else '一胡即止'}。",
                          "dm")
            return
        if t == "hand_start":
            st["hand_no"] = ev["hand_no"]
            st["dealer"] = ev["dealer"]
            st["current"] = ev["dealer"]
            st["last_discard"] = None
            st["last_discard_seat"] = None
            for seat in st["seats"]:
                seat["hu"] = False
                seat["hu_text"] = ""
                seat["last_action"] = ""
            self.game.ws.round = ev["hand_no"]
            self._sync_from_hand()
            self.game.out(ev["text"], "dm")
            return
        if t in ("draw", "discard", "gang", "pong", "win"):
            if "seat" in ev:
                st["current"] = ev["seat"]
                st["seats"][ev["seat"]]["last_action"] = t
            if t == "discard":
                st["last_discard"] = ev.get("tile")
                st["last_discard_seat"] = ev.get("seat")
            if t == "win" and not ev.get("text"):
                kind_name = {"zimo": "自摸", "dianpao": "点炮胡",
                             "rob": "抢杠胡"}.get(ev.get("source"), "胡牌")
                payer = ev.get("payer")
                ev = {**ev, "text":
                      f"🎉 {self.names[ev['seat']]} {kind_name}"
                      f"（{'·'.join(ev.get('fan_names') or [])} "
                      f"{ev.get('fan')} 番，单位 {ev.get('unit')} 分）"
                      + (f"，{self.names[payer]} 付 {ev.get('unit')} 分"
                         if payer is not None else "，其余各家付款")}
            if ev.get("text"):
                kind = "speech" if t in ("discard",) else "dm"
                self.game.out(ev["text"], kind,
                              speaker=self.names[ev["seat"]]
                              if "seat" in ev else None)
            self._sync_from_hand()
            return
        if t == "dingque":
            st["seats"][ev["seat"]]["missing"] = ev["suit"]
            st["seats"][ev["seat"]]["missing_name"] = \
                mahjong.SUIT_NAMES[ev["suit"]]
            self.game.out(ev["text"], "system")
            return
        if t == "decision":
            if ev.get("reason"):
                self._reasons[ev["seat"]] = ev["reason"]
            if ev.get("fallback"):
                self.game.out(f"⚠️ {self.names[ev['seat']]} 模型输出非法，"
                              f"已按托管兜底行动（{ev.get('reason', '')}）",
                              "warn")
            return
        if t == "liuju":
            self.game.out(ev["text"], "dm")
            self._sync_from_hand()
            return
        if t == "hand_end":
            for s in range(mahjong.PLAYERS):
                self._totals[s] = ev["totals_after"][s]
            self._sync_from_hand()
            for s, seat in enumerate(st["seats"]):
                seat["total"] = self._totals[s]
            self.game.out(ev["text"], "dm")
            return
        if t == "series_end":
            st["status"] = "done"
            st["settlement"] = ev["settlement"]
            self.game.ws.phase = "end"
            lines = ["🏁 麻将系列结束，总分榜："]
            for r in ev["settlement"]:
                lines.append(f"{r['name']}：总分 {r['score']}，"
                             f"胡 {r['hands_won']} 局，杠 {r['gangs']} 次")
            self.game.out("\n".join(lines), "dm")

    async def start_auto(self, delay: float = 0.4, **_kw) -> bool:
        if self.auto_running():
            return False
        if self.state["status"] == "done":
            return False
        self.auto = object()
        self.auto_task = asyncio.create_task(self._run(delay))
        return True

    async def _run(self, delay: float) -> None:
        counter: Dict[str, int] = {"calls": 0}
        self._usage_counter = counter
        try:
            with llm.room_usage(counter):
                decide, _set_state = mahjong.make_llm_decider(
                    self.mahjong_config, self._on_event)
                orig_set = decide.set_state

                def capture(hand):
                    self._hand = hand
                    orig_set(hand)

                decide.set_state = capture
                self.result = await mahjong.play_series(
                    self.mahjong_config, decide, self._on_event,
                    delay=delay)
        except Exception as e:
            self.game.out(f"⚠️ 麻将对局中断：{type(e).__name__}: {e}", "error")
            self.state["status"] = "done"
            self.game.ws.phase = "end"
        finally:
            try:
                self._model_usage = llm.normalize_usage(counter)
            except Exception:
                pass
            self.auto = None

    def _live_model_usage(self) -> Dict:
        if self.auto is not None and getattr(self, "_usage_counter", None):
            try:
                return llm.normalize_usage(self._usage_counter)
            except Exception:
                return {}
        return copy.deepcopy(self._model_usage or {})

    def meta(self) -> Dict:
        ws = self.game.ws
        return {
            "room": self.id,
            "script": "mahjong",
            "phase": ws.phase,
            "round": ws.round,
            "seq": len(self.game.log),
            "characters": {cid: c["name"] for cid, c in ws.agents.items()},
            "avatars": {},
            "public_clues": [],
            "public_clue_items": [],
            "rules": {},
            "modules": {},
            "dm_pending": 0,
            "online": list(self.conns),
            "seats": {},
            "ai_roles": self.game.ai_roles,
            "mode": self.mode,
            "script_rounds": self.mahjong_config["hands"],
            "auto_running": self.auto_running(),
            "resume_count": 0,
            "model_snapshot": self.model_snapshot,
            "model_usage": self._live_model_usage(),
            "game_type": "mahjong",
            "werewolf_config": {},
            "mahjong_config": self.mahjong_config,
            "mahjong": self.state,
        }



# ---------------- 启动恢复 ----------------
def classify_snapshot(payload) -> str:
    """给一个快照 payload 分类：finished / unfinished / legacy / invalid。

    finished：world.result 里有 ending_key，已打完，只供查看/回放，不续跑。
    unfinished：没打完，可续跑（mode == "auto" 且有 auto 参数时）。
    legacy：没有 Room.snapshot 写的 room 标记——手动 /save 的旧存档，
      没有 token/auto 参数，启动时不自动恢复（仍可手动 /load）。
      这样 saves/ 里攒下的旧存档不会把 20 间房的表占满。
    invalid：缺 world，或 world 缺 script_meta（或不是 dict/为空）。
    """
    if not isinstance(payload, dict):
        return "invalid"
    world = payload.get("world")
    if not isinstance(world, dict):
        return "invalid"
    meta = world.get("script_meta")
    if not isinstance(meta, dict) or not meta:
        return "invalid"
    room = payload.get("room")
    if not isinstance(room, dict):
        return "legacy"
    result = world.get("result") or {}
    if isinstance(result, dict) and result.get("ending_key"):
        return "finished"
    return "unfinished"


async def _restore_one_room(rid: str, path: Path, payload: Dict):
    """恢复单个快照文件。返回 (room, resumed)；失败抛异常给调用方记日志。"""
    room_info = payload.get("room") or {}
    token = room_info.get("token")
    if not token:
        # 老存档缺 token：新生成一个并记日志（旧链接失效，但房间能用）。
        token = secrets.token_urlsafe(18)
        print(f"  ℹ️ 启动恢复：房间 {rid} 的快照没有 token，已重新生成（旧链接失效）")
    script_id = room_info.get("script_id")
    script_path = Path(room_info["script_path"]) if room_info.get("script_path") else None
    if not script_id:
        src = ((payload.get("world") or {}).get("script_meta") or {}).get("source") or ""
        if isinstance(src, str) and src.startswith("db:"):
            script_id = src[3:]
    created = room_info.get("created") or path.stat().st_mtime
    game = Game.load(path)
    room = Room.restore(rid, game, token, script_path, script_id, created,
                        model_snapshot=payload.get("model_snapshot"))
    room._auto_params = dict(payload.get("auto") or {})
    ROOMS[rid] = room
    resumed = False
    status = classify_snapshot(payload)
    auto_params = payload.get("auto") or {}
    if status == "unfinished" and room.mode == "auto" and auto_params:
        # 旧快照只有 private_pairs（已废弃）：0=不私聊，其余按默认 120 秒。
        _ptl = auto_params.get("private_time_limit")
        if _ptl is None and "private_pairs" in auto_params:
            _ptl = 0 if int(auto_params.get("private_pairs") or 0) <= 0 else 120.0
        started = await room.start_auto(
            rounds=int(auto_params.get("rounds") or 0),
            delay=float(auto_params.get("delay") or 0.4),
            chat_rounds=int(auto_params.get("chat_rounds") or 2),
            search_times=int(auto_params.get("search_times") or 3),
            private_time_limit=float(_ptl if _ptl is not None else 120.0),
            ask_times=int(auto_params.get("ask_times") or 2),
            round_time_limit=float(auto_params.get("round_time_limit") or 180.0),
            resume=True)
        resumed = bool(started)
        print(f"  ▶️ 启动恢复：房间 {rid} 未打完，已续跑自动对局"
              if resumed else f"  ⚠️ 启动恢复：房间 {rid} 未打完，但自动对局没能启动")
    elif status == "finished":
        print(f"  ℹ️ 启动恢复：房间 {rid} 已打完，只恢复查看，不续跑")
    else:
        print(f"  ℹ️ 启动恢复：房间 {rid} 已恢复查看（mode={room.mode}，不续跑）")
    return room, resumed


def _reset_global_agent_config() -> None:
    """把进程全局 agent 配置复位成 model_settings.json 里的设置。

    恢复房间时每个房间都会把自己的快照写回全局（Room.restore），最后
    一个胜出；不复位的话，新开的房间会沿用最后恢复的那个房间的配置，
    而不是设置文件里的配置（已证实：9 人局 ef3f126a 的快照是 12 行）。
    已恢复房间自己的 model_snapshot 不受影响（各房局内只读）。
    """
    llm.configure_agents(model_settings.load_settings())


async def restore_saved_rooms(save_dir=None):
    """启动时扫描存档并恢复房间。每个文件单独 try/except，损坏的打印
    日志跳过，绝不能让启动崩掉。

    恢复顺序：先挂未打完的，再挂已打完的（只供查看/回放），总数不超过
    MAX_ROOMS，未打完的优先。MM_RESTORE_SAVES=0 可整个关掉启动恢复。
    返回 [(rid, resumed)]。
    """
    if os.environ.get("MM_RESTORE_SAVES", "1") != "1":
        return []
    directory = Path(save_dir) if save_dir else BASE_DIR / "saves"
    if not directory.is_dir():
        return []
    pending = []
    for path in sorted(directory.glob("*.json"),
                       key=lambda q: q.stat().st_mtime):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  ⚠️ 启动恢复：跳过损坏的存档 {path.name}：{type(e).__name__}: {e}")
            continue
        status = classify_snapshot(payload)
        if status == "invalid":
            print(f"  ⚠️ 启动恢复：跳过无效存档 {path.name}（缺 world/script_meta）")
            continue
        if status == "legacy":
            print(f"  ℹ️ 启动恢复：跳过旧格式存档 {path.name}（无快照标记，可手动 /load）")
            continue
        pending.append((status, path, payload))
    # 未打完优先；同类里按文件时间从旧到新。
    pending.sort(key=lambda t: (0 if t[0] == "unfinished" else 1,
                                t[1].stat().st_mtime))
    restored = []
    for status, path, payload in pending:
        if len(ROOMS) >= MAX_ROOMS:
            print(f"  ⚠️ 启动恢复：房间数已达上限 {MAX_ROOMS}，剩余存档不再恢复")
            break
        rid = path.stem
        if rid in ROOMS:
            continue
        try:
            _room, resumed = await _restore_one_room(rid, path, payload)
        except Exception as e:
            print(f"  ⚠️ 启动恢复：房间 {rid} 恢复失败：{type(e).__name__}: {e}")
            continue
        restored.append((rid, resumed))
    # 恢复完所有房间后复位全局配置（见 _reset_global_agent_config）。
    # 复位失败只打印警告，不影响已恢复的房间。
    try:
        _reset_global_agent_config()
    except Exception as e:
        print(f"  ⚠️ 启动恢复：复位全局配置失败（沿用恢复后的配置）："
              f"{type(e).__name__}: {e}")
    return restored


@app.on_event("startup")
async def _startup_restore_rooms():
    try:
        llm.configure_agents(model_settings.load_settings())
    except Exception as e:
        print(f"⚠️ 启动加载模型设置失败：{type(e).__name__}: {e}，用默认配置")
    await restore_saved_rooms()


# ---------------- HTTP ----------------
def ensure_avatars(stem: str, ws) -> None:
    """剧本里的 appearance -> 像素立绘，落盘后由 /assets 提供。"""
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    for cid, c in ws.agents.items():
        path = AVATAR_DIR / f"{stem}__{cid}.png"
        if path.exists():
            continue
        try:
            path.write_bytes(pixel_art.render_character(cid, c.get("appearance") or c.get("background", "")))
        except Exception as e:
            print(f"⚠️ 头像生成失败 {cid}: {e}")


@app.get("/api/rooms")
async def list_rooms():
    return [r.meta() for r in ROOMS.values()]


def _evict_ended_rooms() -> int:
    """上限已满时腾位置：删无观众连接的已结束房间（最旧优先），返回腾出的间数。

    已结束房间只供查看/回放，存档仍在 saves/，可 /load 找回；腾位置只为
    让新局能开（2026-11-22：20 间全是已结束，建房 429 卡住整批重跑）。
    有观众在看的已结束房间不删；全是未打完时一间也腾不出。
    """
    evicted = 0
    for rid in list(ROOMS):
        if len(ROOMS) < MAX_ROOMS:
            break
        room = ROOMS[rid]
        if room.game.ws.phase == "end" and not room.conns:
            del ROOMS[rid]
            evicted += 1
    return evicted


# ---------------- 模型设置 ----------------
def _provider_record(pid: str) -> Optional[Dict]:
    """按 id 找厂家：内置百炼或设置里的自定义厂家；找不到返回 None。"""
    if pid in providers.BUILTIN_PROVIDERS:
        return dict(providers.BUILTIN_PROVIDERS[pid])
    for p in (model_settings.load_settings().get("providers") or []):
        if p.get("id") == pid:
            return dict(p)
    return None


def _any_room_auto_running() -> bool:
    return any(r.auto_running() for r in ROOMS.values())


@app.get("/api/model-settings")
async def get_model_settings():
    """读当前配置（+ 建议值、厂家列表、常用模型；不含任何 key）。"""
    return model_settings.public_settings(model_settings.load_settings())


@app.post("/api/model-settings")
async def save_model_settings(request: Request):
    """保存配置：先校验，全部合法才落盘并应用到进程配置。

    对局进行中拒绝（409）：改完只对新开的局生效，已开的局用建房快照。
    """
    if _any_room_auto_running():
        raise HTTPException(
            409, "有对局正在进行，改模型设置请等对局结束（改完只对新开的局生效）")
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "请求体不是合法 JSON")
    try:
        cleaned = model_settings.save_settings(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    llm.configure_agents(cleaned)
    return model_settings.public_settings(cleaned)


class _ModelTestIn(BaseModel):
    provider: str = Field("dashscope", max_length=64)
    model: str = Field("", max_length=128)


@app.post("/api/model-settings/test")
async def test_model_setting(body: _ModelTestIn):
    """用选定模型做一次真实小调用验证；通不过不保存（前端保存前先调这个）。"""
    rec = _provider_record(body.provider)
    if not rec:
        raise HTTPException(404, f"没有这个厂家：{body.provider}")
    try:
        return await providers.test_model(rec, body.model)
    except providers.ProviderError as e:
        raise HTTPException(400, str(e))


@app.get("/api/providers")
async def list_providers():
    return model_settings.public_settings(
        model_settings.load_settings())["providers"]


@app.post("/api/providers")
async def add_provider(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "请求体不是合法 JSON")
    try:
        rec = providers.validate_provider(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    settings = model_settings.load_settings()
    if rec["id"] in providers.BUILTIN_PROVIDERS or any(
            p.get("id") == rec["id"] for p in settings.get("providers") or []):
        raise HTTPException(400, f"厂家 id 已存在：{rec['id']}")
    settings["providers"] = list(settings.get("providers") or []) + [rec]
    try:
        cleaned = model_settings.save_settings(settings)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return model_settings.public_settings(cleaned)["providers"]


@app.delete("/api/providers/{pid}")
async def delete_provider(pid: str):
    if pid in providers.BUILTIN_PROVIDERS:
        raise HTTPException(400, "内置厂家不能删除")
    settings = model_settings.load_settings()
    kept = [p for p in (settings.get("providers") or []) if p.get("id") != pid]
    if len(kept) == len(settings.get("providers") or []):
        raise HTTPException(404, f"没有这个厂家：{pid}")
    # 正在被任何 agent 行使用的厂家不许删，避免配置悬空
    used = set()
    for prof in (settings.get("agents") or {}).values():
        if isinstance(prof, dict) and prof.get("provider"):
            used.add(prof["provider"])
    for row in (settings.get("player_rows") or []):
        if isinstance(row, dict) and row.get("provider"):
            used.add(row["provider"])
    if pid in used:
        raise HTTPException(400, f"厂家 {pid} 正被 agent 配置使用，先改模型再删")
    settings["providers"] = kept
    try:
        cleaned = model_settings.save_settings(settings)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return model_settings.public_settings(cleaned)["providers"]


@app.get("/api/providers/{pid}/models")
async def list_provider_models(pid: str):
    """服务端实时拉取该厂家的模型列表（key 不出服务端）。"""
    rec = _provider_record(pid)
    if not rec:
        raise HTTPException(404, f"没有这个厂家：{pid}")
    try:
        models = await providers.fetch_models(rec)
    except providers.ProviderError as e:
        raise HTTPException(400, str(e))
    return {"provider": pid, "models": models}


@app.post("/api/rooms")
async def create_room(body: CreateRoomIn):
    if len(ROOMS) >= MAX_ROOMS:
        _evict_ended_rooms()
    if len(ROOMS) >= MAX_ROOMS:
        raise HTTPException(429, f"房间数已达上限 {MAX_ROOMS}")
    if (body.game_type or "murder") == "clocktower":
        # 血染钟楼：按配置生成剧本 YAML（不走 script/script_id），角色随机发牌
        cfg, errs = clocktower.validate_config(body.clocktower_config or {})
        if errs:
            raise HTTPException(400, "血染钟楼配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        cdir = BASE_DIR / "clocktower_rooms"
        cdir.mkdir(parents=True, exist_ok=True)
        yaml_text = clocktower.build_clocktower_yaml(cfg)
        ypath = cdir / f"{rid}.yaml"
        ypath.write_text(yaml_text, encoding="utf-8")
        issues = script_check.check_file(ypath)
        errs2 = [str(i) for i in issues if i.level == "error"]
        if errs2:
            raise HTTPException(400, "血染钟楼剧本校验未通过：" + "；".join(errs2))
        # 用 YAML 里带 roles/grimoire 的完整配置（validate_config 的 cfg
        # 没有 roles，夜晚认身份靠它；直接拿生成结果，不再拼一次）。
        full_cfg = (yaml.safe_load(yaml_text) or {}).get("meta", {}).get(
            "clocktower_config") or cfg
        room = Room(rid, ypath, body.player_name, clocktower_config=full_cfg)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "clocktower", "clocktower_config": cfg}

    if (body.game_type or "murder") == "werewolf":
        # 角色23杀：按配置生成剧本 YAML（不走 script/script_id），角色动态发牌
        cfg, errs = werewolf.validate_config(body.werewolf_config or {})
        if errs:
            raise HTTPException(400, "角色23杀配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        wdir = BASE_DIR / "werewolf_rooms"
        wdir.mkdir(parents=True, exist_ok=True)
        yaml_text = werewolf.build_werewolf_yaml(cfg)
        ypath = wdir / f"{rid}.yaml"
        ypath.write_text(yaml_text, encoding="utf-8")
        issues = script_check.check_file(ypath)
        errs2 = [str(i) for i in issues if i.level == "error"]
        if errs2:
            raise HTTPException(400, "角色23杀剧本校验未通过：" + "；".join(errs2))
        # 用 YAML 里带 roles 的完整配置（validate_config 的 cfg 没有 roles，
        # 夜晚认身份靠它；直接拿生成结果，不再拼一次）。
        full_cfg = (yaml.safe_load(yaml_text) or {}).get("meta", {}).get(
            "werewolf_config") or cfg
        room = Room(rid, ypath, body.player_name, werewolf_config=full_cfg)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "werewolf", "werewolf_config": cfg}

    if (body.game_type or "murder") == "zhajinhua":
        # 炸金花：独立规则引擎（zhajinhua.py），不走剧本/Game 引擎；
        # 配置落 zhajinhua_rooms/{rid}.yaml 只做记录，事件转录同目录 jsonl。
        cfg, errs = zhajinhua.validate_config(body.zhajinhua_config or {})
        if errs:
            raise HTTPException(400, "炸金花配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        zdir = BASE_DIR / "zhajinhua_rooms"
        zdir.mkdir(parents=True, exist_ok=True)
        (zdir / f"{rid}.yaml").write_text(
            zhajinhua.build_config_yaml(cfg), encoding="utf-8")
        room = ZhajinhuaRoom(rid, cfg, body.player_name)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "zhajinhua", "zhajinhua_config": cfg}

    if (body.game_type or "murder") == "paodekuai":
        # 跑得快：独立规则引擎（paodekuai.py + card_combos.py），不走
        # 剧本/Game 引擎；配置落 paodekuai_rooms/{rid}.yaml 只做记录，
        # 事件转录同目录 jsonl。
        cfg, errs = paodekuai.validate_config(body.paodekuai_config or {})
        if errs:
            raise HTTPException(400, "跑得快配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        pdir = BASE_DIR / "paodekuai_rooms"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / f"{rid}.yaml").write_text(
            paodekuai.build_config_yaml(cfg), encoding="utf-8")
        room = PaodekuaiRoom(rid, cfg, body.player_name)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "paodekuai", "paodekuai_config": cfg}

    if (body.game_type or "murder") == "doudizhu":
        # 斗地主：独立规则引擎（doudizhu.py + card_combos.py 斗地主
        # 口径），不走剧本/Game 引擎；配置落 doudizhu_rooms/{rid}.yaml
        # 只做记录，事件转录同目录 jsonl。
        cfg, errs = doudizhu.validate_config(body.doudizhu_config or {})
        if errs:
            raise HTTPException(400, "斗地主配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        ddir = BASE_DIR / "doudizhu_rooms"
        ddir.mkdir(parents=True, exist_ok=True)
        (ddir / f"{rid}.yaml").write_text(
            doudizhu.build_config_yaml(cfg), encoding="utf-8")
        room = DoudizhuRoom(rid, cfg, body.player_name)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "doudizhu", "doudizhu_config": cfg}

    if (body.game_type or "murder") == "texas":
        # 德州扑克：独立规则引擎（texas.py），不走剧本/Game 引擎；
        # 配置落 texas_rooms/{rid}.yaml 只做记录，事件转录同目录 jsonl。
        cfg, errs = texas.validate_config(body.texas_config or {})
        if errs:
            raise HTTPException(400, "德州配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        tdir = BASE_DIR / "texas_rooms"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / f"{rid}.yaml").write_text(
            texas.build_config_yaml(cfg), encoding="utf-8")
        room = TexasRoom(rid, cfg, body.player_name)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "texas", "texas_config": cfg}

    if (body.game_type or "murder") == "mahjong":
        # 麻将（四川血战到底）：独立规则引擎（mahjong.py），不走
        # 剧本/Game 引擎；配置落 mahjong_rooms/{rid}.yaml 只做记录，
        # 事件转录同目录 jsonl。
        cfg, errs = mahjong.validate_config(body.mahjong_config or {})
        if errs:
            raise HTTPException(400, "麻将配置不合法：" + "；".join(errs))
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        mdir = BASE_DIR / "mahjong_rooms"
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / f"{rid}.yaml").write_text(
            mahjong.build_config_yaml(cfg), encoding="utf-8")
        room = MahjongRoom(rid, cfg, body.player_name)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "mahjong", "mahjong_config": cfg}

    if body.script_id:
        # 数据库剧本（裁判编排模式）
        st = DIRECTOR_DB.get_script(body.script_id)
        if not st:
            raise HTTPException(404, f"数据库里没有剧本：{body.script_id}")
        if st.get("status") != "confirmed":
            raise HTTPException(400,
                                f"剧本 {body.script_id} 尚未确认生效，请先在「编译与确认」里确认")
        rid = secrets.token_hex(4)
        while rid in ROOMS:
            rid = secrets.token_hex(4)
        room = Room(rid, None, body.player_name, script_id=body.script_id)
        ROOMS[rid] = room
        return {"room": rid, "token": room.token, "meta": room.meta(),
                "source": "db", "script_id": body.script_id}

    script = (BASE_DIR / body.script).resolve()
    if BASE_DIR not in script.parents or not script.exists():
        raise HTTPException(400, f"剧本不存在：{body.script}")
    issues = script_check.check_file(script)
    errs = [str(i) for i in issues if i.level == "error"]
    if errs:
        raise HTTPException(400, "剧本校验未通过：" + "；".join(errs))

    rid = secrets.token_hex(4)
    while rid in ROOMS:
        rid = secrets.token_hex(4)
    room = Room(rid, script, body.player_name)
    ROOMS[rid] = room
    return {"room": rid, "token": room.token, "meta": room.meta()}


@app.get("/api/rooms/{rid}")
async def get_room(rid: str):
    room = ROOMS.get(rid)
    if not room:
        raise HTTPException(404, "房间不存在")
    return room.meta()


@app.get("/api/rooms/{rid}/role/{cid}")
async def role_detail(rid: str, cid: str):
    """某个角色的推理时间线、个人关系图谱、任务、投票。"""
    room = ROOMS.get(rid)
    if not room:
        raise HTTPException(404, "房间不存在")
    if isinstance(room, (ZhajinhuaRoom, PaodekuaiRoom, DoudizhuRoom, TexasRoom, MahjongRoom)):
        raise HTTPException(400, "棋牌座位没有角色详情")
    ws = room.game.ws
    if cid not in ws.agents:
        raise HTTPException(404, f"没有角色 {cid}")
    owner = room.game.player_of(cid) or cid
    nodes, edges = ws.graph_view(owner)
    return {
        "id": cid,
        "name": ws.agents[cid]["name"],
        "appearance": ws.agents[cid].get("appearance", ""),
        "goals": ws.agents[cid].get("goals") or [],
        "clues": [clue_payload(ws, x) for x in ws.bag_of(owner) if x in ws.clues],
        "rules": ws.rules,
        "thoughts": ws.thoughts_of(cid),
        "pressure": ws.pressure(cid),
        "vote": ws.votes.get(cid),
        "graph": {
            "nodes": [{"id": n.node_id, "label": n.name, "type": n.node_type}
                      for n in nodes],
            "edges": [{"s": e.source, "t": e.target, "rel": e.rel_type}
                      for e in edges],
        },
    }


@app.post("/api/rooms/{rid}/auto")
async def start_auto(rid: str, body: AutoIn):
    room = ROOMS.get(rid)
    if not room:
        raise HTTPException(404, "房间不存在")
    if isinstance(room, (ZhajinhuaRoom, PaodekuaiRoom, DoudizhuRoom, TexasRoom, MahjongRoom)):
        cfg_room = (room.zhajinhua_config or room.paodekuai_config
                    or room.doudizhu_config or room.texas_config
                    or room.mahjong_config)
        started = await room.start_auto(delay=body.delay)
        if not started:
            raise HTTPException(409, "棋牌系列已经在跑或已结束")
        return {"started": True, "rounds": cfg_room["hands"],
                "script_rounds": cfg_room["hands"],
                "by_script": True, "max_calls": 0, "density": {}}
    if room.mode != "auto":
        raise HTTPException(400, f"这个房间是 {room.mode} 模式，剧本需要 meta.mode: auto")
    effective = room.effective_rounds(body.rounds)
    started = await room.start_auto(
        body.rounds, body.delay,
        chat_rounds=body.chat_rounds, search_times=body.search_times,
        private_time_limit=body.private_time_limit, ask_times=body.ask_times,
        round_time_limit=body.round_time_limit)
    if not started:
        raise HTTPException(409, "自动对局已经在跑了")
    return {"started": True, "rounds": effective,
            "script_rounds": room.game.ws.recommended_rounds(),
            "by_script": body.rounds <= 0,
            "max_calls": room.auto.max_calls if room.auto else 1000,
            "density": {"chat_rounds": body.chat_rounds,
                        "search_times": body.search_times,
                        "private_time_limit": body.private_time_limit,
                        "ask_times": body.ask_times,
                        "round_time_limit": body.round_time_limit}}


@app.post("/api/rooms/{rid}/save")
async def save_room(rid: str):
    room = ROOMS.get(rid)
    if not room:
        raise HTTPException(404, "房间不存在")
    if isinstance(room, (ZhajinhuaRoom, PaodekuaiRoom, DoudizhuRoom, TexasRoom, MahjongRoom)):
        raise HTTPException(400, "棋牌房间不支持存档（转录在各自 *_rooms/ 目录）")
    p = room.game.save(f"saves/{rid}.json")
    return {"saved": str(p.relative_to(BASE_DIR))}


@app.post("/api/rooms/{rid}/load")
async def load_room(rid: str):
    room = ROOMS.get(rid)
    if not room:
        raise HTTPException(404, "房间不存在")
    if isinstance(room, (ZhajinhuaRoom, PaodekuaiRoom, DoudizhuRoom, TexasRoom, MahjongRoom)):
        raise HTTPException(400, "棋牌房间不支持读档")
    p = BASE_DIR / "saves" / f"{rid}.json"
    if not p.exists():
        raise HTTPException(404, "没有这个房间的存档")
    async with room.lock:
        room.game = Game.load(p, out=room._enqueue)
    await room.reload_clients()
    await room.broadcast_all("✅ 已读档，接着上一局继续", "system")
    return {"loaded": str(p.relative_to(BASE_DIR)), "meta": room.meta()}


class ScriptIn(BaseModel):
    name: str = Field(..., max_length=60, description="文件名，如 my_story.yaml")
    content: str = Field(..., description="YAML 文本")


def safe_script_name(name: str) -> str:
    n = (name or "script").strip() or "script"
    if not n.endswith((".yaml", ".yml")):
        n += ".yaml"
    n = "".join(ch for ch in n if ch.isalnum() or ch in "._-")
    if not n.endswith((".yaml", ".yml")):
        n += ".yaml"
    return n


@app.post("/api/scripts/upload")
async def upload_script(body: ScriptIn):
    safe = safe_script_name(body.name)
    path = BASE_DIR / safe
    if BASE_DIR not in path.resolve().parents:
        raise HTTPException(400, "文件名不合法")
    try:
        parsed = yaml.safe_load(body.content)
    except yaml.YAMLError as e:
        raise HTTPException(400, f"YAML 解析失败：{e}")
    if not isinstance(parsed, dict):
        raise HTTPException(400, "剧本必须是 YAML 映射结构")
    path.write_text(body.content, encoding="utf-8")
    issues = script_check.validate_script(parsed)
    errs = [str(i) for i in issues if i.level == "error"]
    warns = [str(i) for i in issues if i.level == "warn"]
    return {"name": safe, "ok": not errs, "errors": errs, "warnings": warns}


class AssetIn(BaseModel):
    name: str = Field("pasted", max_length=120)
    data_url: Optional[str] = Field(None, description="data:image/png;base64,...")
    data_b64: Optional[str] = Field(None, description="裸 base64，需配 mime")
    mime: Optional[str] = None
    text: Optional[str] = Field(None, description="纯文本文档正文")


@app.post("/api/assets")
async def upload_asset(body: AssetIn):
    """粘贴/上传的图片、音频、文档统一入库，返回 id 供剧本 media 引用。"""
    try:
        if body.data_url:
            meta = await asyncio.to_thread(media_store.add_data_url, body.name, body.data_url)
        elif body.data_b64:
            raw = base64.b64decode(body.data_b64)
            meta = await asyncio.to_thread(media_store.add_bytes, body.name, raw, body.mime)
        elif body.text:
            meta = await asyncio.to_thread(media_store.add_text, body.name, body.text)
        else:
            raise HTTPException(400, "data_url / data_b64 / text 至少给一个")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"素材入库失败：{type(e).__name__}: {e}")
    return meta


@app.post("/api/assets/upload")
async def upload_asset_raw(request: Request, name: str = "pasted", mime: str = ""):
    """二进制直传：文件原样 POST，不经 base64/JSON，避免批量图片撑爆请求体。

    前端拖入多张图时走这个端点；body 是原始字节，name/mime 放查询参数。
    """
    raw = await request.body()
    if not raw:
        raise HTTPException(400, "空文件")
    try:
        meta = await asyncio.to_thread(media_store.add_bytes, name, raw, mime or None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"素材入库失败：{type(e).__name__}: {e}")
    return meta


@app.get("/api/assets")
async def list_assets():
    return {"assets": media_store.all()}


# ---------------- 裁判制卡：线索卡拼图分割 ----------------
class SplitIn(BaseModel):
    name: str = Field("card_sheet.jpg", max_length=120)
    data_url: Optional[str] = None          # 直接粘贴的整张拼图
    data_b64: Optional[str] = None
    asset_id: Optional[str] = None         # 已上传的图片素材 id
    use_vl: bool = True                    # 关掉就只切图、不读卡面文字
    rows: Optional[int] = Field(None, ge=1, le=12)
    cols: Optional[int] = Field(None, ge=1, le=12)
    orientation: str = "auto"              # auto / none / cw90 / ccw90 / 180
    register: bool = True                  # 每张卡单独入库
    base_yaml: str = ""                    # 编辑框里的剧本，用于合并与取角色 id
    holder_ids: List[str] = Field(default_factory=list)


def _sheet_bytes(body: SplitIn) -> tuple:
    if body.asset_id:
        return card_split.read_asset_sheet(body.asset_id)
    if body.data_url:
        m = re.match(r"^data:([^;,]+)?(;base64)?,(.*)$", body.data_url.strip(), re.S)
        if not m:
            raise HTTPException(400, "不是合法的 data URL")
        raw = (base64.b64decode(m.group(3), validate=False) if m.group(2)
               else unquote_to_bytes(m.group(3)))
        return raw, body.name
    if body.data_b64:
        return base64.b64decode(body.data_b64, validate=False), body.name
    raise HTTPException(400, "data_url / data_b64 / asset_id 至少给一个")


@app.post("/api/cards/split")
async def split_cards(body: SplitIn):
    """一张图里多张卡 → 每张独立素材 + 独立线索 + DM 发放计划。"""
    data, name = await asyncio.to_thread(_sheet_bytes, body)
    holders = list(body.holder_ids)
    if not holders and body.base_yaml.strip():
        try:
            parsed = yaml.safe_load(body.base_yaml) or {}
            holders = list((parsed.get("characters") or {}).keys())
        except Exception:
            pass
    grid = (body.rows, body.cols) if body.rows and body.cols else None
    try:
        result = await card_split.split_sheet(
            data, name=name, use_vl=body.use_vl, grid=grid,
            orientation=body.orientation, register=body.register,
            base_yaml=body.base_yaml, holder_ids=holders)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"制卡失败：{type(e).__name__}: {e}")
    rb.adjudicate(rb.event("referee", "ingest",
                           f"分割线索卡拼图：{result['count']} 张，内部卡 {result['internal_count']} 张",
                           actor_role="referee"))
    return result


# ---------------- Word / 文本 → 逐条线索裁切 ----------------
class DocSplitIn(BaseModel):
    asset_id: Optional[str] = None          # 已上传的 doc/txt 素材 id
    text: Optional[str] = None              # 或直接贴文本
    id_prefix: str = Field("clue", max_length=20)
    header: str = ""                        # PDF 页眉（如「爱幼妇产医院」），裁切前剥掉
    skip_flow: bool = True                  # 跳过主持人流程说明，只留真线索
    base_yaml: str = ""                     # 编辑框剧本：预览时用于提示已有线索
    import_to: Optional[str] = None         # 目标剧本文件名；给了就写回该文件
    replace: bool = False                   # True=整段替换 clues，False=合并覆盖


def _doc_text(body: DocSplitIn) -> str:
    if body.asset_id:
        m = media_store.get(body.asset_id)
        if not m:
            raise HTTPException(404, f"素材不存在：{body.asset_id}")
        if m.get("kind") != "doc" and not m.get("text"):
            raise HTTPException(400, "该素材不是文档，无法按文字裁切；请用图片切卡")
        return m.get("text") or ""
    if body.text and body.text.strip():
        return body.text
    raise HTTPException(400, "asset_id / text 至少给一个")


@app.post("/api/clues/split-doc")
async def split_doc_clues(body: DocSplitIn):
    """Word/PDF/文本里的线索逐条裁切；自动识别编号或阶段格式；可选写回剧本。"""
    text = _doc_text(body)
    # 自动检测格式（numbered=批次+编号 / stage=第N阶段来源:内容）
    fmt, clues = doc_clue_split.split_doc_auto(
        text, id_prefix=body.id_prefix, header=body.header or None)
    # skip_flow 只在 stage 格式生效（流程说明是该格式特有）
    if fmt == "stage" and not body.skip_flow:
        clues = doc_clue_split.split_by_stage(
            text, id_prefix=body.id_prefix, header=body.header or None, skip_flow=False)
    if not clues:
        raise HTTPException(400,
                            "没识别到线索。支持两种格式：①『第一批次』+『1、2、3、』编号；"
                            "②『第一阶段陈杰办公室:线索内容』阶段来源式")
    camps = [cid for cid, c in clues.items() if c.get("camp_change")]
    result = {
        "format": fmt,
        "count": len(clues),
        "camp_count": len(camps),
        "camp_ids": camps,
        "batches": {},
        "clues": clues,
        "imported": False,
    }
    from collections import Counter
    result["batches"] = {
        str(r): n for r, n in sorted(
            Counter((c.get("dm") or {}).get("round") for c in clues.values()).items(),
            key=lambda x: (x[0] is None, x[0]))
    }
    # 写回剧本文件
    if body.import_to:
        scripts_dir = BASE_DIR
        target = (scripts_dir / body.import_to).resolve()
        if scripts_dir not in target.parents:
            raise HTTPException(400, "目标剧本必须在项目目录内")
        if not target.exists():
            raise HTTPException(404, f"剧本不存在：{body.import_to}")
        import shutil
        shutil.copy2(target, target.with_suffix(target.suffix + ".bak"))
        base = target.read_text(encoding="utf-8")
        merged = doc_clue_split.merge_yaml(base, clues, replace=body.replace)
        target.write_text(merged, encoding="utf-8")
        result["imported"] = True
        result["script"] = body.import_to
        result["backup"] = target.with_suffix(target.suffix + ".bak").name
        # 写回后校验，仅供提示（不回滚，已留 .bak）
        try:
            issues = script_check.validate_script(yaml.safe_load(merged) or {})
            errs = [str(getattr(i, "msg", i)) for i in issues
                    if script_check.has_error([i])]
            if errs:
                result["warnings"] = errs
        except Exception:
            pass
    rb.adjudicate(rb.event("referee", "ingest",
                           f"Word 线索裁切：{result['count']} 条，阵营卡 {result['camp_count']} 张"
                           + ("（已导入剧本）" if result["imported"] else ""),
                           actor_role="referee"))
    return result


# ---------------- 裁判台：可训练规则库 ----------------
# 令牌优先级：环境变量 > 已存在的文件 > 新生成。
# 复用文件里的值，重启后主持人不必重新读令牌。
_TOKEN_FILE = BASE_DIR / "referee_token.txt"
_ENV_TOKEN = os.getenv("MM_REFEREE_TOKEN")
if _ENV_TOKEN:
    REFEREE_TOKEN = _ENV_TOKEN
elif _TOKEN_FILE.exists() and _TOKEN_FILE.read_text(encoding="utf-8").strip():
    REFEREE_TOKEN = _TOKEN_FILE.read_text(encoding="utf-8").strip()
else:
    REFEREE_TOKEN = secrets.token_urlsafe(18)
_TOKEN_FILE.write_text(REFEREE_TOKEN, encoding="utf-8")


@app.get("/api/referee/rules")
async def referee_rules():
    return {"stats": rb.stats(), "rules": rb.BOOK.rules(False)}


@app.get("/api/referee/skill")
async def referee_skill():
    return {"path": str(rb.SKILL_PATH), "content": rb.constitution()}


@app.get("/api/referee/cases")
async def referee_cases(limit: int = 100):
    return {"cases": rb.CASES.all(max(1, min(limit, 500))), "stats": rb.stats()}


class LearnIn(BaseModel):
    case_id: str
    approver: str = ""
    title: str = ""
    patterns: List[str] = Field(default_factory=list)
    verdict: str = "deny"
    category: str = "anti_cheat"
    channels: List[str] = Field(default_factory=list)
    action: str = "block_and_warn"
    message: str = "⛔【裁判】该行为触发新规则，已拦截。"


@app.post("/api/referee/learn")
async def referee_learn(body: LearnIn):
    """判例 → 规则草案 →（高危需裁判长批准）→ 写回 SKILL.md。"""
    try:
        out = rb.learn_from_case(
            body.case_id, approver=body.approver, title=body.title or None,
            patterns=body.patterns or None, verdict=body.verdict,
            category=body.category, channels=body.channels or None,
            action=body.action, message=body.message)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, **out, "stats": rb.stats()}


class ApproveIn(BaseModel):
    rule: Dict
    approver: str = "裁判长"


@app.post("/api/referee/approve")
async def referee_approve(body: ApproveIn):
    try:
        rule = rb.approve_rule(body.rule, approver=body.approver)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "rule": rule, "stats": rb.stats()}


@app.get("/api/referee/view/{rid}")
async def referee_view(rid: str, x_referee_token: str = Header("")):
    """裁判专用视图：私聊全文可见、玩家内部信息字段级脱敏。"""
    if x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "只有裁判能查看这个视图")
    room = ROOMS.get(rid)
    if not room:
        raise HTTPException(404, "房间不存在")
    return rb.referee_view(room.game.ws, room.game)


class IngestIn(BaseModel):
    name: str = Field("pasted.yaml", max_length=60)
    text: str = Field("", description="粘贴的原始素材文本")
    assets: List[str] = Field(default_factory=list, description="已上传的素材 id")


INGEST_SYS = """你是剧本杀编剧兼裁判长。把用户给的杂乱素材（DM 手册、角色本、线索表、图片/音频/文档）整理成一份可以直接开局的 YAML 剧本。

只输出 YAML 本体，不要 markdown 代码块，不要任何解释。

必须严格使用下面的结构（不要新增顶层字段）：
meta:
  name: 剧本名
  mode: auto
  desc: 一句话
  rules: {requests_per_round: 1, max_private_clues: 3, hide_rounds: 1}
  phase_lines: {read: ..., search: ..., public_chat: ..., private_chat: ..., vote: ...}
characters:
  <英文id>:
    name: 中文名
    identity: killer 或 civilian
    background: 一句话身份
    secret: 他拼命想瞒住的事
    appearance: 一句话外貌（年龄/发型/衣着/特征）
    alibi: 对外的不在场证明
    script: |
      这个角色知道的全部内情，用第二人称写
    goals: [两个个人任务]
clues:
  <英文id>:
    name: 线索名
    place: 能搜到的地点
    desc: 一句话
    vis: public 或 must_public 或 private
    holder: <角色id>
    dm: {round: 1, phase: search, to: all}
    media: [素材id]
    doc: |
      文档正文
    requestable: true
acts:
  - act_id: act1
    title: 第一幕·...
    unlock: {phase: read}
    text: |
      幕间旁白
endings:
  catch_killer: {title: ..., text: ...}
  miss_killer: {title: ..., text: ...}

分配规则（你作为裁判必须做，不能把所有线索都丢进公池）：
- 至少 2 条写 holder：只有某个角色本来就知道的事，vis 用 private。
- 至少 3 条写 dm 计划：现场物证用 to: all + vis: public；只给某人的用 to: <角色id> + vis: must_public。
- 至少 2 条写 dm: {on_request: true} 且 requestable: true：只有玩家主动问 DM 才会给的线索。
- media 里的素材 id 必须来自【素材清单】，按文件名和正文节选挂到最相关的线索上；实在挂不上就单开一条「未归类素材」线索。
- 每条线索的 place 尽量分散，不要全堆在同一个房间。
- 至少 4 个角色；凶手 1~3 个，与素材一致；多凶手时 endings 用 catch_some / miss_all。
- acts 至少 3 幕：第一幕 read，第二幕 search，第三幕 public_chat 或 vote；每幕写 2~4 行旁白。
- 同一份素材只挂到一条线索上，不要重复引用。"""


def strip_yaml(raw: str) -> str:
    t = (raw or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1]
        if t.rstrip().endswith("```"):
            t = t.rsplit("```", 1)[0]
    i = t.find("meta:")
    if i > 0:
        t = t[i:]
    return t.strip()


@app.post("/api/scripts/ingest")
async def ingest_script(body: IngestIn):
    """杂乱素材 -> 结构化 YAML。裁判在这里完成线索分配。"""
    assets = media_store.resolve(body.assets)
    if not body.text.strip() and not assets:
        raise HTTPException(400, "先贴点东西进来（文字、图片、音频或文档）")
    lines: List[str] = []
    for a in assets:
        line = f"- {a.get('id')} {a.get('kind')}《{a.get('name')}》"
        if a.get("missing"):
            line += "（缺失）"
        elif a.get("excerpt"):
            excerpt = a["excerpt"][:1200].strip().replace("\n", "\n  ")
            line += f"\n  内容节选：{excerpt}"
        lines.append(line)
    listing = "\n".join(lines) or "（无）"
    # 注意：循环里不要复用参数名 body，否则这里 body.text 会变成 str 而报 AttributeError
    user_text = f"【素材清单】\n{listing}\n\n【原始材料】\n{(body.text or '')[:14000]}"
    try:
        raw = await llm.do_compose(INGEST_SYS, user_text)
    except Exception as e:
        raise HTTPException(502, f"模型调用失败：{type(e).__name__}: {e}")

    text = strip_yaml(raw)
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise HTTPException(422, f"模型输出的 YAML 解析失败：{e}")
    if not isinstance(parsed, dict):
        raise HTTPException(422, "模型没有输出 YAML 映射结构")

    issues = script_check.validate_script(parsed)
    errs = [str(i) for i in issues if i.level == "error"]
    warns = [str(i) for i in issues if i.level == "warn"]
    name = None
    if not errs:
        name = safe_script_name(body.name)
        (BASE_DIR / name).write_text(text, encoding="utf-8")
    return {"ok": not errs, "name": name, "yaml": text,
            "errors": errs, "warnings": warns}


@app.get("/api/scripts")
async def list_scripts():
    """只列真正的剧本：规则库等普通 YAML 不该出现在建房下拉里。

    scripts 仍是根目录下通过校验的 YAML 文件名列表（保持向后兼容）；
    db_scripts 是数据库里已确认的剧本（script_id/中文名/source_file），
    供建房下拉框优先展示——没有 YAML 文件的已确认剧本（如示例剧本 A）
    也能从这里选到。
    """
    names = []
    for p in sorted(BASE_DIR.glob("*.yaml")):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if isinstance(d, dict) and "meta" in d and "characters" in d and "clues" in d:
            names.append(p.name)
    db_scripts = [
        {"script_id": s["id"], "name": s["name"],
         "source_file": s.get("source_file")}
        for s in DIRECTOR_DB.list_scripts(status="confirmed")
    ]
    return {"scripts": names, "db_scripts": db_scripts}


@app.post("/api/scripts/validate")
async def validate_script(body: CreateRoomIn):
    script = (BASE_DIR / body.script).resolve()
    if BASE_DIR not in script.parents or not script.exists():
        raise HTTPException(400, "剧本不存在")
    issues = script_check.check_file(script)
    return {
        "ok": not script_check.has_error(issues),
        "issues": [{"level": i.level, "where": i.where, "msg": i.msg} for i in issues],
    }


# ---------------- WebSocket ----------------
@app.websocket("/ws/{rid}")
async def ws_room(ws: WebSocket, rid: str, player: str = "player", token: str = ""):
    room = ROOMS.get(rid)
    if not room:
        await ws.close(code=4404, reason="房间不存在")
        return
    if token != room.token:
        await ws.close(code=4403, reason="token 不对")
        return

    await ws.accept()
    room.conns[player] = ws
    had_role = room.game.role_of(player)
    role = room.auto_seat(player)
    role_name = room.game.ws.agents[role]["name"] if role else None
    await ws.send_json({
        "type": "hello",
        "room": rid,
        "player": player,
        "role": role,
        "role_name": role_name,
        "is_spectator": role is None,
        "seq": len(room.game.log),
        "history": room.game.drain(0, player),
        "meta": room.meta(),
    })
    if had_role:
        pass   # 重连不刷屏
    elif role:
        await room.broadcast_all(f"👋 {player} 进入房间，扮演「{role_name}」", "system")
    elif player not in room.seen:
        await room.broadcast_all(f"👀 {player} 进来旁观", "system")
    room.seen.add(player)

    try:
        while True:
            raw = await ws.receive_text()
            try:
                payload = json.loads(raw)
            except Exception:
                await ws.send_json({"type": "error", "message": "不是合法 JSON"})
                continue
            if payload.get("type") == "ping":
                await ws.send_json({"type": "pong"})
                continue
            try:
                resp = await room.handle(payload, player)
            except Exception as e:
                resp = {"type": "error", "message": f"{type(e).__name__}: {e}"}
            await ws.send_json(resp)
    except WebSocketDisconnect:
        pass
    finally:
        room.conns.pop(player, None)


# ---------------- 测试页 ----------------
WEB_DIR = BASE_DIR / "web"
media_store.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
# 先挂 /assets/media：素材目录可以被环境变量指到别处（测试用），仍能正常访问
app.mount("/assets/media", StaticFiles(directory=media_store.MEDIA_DIR), name="media")
if WEB_DIR.exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")


@app.get("/")
async def index():
    page = WEB_DIR / "index.html"
    if not page.exists():
        raise HTTPException(500, "前端文件缺失：web/index.html")
    return FileResponse(page)


# ---------------- 管理循环（只读） ----------------
# 管理页只展示报修、补丁历史、每局指标；不提供部署操作。
# 部署由循环驱动在关卡通过后执行（见 admin_loop/LOOP.md）。

@app.get("/admin")
async def admin_page():
    page = WEB_DIR / "admin.html"
    if not page.exists():
        raise HTTPException(500, "前端文件缺失：web/admin.html")
    return FileResponse(page)


@app.get("/api/admin/reports")
async def admin_reports():
    from admin_loop import reports
    return reports.collect_reports()


@app.get("/api/admin/games")
async def admin_games():
    from admin_loop import metrics
    return metrics.list_games()


@app.get("/api/admin/patches")
async def admin_patches():
    import subprocess
    try:
        r = subprocess.run(
            ["git", "log", "--oneline", "-20"],
            cwd=str(BASE_DIR), capture_output=True, text=True, timeout=10)
        lines = ((r.stdout or "").strip().splitlines()
                 if r.returncode == 0 else [])
        return {"patches": lines,
                "error": None if r.returncode == 0 else (r.stderr or "git log 失败")}
    except Exception as e:
        return {"patches": [], "error": f"{type(e).__name__}: {e}"}


# ---------- Token / 费用看板（只读） ----------
def _live_usage_entries():
    """进行中的局：从内存读实时用量（打完读 stats 落盘值）。"""
    import usage_report
    live = []
    for rid, room in ROOMS.items():
        try:
            if getattr(room, "auto", None) is None:
                continue
            is_wolf = bool(getattr(room, "werewolf_config", None))
            is_ct = bool(getattr(room, "clocktower_config", None))
            is_zj = bool(getattr(room, "zhajinhua_config", None))
            is_pdk = bool(getattr(room, "paodekuai_config", None))
            is_ddz = bool(getattr(room, "doudizhu_config", None))
            is_tx = bool(getattr(room, "texas_config", None))
            is_mj = bool(getattr(room, "mahjong_config", None))
            live.append({
                "room": rid,
                "script_id": getattr(room, "script_id", None) or (
                    "mahjong" if is_mj else
                    ("texas" if is_tx else
                     ("doudizhu" if is_ddz else
                    ("paodekuai" if is_pdk else
                     ("zhajinhua" if is_zj else
                      ("clocktower" if is_ct else ("werewolf" if is_wolf else ""))))))),
                "game_type": ("mahjong" if is_mj else
                              ("texas" if is_tx else
                               ("doudizhu" if is_ddz else
                              ("paodekuai" if is_pdk else
                               ("zhajinhua" if is_zj else
                                ("clocktower" if is_ct
                                 else ("werewolf" if is_wolf else "murder"))))))),
                "ts": usage_report.fmt_ts(getattr(room, "created", 0)),
                "usage": room._live_model_usage(),
            })
        except Exception:
            continue
    return live


@app.get("/api/admin/usage/games")
async def admin_usage_games():
    import usage_report
    return usage_report.list_games(live=_live_usage_entries())


@app.get("/api/admin/usage/games/{rid}")
async def admin_usage_game(rid: str):
    import usage_report
    live = None
    for e in _live_usage_entries():
        if e["room"] == rid:
            live = e
            break
    d = usage_report.game_detail(room_id=rid, live=live)
    if d is None:
        raise HTTPException(404, "没有该局的用量记录")
    return d


@app.get("/api/admin/usage/pricing")
async def admin_usage_pricing():
    import pricing
    return pricing.price_table()


# ============================================================
# 裁判 Agent · 编排层（流程数据库 + 角色剧本按轮发放）
# ============================================================
DIRECTOR_DB = script_db.ScriptDB()


class CompileIn(BaseModel):
    script_id: str = Field(..., max_length=64)
    file: str = Field(..., max_length=200, description="项目内 YAML 文件名")


class GrantIn(BaseModel):
    script_id: str
    room_id: str
    round: int = Field(1, ge=1, le=99)
    roles: Optional[List[str]] = None       # 不给=全部角色
    role: Optional[str] = None              # 单个角色时用


class RoleScriptOCRIn(BaseModel):
    script_id: str
    role_id: str
    asset_id: str
    round_hint: int = Field(1, ge=1, le=99)


class ManualCompileIn(BaseModel):
    script_id: str = Field(..., max_length=64)
    asset_id: Optional[str] = None          # 手册素材（PDF/Word/文本）
    text: Optional[str] = None              # 或直接贴文本
    script_name: str = ""
    header: str = ""                        # PDF 页眉，裁线索前剥掉


@app.post("/api/director/compile-manual")
async def director_compile_manual(body: ManualCompileIn):
    """手册（PDF/Word/文本）→ 流程数据库：规则抽线索 + LLM 抽流程。"""
    if body.asset_id:
        m = media_store.get(body.asset_id)
        if not m:
            raise HTTPException(404, f"素材不存在：{body.asset_id}")
        text = m.get("text") or ""
        if not text.strip():
            raise HTTPException(400, "该素材没有可读文本（可能是扫描件）")
        source = m.get("name") or body.asset_id
    elif body.text and body.text.strip():
        text, source = body.text, "pasted"
    else:
        raise HTTPException(400, "asset_id / text 至少给一个")
    try:
        res = await manual_compiler.compile_manual(
            text, body.script_id, DIRECTOR_DB,
            script_name=body.script_name, source_file=source, header=body.header)
    except Exception as e:
        raise HTTPException(500, f"编译失败：{type(e).__name__}: {e}")
    if not res.get("ok"):
        raise HTTPException(400, res.get("reason") or "编译失败")
    return res


@app.get("/api/director/scripts")
async def director_scripts(tag: Optional[str] = None):
    """已编译进数据库的剧本列表（可按 tag 筛选）。"""
    return {"scripts": DIRECTOR_DB.list_scripts(tag=tag)}


class ConfirmLogsIn(BaseModel):
    script_id: str
    log_ids: Optional[List[int]] = None
    all: bool = False


@app.post("/api/director/confirm-logs")
async def director_confirm_logs(body: ConfirmLogsIn):
    """批量通过待确认日志（只把单条确认标记为已处理；整本"确认生效"仍走 /api/director/confirm）。"""
    if not DIRECTOR_DB.get_script(body.script_id):
        raise HTTPException(404, f"剧本不存在：{body.script_id}")
    resolved = DIRECTOR_DB.resolve_logs(body.script_id, log_ids=body.log_ids,
                                        all_confirm=body.all)
    remaining = DIRECTOR_DB.unresolved_confirm_count(body.script_id)
    return {"ok": True, "resolved": resolved, "remaining": remaining}


@app.post("/api/director/compile")
async def director_compile(body: CompileIn):
    """把 YAML 剧本编译进流程数据库（status=draft，需人工 confirm）。"""
    path = (BASE_DIR / body.file).resolve()
    if BASE_DIR not in path.parents:
        raise HTTPException(400, "剧本必须在项目目录内")
    if not path.exists():
        raise HTTPException(404, f"剧本不存在：{body.file}")
    ref = referee_director.RefereeDirector(DIRECTOR_DB, body.script_id)
    try:
        stats = await asyncio.to_thread(ref.compile_from_yaml, path)
    except Exception as e:
        raise HTTPException(500, f"编译失败：{type(e).__name__}: {e}")
    return {"ok": True, **stats}


@app.post("/api/director/confirm")
async def director_confirm(script_id: str, role_id: Optional[str] = None):
    """人工确认（AI 编译 + 人工确认）。"""
    ref = referee_director.RefereeDirector(DIRECTOR_DB, script_id)
    ok = ref.confirm(role_id)
    if not ok:
        raise HTTPException(404, f"剧本不存在：{script_id}")
    return {"ok": True, "script_id": script_id, "stats": ref.stats()}


@app.get("/api/director/scripts/{script_id}")
async def director_script_detail(script_id: str):
    """剧本数据库详情：步骤 / 线索 / 角色剧本 / 模块。"""
    if not DIRECTOR_DB.get_script(script_id):
        raise HTTPException(404, f"剧本不存在：{script_id}")
    return {
        "stats": DIRECTOR_DB.stats(script_id),
        "steps": DIRECTOR_DB.steps(script_id),
        "clues": DIRECTOR_DB.clues(script_id),
        "role_scripts": [
            {"role_id": r, "rounds": [x["round"] for x in DIRECTOR_DB.role_scripts_of(script_id, r)]}
            for r in DIRECTOR_DB.roles_with_scripts(script_id)
        ],
        "modules": DIRECTOR_DB.modules(script_id),
        "logs": DIRECTOR_DB.logs(script_id),
    }


@app.post("/api/director/role-script/ocr")
async def director_role_script_ocr(body: RoleScriptOCRIn):
    """角色剧本图片 → OCR → MD → 写入数据库（draft）。裁判专用写通道。"""
    m = media_store.get(body.asset_id)
    if not m:
        raise HTTPException(404, f"素材不存在：{body.asset_id}")
    if m.get("kind") != "image":
        raise HTTPException(400, "需要图片素材（角色剧本截图）")
    raw = media_store.read_bytes(body.asset_id) if hasattr(media_store, "read_bytes") else None
    if raw is None:
        raise HTTPException(500, "素材读取能力缺失")
    res = await role_script_ocr.import_role_image(
        DIRECTOR_DB, body.script_id, body.role_id, raw,
        round_hint=body.round_hint, source_asset_id=body.asset_id)
    if not res.get("ok"):
        raise HTTPException(500, f"OCR 失败：{res.get('error') or res.get('reason')}")
    return res


@app.post("/api/director/grant")
async def director_grant(body: GrantIn):
    """裁判命令 DM 发放角色剧本（写审计；未确认的剧本会被拒）。"""
    room = ROOMS.get(body.room_id)
    game = room.game if room else None
    ref = referee_director.RefereeDirector(
        DIRECTOR_DB, body.script_id, room_id=body.room_id, game=game)
    if body.role:
        res = ref.command_grant(body.role, body.round)
        if not res.get("ok"):
            raise HTTPException(400, res.get("reason"))
        return res
    return ref.command_grant_all(body.round, body.roles)


@app.get("/api/director/scores/{room_id}")
async def director_scores(room_id: str, x_referee_token: str = Header("")):
    """本局评分（仅主持人可见，需裁判令牌）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "评分仅主持人可见：需要裁判令牌")
    cards = DIRECTOR_DB.scores_of(room_id)
    for c in cards:
        c.pop("id", None)
    return {"room_id": room_id, "cards": cards, "count": len(cards),
            "weights": scorer.WEIGHTS}


@app.post("/api/director/scores/{room_id}/recompute")
async def director_scores_recompute(room_id: str, use_llm: bool = False,
                                    x_referee_token: str = Header("")):
    """手动重算评分（可选用 LLM 加评"角色扮演"）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "需要裁判令牌")
    room = ROOMS.get(room_id)
    if not room:
        raise HTTPException(404, "房间不存在")
    ws = room.game.ws
    if not (ws.result or {}).get("ending_key"):
        raise HTTPException(400, "本局还没结束，无法评分")
    report = await scorer.score_game(ws, ws.result, use_llm=use_llm)
    DIRECTOR_DB.save_scores(room_id, report["cards"],
                            script_id=room.script_id,
                            llm_used=report.get("llm_used", False))
    return {"ok": True, **report}


@app.get("/api/director/grants/{room_id}")
async def director_grants(room_id: str):
    """发放审计：谁在何时把哪轮剧本发给了谁。"""
    return {"room_id": room_id, "grants": DIRECTOR_DB.grants(room_id)}


@app.get("/api/director/player/{room_id}/{role_id}")
async def director_player_scripts(room_id: str, role_id: str,
                                 script_id: str = "",
                                 x_referee_token: str = Header("")):
    """【裁判/主持人视角】查看某玩家已发放到第几轮（不含正文）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "需要裁判令牌")
    return {"room_id": room_id, "role_id": role_id,
            "granted_rounds": DIRECTOR_DB.granted_rounds(room_id, role_id)}


# ---------------- 模块化调度：配置即架构 ----------------
class ModuleIn(BaseModel):
    enabled: Optional[bool] = None
    params: Dict = Field(default_factory=dict)
    model: Optional[str] = None


@app.get("/api/director/modules/{script_id}")
async def director_modules(script_id: str):
    """模块注册表 + 该剧本当前配置（前端据此渲染开关与参数）。"""
    if not DIRECTOR_DB.get_script(script_id):
        raise HTTPException(404, f"剧本不存在：{script_id}")
    mods = modules.resolve(DIRECTOR_DB, script_id)
    return {
        "script_id": script_id,
        "registry": modules.registry(),
        "modules": {
            mid: {"enabled": m["enabled"], "params": m["params"],
                  "model": m["model"]}
            for mid, m in mods.items()
        },
        "settings": modules.settings(DIRECTOR_DB, script_id),
    }


@app.put("/api/director/modules/{script_id}/{module_id}")
async def director_module_set(script_id: str, module_id: str, body: ModuleIn,
                              x_referee_token: str = Header("")):
    """裁判改模块开关/参数（唯一写者；前端配置页用）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "改模块需要裁判令牌")
    if not DIRECTOR_DB.get_script(script_id):
        raise HTTPException(404, f"剧本不存在：{script_id}")
    try:
        res = modules.save(DIRECTOR_DB, script_id, module_id,
                           enabled=body.enabled, params=body.params,
                           model=body.model)
    except KeyError as e:
        raise HTTPException(400, str(e))
    DIRECTOR_DB.log(script_id,
                    f"模块配置更新：{module_id} enabled={res['enabled']} {res['params']}",
                    "info")
    return {"ok": True, **res,
            "settings": modules.settings(DIRECTOR_DB, script_id)}


# ---------------- 特殊环节：物料（NPC / 音频 / 地图 / 道具） ----------------
class AssetIn(BaseModel):
    type: str = Field("prop", description="npc / audio / map / photo / prop")
    name: str = Field(..., max_length=60)
    round: int = Field(1, ge=1, le=99)
    trigger: str = Field("phase_start",
                         description="phase_start / read_start / search_start / "
                                     "public_chat_start / vote_start / once")
    media_id: Optional[str] = None
    lines: List[str] = Field(default_factory=list, description="NPC 台词，按顺序播")
    desc: str = ""


class AssetLinkIn(BaseModel):
    name: str
    media_id: str
    round: Optional[int] = None


@app.get("/api/director/assets/{script_id}")
async def director_assets(script_id: str, round: Optional[int] = None):
    """该剧本的物料清单（含素材解析结果，前端可直接播）。"""
    if not DIRECTOR_DB.get_script(script_id):
        raise HTTPException(404, f"剧本不存在：{script_id}")
    rows = DIRECTOR_DB.assets(script_id, round)
    out = []
    for a in rows:
        mid = a.get("media_id")
        media = media_store.resolve([mid]) if mid else []
        d = dict(a)
        d["media"] = media
        d["missing_media"] = not mid
        out.append(d)
    return {"script_id": script_id, "assets": out, "count": len(out),
            "types": sorted({a.get("type") or "prop" for a in out})}


@app.post("/api/director/assets/{script_id}")
async def director_asset_add(script_id: str, body: AssetIn,
                             x_referee_token: str = Header("")):
    """新建/登记一条物料（NPC 台词、音频、地图、道具都走这里）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "改物料需要裁判令牌")
    if not DIRECTOR_DB.get_script(script_id):
        raise HTTPException(404, f"剧本不存在：{script_id}")
    t = (body.type or "prop").lower()
    if t not in ("npc", "audio", "map", "photo", "prop"):
        raise HTTPException(400, f"不支持的物料类型：{t}")
    aid = DIRECTOR_DB.add_asset(script_id, t, body.name, round=body.round,
                                trigger=body.trigger, media_id=body.media_id,
                                payload={"lines": body.lines, "desc": body.desc})
    DIRECTOR_DB.log(script_id,
                    f"物料新增：{t}「{body.name}」第{body.round}轮 {body.trigger}", "info")
    return {"ok": True, "asset_id": aid, "type": t, "name": body.name}


@app.post("/api/director/assets/{script_id}/link")
async def director_asset_link(script_id: str, body: AssetLinkIn,
                              x_referee_token: str = Header("")):
    """给物料绑定素材 id（音频/图片不绑定就没有东西可播）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "绑定素材需要裁判令牌")
    if not DIRECTOR_DB.get_script(script_id):
        raise HTTPException(404, f"剧本不存在：{script_id}")
    if not media_store.get(body.media_id):
        raise HTTPException(404, f"素材不存在：{body.media_id}")
    n = DIRECTOR_DB.set_asset_media(script_id, body.name, body.media_id, body.round)
    if not n:
        raise HTTPException(404, f"没有名为「{body.name}」的物料，请先新增物料")
    DIRECTOR_DB.log(script_id, f"物料「{body.name}」绑定素材 {body.media_id}", "info")
    return {"ok": True, "updated": n, "media": media_store.resolve([body.media_id])}


@app.delete("/api/director/assets/{script_id}/{asset_id}")
async def director_asset_delete(script_id: str, asset_id: int,
                                x_referee_token: str = Header("")):
    """删除物料（裁判专用）。"""
    if REFEREE_TOKEN and x_referee_token != REFEREE_TOKEN:
        raise HTTPException(403, "删物料需要裁判令牌")
    if not DIRECTOR_DB.delete_asset(script_id, asset_id):
        raise HTTPException(404, "物料不存在")
    return {"ok": True, "deleted": asset_id}
