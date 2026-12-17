'use strict';

window.WEREWOLF_READY = true;
window.CLOCKTOWER_READY = true;
window.ZHAJINHUA_READY = true;
window.PAODEKUAI_READY = true;
window.DOUDIZHU_READY = true;
window.TEXAS_READY = true;
window.MAHJONG_READY = true;

const $ = (s) => document.querySelector(s);
const CARD_GAMES = ['zhajinhua', 'paodekuai', 'doudizhu', 'texas', 'mahjong'];
const PHASES = ['read', 'search', 'public_chat', 'private_chat', 'vote', 'report', 'end'];
const PLABEL = { read: '读本', search: '搜证', public_chat: '公聊', private_chat: '私聊', vote: '投票', report: '汇报', end: '结算', night: '夜晚', nominate: '提名处决' };
const S = {
  room: null, token: null, player: '', role: null, roleName: null,
  seq: -1, meta: null, ws: null, retry: 0,
  drawerCid: null, drawerTab: 'thoughts', drawerData: null, goalResults: [],
  assets: [], lastSplit: null,
};

/* ---------------- 小工具 ---------------- */
function h(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function hue(s) {
  let x = 0;
  for (const c of String(s)) x = (x * 31 + c.charCodeAt(0)) % 360;
  return x;
}
function color(name) { return `hsl(${hue(name)} 42% 62%)`; }
function stripTag(text) {
  let t = String(text || '').trim();
  const m = t.match(/^【([^】]{1,24})】[：:]?\s*([\s\S]*)$/);
  if (m) return { who: m[1], body: m[2].trim() };
  return { who: null, body: t };
}
function esc(v) { return v == null ? '' : String(v); }

/* ---------------- 大厅 ---------------- */
async function boot() {
  const hash = new URLSearchParams(location.hash.slice(1));
  S.deepRole = hash.get('role') || null;
  S.deepTab = hash.get('tab') || null;
  S.focusSeq = hash.get('seq') != null ? parseInt(hash.get('seq'), 10) : null;
  if (hash.get('r') && hash.get('t')) {
    S.room = hash.get('r'); S.token = hash.get('t'); S.player = hash.get('n') || '观战';
    $('#in-name').value = S.player;
    enterGame(); return;
  }
  await loadScripts();
  showView('home');
  if (!$('#in-script').options.length) {
    const o = h('option', null, 'sample_script.yaml');
    o.value = 'sample_script.yaml';
    $('#in-script').appendChild(o);
  }
}

function syncGameTypeUI() {
  const gt = (($('#in-game-type') || {}).value || 'murder');
  const wolf = gt === 'werewolf';
  const ct = gt === 'clocktower';
  const zj = gt === 'zhajinhua';
  const pdk = gt === 'paodekuai';
  const ddz = gt === 'doudizhu';
  const tx = gt === 'texas';
  const mj = gt === 'mahjong';
  const cfg = $('#wolf-config');
  if (cfg) cfg.hidden = !wolf;
  const ctc = $('#ct-config');
  if (ctc) ctc.hidden = !ct;
  const zjc = $('#zj-config');
  if (zjc) zjc.hidden = !zj;
  const pdkc = $('#pdk-config');
  if (pdkc) pdkc.hidden = !pdk;
  const ddzc = $('#ddz-config');
  if (ddzc) ddzc.hidden = !ddz;
  const txc = $('#tx-config');
  if (txc) txc.hidden = !tx;
  const mjc = $('#mj-config');
  if (mjc) mjc.hidden = !mj;
  const fs = $('#field-script');
  if (fs) fs.style.display = (wolf || ct || zj || pdk || ddz || tx || mj) ? 'none' : '';
}

async function createRoom() {
  const gameType = ($('#in-game-type') || {}).value || 'murder';
  if (gameType === 'werewolf' && !window.WEREWOLF_READY) {
    $('#lobby-err').textContent = '角色23杀还在开发中，先开剧本杀。';
    return;
  }
  if (gameType === 'clocktower' && !window.CLOCKTOWER_READY) {
    $('#lobby-err').textContent = '血染钟楼还在开发中，先开剧本杀。';
    return;
  }
  if (gameType === 'zhajinhua' && !window.ZHAJINHUA_READY) {
    $('#lobby-err').textContent = '炸金花还在开发中，先开剧本杀。';
    return;
  }
  if (gameType === 'paodekuai' && !window.PAODEKUAI_READY) {
    $('#lobby-err').textContent = '跑得快还在开发中，先开剧本杀。';
    return;
  }
  if (gameType === 'doudizhu' && !window.DOUDIZHU_READY) {
    $('#lobby-err').textContent = '斗地主还在开发中，先开剧本杀。';
    return;
  }
  if (gameType === 'texas' && !window.TEXAS_READY) {
    $('#lobby-err').textContent = '德州扑克还在开发中，先开剧本杀。';
    return;
  }
  if (gameType === 'mahjong' && !window.MAHJONG_READY) {
    $('#lobby-err').textContent = '麻将还在开发中，先开剧本杀。';
    return;
  }
  const name = $('#in-name').value.trim() || '玩家';
  const sel = $('#in-script').value;
  let body;
  if (gameType === 'werewolf') {
    // 角色23杀：客户端先做一遍配置校验（服务端还会再验一次），再开房。
    const n = parseInt(($('#in-wolf-players') || {}).value || '9', 10);
    const w = parseInt(($('#in-wolf-wolves') || {}).value || '3', 10);
    const cfg = {
      players: n, wolves: w,
      seer: $('#in-wolf-seer') && $('#in-wolf-seer').checked ? 1 : 0,
      witch: $('#in-wolf-witch') && $('#in-wolf-witch').checked ? 1 : 0,
      hunter: $('#in-wolf-hunter') && $('#in-wolf-hunter').checked ? 1 : 0,
      guard: $('#in-wolf-guard') && $('#in-wolf-guard').checked ? 1 : 0,
      idiot: $('#in-wolf-idiot') && $('#in-wolf-idiot').checked ? 1 : 0,
      knight: $('#in-wolf-knight') && $('#in-wolf-knight').checked ? 1 : 0,
      wolf_king: $('#in-wolf-king') && $('#in-wolf-king').checked ? 1 : 0,
    };
    const villagers = n - w - cfg.seer - cfg.witch - cfg.hunter
      - cfg.guard - cfg.idiot - cfg.knight;
    if (!(n >= 6 && n <= 12)) {
      $('#lobby-err').textContent = '总人数须在 6–12 之间。';
      return;
    }
    if (w < 1 || 2 * w >= n) {
      $('#lobby-err').textContent = '角色23至少 1 个，且必须少于总人数一半。';
      return;
    }
    if (villagers < 1) {
      $('#lobby-err').textContent = '平民至少 1 个，请减少角色23或神职。';
      return;
    }
    // 玩家行数跟总人数走：先把设置里的 player_count 调到 N（逐行配模型才够行）；
    // 同步失败不挡开局（比如有别的局在跑，409），超出行数的玩家走玩家默认模型。
    try {
      const d = await fetch('/api/model-settings').then((r) => r.json());
      const st = d.settings || {};
      if (st.player_count !== n) {
        st.player_count = n;
        await fetch('/api/model-settings', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(st),
        });
      }
    } catch (e) { /* 见上 */ }
    body = { game_type: 'werewolf', werewolf_config: cfg, player_name: name };
  } else if (gameType === 'clocktower') {
    // 血染钟楼：只配人数，剧本固定 Trouble Brewing，角色随机分配。
    const n = parseInt(($('#in-ct-players') || {}).value || '9', 10);
    if (!(n >= 7 && n <= 12)) {
      $('#lobby-err').textContent = '总人数须在 7–12 之间。';
      return;
    }
    // 玩家行数跟总人数走：先把设置里的 player_count 调到 N（逐行配模型才够行）；
    // 同步失败不挡开局（比如有别的局在跑，409），超出行数的玩家走玩家默认模型。
    try {
      const d = await fetch('/api/model-settings').then((r) => r.json());
      const st = d.settings || {};
      if (st.player_count !== n) {
        st.player_count = n;
        await fetch('/api/model-settings', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(st),
        });
      }
    } catch (e) { /* 见上 */ }
    body = { game_type: 'clocktower', clocktower_config: { players: n }, player_name: name };
  } else if (gameType === 'zhajinhua') {
    // 炸金花：人数 + 系列局数；逐座位模型走设置里的玩家行（服务端按 slot 解析）。
    const n = parseInt(($('#in-zj-players') || {}).value || '4', 10);
    const hands = parseInt(($('#in-zj-hands') || {}).value || '5', 10);
    if (!(n >= 3 && n <= 6)) {
      $('#lobby-err').textContent = '人数须在 3–6 之间。';
      return;
    }
    if (!(hands >= 1 && hands <= 50)) {
      $('#lobby-err').textContent = '局数须在 1–50 之间。';
      return;
    }
    body = { game_type: 'zhajinhua',
             zhajinhua_config: {
               players: n, hands: hands,
               ante: parseInt(($('#in-zj-ante') || {}).value || '1', 10),
               max_tier: parseInt(($('#in-zj-max-tier') || {}).value || '5', 10),
               seen_mult: parseInt(($('#in-zj-seen-mult') || {}).value || '2', 10),
               max_rounds: parseInt(($('#in-zj-max-rounds') || {}).value || '20', 10),
               rule_235: !!($('#in-zj-235') && $('#in-zj-235').checked),
               anim_speed: ($('#in-zj-anim') || {}).value || 'normal',
             },
             player_name: name };
  } else if (gameType === 'paodekuai') {
    // 跑得快：固定 3 人，配系列局数 + 先出/炸弹计分/报张；逐座位模型走设置里的玩家行。
    const hands = parseInt(($('#in-pdk-hands') || {}).value || '5', 10);
    if (!(hands >= 1 && hands <= 50)) {
      $('#lobby-err').textContent = '局数须在 1–50 之间。';
      return;
    }
    body = { game_type: 'paodekuai',
             paodekuai_config: {
               hands: hands,
               first_mode: ($('#in-pdk-first') || {}).value || 'spade3',
               bomb_score: !!($('#in-pdk-bomb') && $('#in-pdk-bomb').checked),
               report: !$('#in-pdk-report') || $('#in-pdk-report').checked,
               anim_speed: ($('#in-pdk-anim') || {}).value || 'normal',
             },
             player_name: name };
  } else if (gameType === 'doudizhu') {
    // 斗地主：固定 3 人，配系列局数 + 洗牌/地主方式/翻倍开关；逐座位模型走设置里的玩家行。
    const hands = parseInt(($('#in-ddz-hands') || {}).value || '5', 10);
    if (!(hands >= 1 && hands <= 50)) {
      $('#lobby-err').textContent = '局数须在 1–50 之间。';
      return;
    }
    body = { game_type: 'doudizhu',
             doudizhu_config: {
               hands: hands,
               shuffle: !$('#in-ddz-shuffle') || $('#in-ddz-shuffle').checked,
               landlord_mode: ($('#in-ddz-landlord') || {}).value || 'bid',
               bomb_double: !$('#in-ddz-bomb-double') || $('#in-ddz-bomb-double').checked,
               spring: !$('#in-ddz-spring') || $('#in-ddz-spring').checked,
               anim_speed: ($('#in-ddz-anim') || {}).value || 'normal',
             },
             player_name: name };
  } else if (gameType === 'texas') {
    // 德州：人数 + 局数 + 盲注档 + 起始筹码 + 下注结构；逐座位模型走设置里的玩家行。
    const n = parseInt(($('#in-tx-players') || {}).value || '6', 10);
    const hands = parseInt(($('#in-tx-hands') || {}).value || '5', 10);
    const sb = parseInt(($('#in-tx-sb') || {}).value || '5', 10);
    const chips = parseInt(($('#in-tx-chips') || {}).value || '1000', 10);
    if (!(n >= 2 && n <= 6)) {
      $('#lobby-err').textContent = '人数须在 2–6 之间。';
      return;
    }
    if (!(hands >= 1 && hands <= 50)) {
      $('#lobby-err').textContent = '局数须在 1–50 之间。';
      return;
    }
    if (!(chips >= sb * 2 * 20)) {
      $('#lobby-err').textContent = `起始筹码至少 20 个大盲（${sb * 2 * 20}）。`;
      return;
    }
    body = { game_type: 'texas',
             texas_config: {
               players: n, hands: hands, small_blind: sb,
               start_chips: chips,
               betting: ($('#in-tx-betting') || {}).value || 'nolimit',
               anim_speed: ($('#in-tx-anim') || {}).value || 'normal',
             },
             player_name: name };
  } else if (gameType === 'mahjong') {
    // 麻将：固定 4 人，配局数 + 定缺/封顶番/模式；逐座位模型走设置里的玩家行。
    const hands = parseInt(($('#in-mj-hands') || {}).value || '3', 10);
    if (!(hands >= 1 && hands <= 20)) {
      $('#lobby-err').textContent = '局数须在 1–20 之间。';
      return;
    }
    body = { game_type: 'mahjong',
             mahjong_config: {
               hands: hands,
               dingque: !$('#in-mj-dingque') || $('#in-mj-dingque').checked,
               cap_fan: parseInt(($('#in-mj-cap') || {}).value || '3', 10),
               mode: ($('#in-mj-mode') || {}).value || 'blood',
               anim_speed: ($('#in-mj-anim') || {}).value || 'normal',
             },
             player_name: name };
  } else {
    // 数据库剧本（值 db:<script_id>）走 script_id，YAML 文件走 script。
    body = sel.startsWith('db:')
      ? { script_id: sel.slice(3), player_name: name }
      : { script: sel, player_name: name };
  }
  $('#lobby-err').textContent = '';
  $('#btn-create').disabled = true;
  try {
    const r = await fetch('/api/rooms', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    S.room = d.room; S.token = d.token; S.player = name;
    location.hash = `r=${d.room}&t=${d.token}&n=${encodeURIComponent(name)}`;
    enterGame();
  } catch (e) {
    $('#lobby-err').textContent = '创建失败：' + e.message;
  } finally {
    $('#btn-create').disabled = false;
  }
}

function enterGame() {
  showView('referee');
  $('#room-id').textContent = S.room;
  connect();
}

/* ---------------- 连接 ---------------- */
function connect() {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/${S.room}`
    + `?player=${encodeURIComponent(S.player)}&token=${encodeURIComponent(S.token)}`;
  const ws = new WebSocket(url);
  S.ws = ws;

  ws.onopen = () => { S.retry = 0; };
  ws.onclose = (ev) => {
    if (ev.code === 4403 || ev.code === 4404) {
      addSystem('进不去了：房间不存在或链接失效');
      return;
    }
    if (S.retry++ < 3) setTimeout(connect, 1500);
    else addSystem('连接已断开，刷新页面可重连');
  };
  ws.onerror = () => {};
  ws.onmessage = (ev) => {
    let p;
    try { p = JSON.parse(ev.data); } catch (_) { return; }
    handle(p);
  };
}

function send(obj) {
  if (!S.ws || S.ws.readyState !== 1) { addSystem('还没连上房间'); return; }
  S.ws.send(JSON.stringify(obj));
}
function handle(p) {
  switch (p.type) {
    case 'hello':
      S.role = p.role; S.roleName = p.role_name;
      refreshMeta(p.meta);
      $('#log').textContent = '';
      S.seq = -1;
      (p.history || []).forEach(route);
      if (!S.scrollLock) setTimeout(scrollLog, 80);
      $('#role-line') && ($('#role-line').textContent = S.roleName || '旁观');
      setRoleBadge();
      if (S.deepTab) S.drawerTab = S.deepTab;
      if (S.deepRole) setTimeout(() => openDrawer(S.deepRole), 120);
      break;
    case 'reset':
      S.seq = -1; $('#log').textContent = '';
      refreshMeta(p.meta);
      (p.history || []).forEach(route);
      if (!S.scrollLock) setTimeout(scrollLog, 80);
      break;
    case 'message':
      if (p.kind === 'goals') S.goalResults = (p.data && p.data.items) || [];
      route(p);
      if (p.kind === 'system' && p.data && p.data.phase) refreshMeta();
      // 棋牌房间：普通消息也节流刷新牌桌（发牌/出牌动画靠前后快照触发）
      if (S.meta && CARD_GAMES.includes(S.meta.game_type)) {
        const now = Date.now();
        if (!S._cardRefreshAt || now - S._cardRefreshAt > 300) {
          S._cardRefreshAt = now;
          refreshMeta();
        }
      }
      break;
    case 'ack':
      refreshMeta();
      break;
    case 'error':
      addSystem(p.message || '出错了');
      break;
  }
}

async function refreshMeta(meta) {
  if (meta) { applyMeta(meta); return; }
  if (!S.room) return;
  try {
    const r = await fetch('/api/rooms/' + S.room);
    if (r.ok) applyMeta(await r.json());
  } catch (_) {}
}

function applyMeta(m) {
  S.meta = m;
  $('#round').textContent = `第 ${m.round} 轮`;
  $('#script-name').textContent = m.script;
  renderTrack(m.phase);
  const isCard = CARD_GAMES.includes(m.game_type);
  if (m.game_type === 'mahjong') renderMjTable(m);
  else if (isCard) renderCardTable(m);
  else renderTable(m);
  const rp = $('#rules-panel');
  if (rp) rp.classList.toggle('hidden', isCard);
  const pcp = $('#public-clues');
  if (pcp && pcp.closest('.panel')) {
    pcp.closest('.panel').classList.toggle('hidden', isCard);
  }
  renderPublicClues(m);
  renderRules(m);
  applyPhase(m.phase);
  applyAuto(m);
}

/* ---------------- 消息 ---------------- */
function route(rec) {
  if (typeof rec.seq === 'number') {
    if (rec.seq <= S.seq) return;
    S.seq = rec.seq;
  }
  clearThinking();
  const d = rec.data || {};
  if (rec.kind === 'speech' && d.private) return; // 私聊正文走 whisper 记录
  const node = render(rec);
  if (!node) return;
  $('#log').appendChild(node);
  if (S.focusSeq != null && rec.seq === S.focusSeq) {
    S.scrollLock = true;
    requestAnimationFrame(() => node.scrollIntoView({ block: 'center' }));
    return;
  }
  if (!S.scrollLock) scrollLog();
}

function render(rec) {
  const d = rec.data || {};
  const text = rec.text || '';
  switch (rec.kind) {
    case 'dm': {
      const n = h('div', 'msg dm', text.replace(/^\s*🎬\s*/, '').replace(/^【DM】/, '').trim());
      return n;
    }
    case 'act': {
      const card = h('div', 'msg');
      const box = h('div', 'card act');
      box.appendChild(h('span', 'label', '剧本下发'));
      if (d.title) box.appendChild(h('div', 'body-title', d.title));
      box.appendChild(h('div', 'body', text.trim()));
      card.appendChild(box);
      return card;
    }
    case 'clue': {
      const c = d.clue || { name: '线索', desc: text };
      const card = h('div', 'msg');
      const box = h('div', 'card clue' + (d.private ? ' private' : ''));
      const label = d.forced ? '线索 · 裁判强制公开'
        : d.private_to ? '线索 · DM 私下发放'
        : d.private ? '线索 · 仅你可见'
        : (d.dm ? '线索 · DM 发放' : '线索 · 已公示');
      box.appendChild(h('span', 'label', label));

      const head = h('div', 'clue-head');
      head.appendChild(h('b', null, c.name || '线索'));
      if (c.place) head.appendChild(h('span', 'clue-place', c.place));
      box.appendChild(head);
      if (c.desc) box.appendChild(h('div', 'body', c.desc));
      if (c.doc) box.appendChild(docBlock(c.doc));
      const media = mediaBlock(c.media);
      if (media) box.appendChild(media);
      card.appendChild(box);
      return card;
    }
    case 'speech': {
      const { who, body } = stripTag(text);
      const name = d.speaker || who || '某人';
      const wrap = h('div', 'msg speech' + (d.own ? ' own' : ''));
      const av = h('div', 'avatar', d.own ? '我' : name.slice(0, 1));
      av.style.background = color(name);
      const bw = h('div', 'bubble-wrap');
      bw.appendChild(h('div', 'who', d.own ? '你' : name));
      bw.appendChild(h('div', 'bubble', body));
      wrap.appendChild(av); wrap.appendChild(bw);
      return wrap;
    }
    case 'thought': {
      const n = h('div', 'msg thought-line', '💭 ' + text);
      n.title = '点击查看完整推理';
      if (d.agent) n.onclick = () => openDrawer(d.agent);
      return n;
    }
    case 'goals': {
      const box = h('div', 'msg goals-block');
      box.appendChild(h('div', 'goals-title', '任务结算'));
      const nameOf = (cid) => ((S.meta || {}).characters || {})[cid] || cid;
      (d.items || []).forEach((it) => {
        const row = h('div', 'goal-item ' + (it.done ? 'done' : 'fail'));
        row.appendChild(h('div', 'g-name', `${nameOf(it.character)} · ${it.goal}`));
        row.appendChild(h('div', 'g-res', (it.done ? '达成：' : '未达成：') + it.reason));
        box.appendChild(row);
      });
      return box;
    }
    case 'whisper': {
      return h('div', 'msg whisper-line', text);
    }
    case 'vote': {
      const wrap = h('div', 'msg vote');
      wrap.appendChild(h('div', 'v-line', text));
      if (d.confidence) wrap.appendChild(h('div', 'v-conf', '把握 ' + d.confidence + '/5'));
      return wrap;
    }
    case 'system': {
      const label = d.phase ? `阶段：${PLABEL[d.phase] || d.phase}${d.round ? `（第 ${d.round} 轮）` : ''}` : text;
      return h('div', 'msg system', label);
    }
    case 'warn': return h('div', 'msg warn', text);
    case 'camp': return h('div', 'msg camp', text);   // 阵营转换 / 人数公布
    case 'asset': {
      // 物料展示：音频 / 地图 / 照片
      const labelMap = { audio: '音频', map: '地图', photo: '照片' };
      const card = h('div', 'msg');
      const box = h('div', 'card asset');
      box.appendChild(h('span', 'label', '物料 · ' + (labelMap[d.asset_type] || '展示')));
      if (d.name) box.appendChild(h('div', 'body-title', d.name));
      const media = mediaBlock(d.media);
      if (media) box.appendChild(media);
      card.appendChild(box);
      return card;
    }
    case 'npc': {
      // NPC 登场 / 台词：单独样式，避免和玩家发言混淆
      if (d.first) {
        const card = h('div', 'msg');
        const box = h('div', 'card npc');
        box.appendChild(h('span', 'label', 'NPC 登场'));
        box.appendChild(h('div', 'body-title', d.npc || 'NPC'));
        const media = mediaBlock(d.media);
        if (media) box.appendChild(media);
        card.appendChild(box);
        return card;
      }
      const line = h('div', 'msg npc-line');
      line.appendChild(h('b', 'npc-name', d.npc || 'NPC'));
      line.appendChild(h('span', 'npc-text', d.line || text));
      return line;
    }
    case 'prop': {
      const card = h('div', 'msg');
      const box = h('div', 'card prop');
      box.appendChild(h('span', 'label', d.private ? '道具 · 私下交接' : '道具'));
      box.appendChild(h('div', 'body-title', d.item || '道具'));
      if (d.desc) box.appendChild(h('div', 'body', d.desc));
      const media = mediaBlock(d.media);
      if (media) box.appendChild(media);
      card.appendChild(box);
      return card;
    }
    case 'error': return h('div', 'msg error', text.replace(/^⛔\s*/, ''));
    case 'thinking': {
      const n = h('div', 'msg thinking', text.trim());
      n.dataset.thinking = '1';
      return n;
    }
    case 'state':
    case 'trace': {
      const wrap = h('div', 'msg ' + rec.kind);
      const det = document.createElement('details');
      det.appendChild(h('summary', null, rec.kind === 'state' ? '局面' : 'AI 发言链路'));
      det.appendChild(h('pre', null, text));
      wrap.appendChild(det);
      return wrap;
    }
    case 'ending': {
      const card = h('div', 'msg');
      const box = h('div', 'card ending');
      box.appendChild(h('span', 'label', '结算'));
      box.appendChild(h('div', null, text));
      card.appendChild(box);
      return card;
    }
    case 'graph': return null;   // 图谱增量不刷屏
    default: return h('div', 'msg system', text);
  }
}

function docBlock(text) {
  const det = document.createElement('details');
  det.className = 'clue-doc';
  det.appendChild(document.createElement('summary')).textContent = '查看文档';
  det.appendChild(h('pre', null, String(text).trim()));
  return det;
}

function mediaBlock(items) {
  const list = (items || []).filter((m) => m && !m.missing);
  if (!list.length) return null;
  const wrap = h('div', 'clue-media');
  list.forEach((m) => {
    if (m.kind === 'image') {
      const a = h('a');
      a.href = m.url; a.target = '_blank'; a.rel = 'noreferrer';
      const img = h('img', 'clue-img');
      img.src = m.url; img.alt = m.name; img.loading = 'lazy';
      img.onerror = () => { a.replaceWith(h('div', 'media-doc', '图片加载失败：' + m.name)); };
      a.appendChild(img);
      wrap.appendChild(a);
    } else if (m.kind === 'audio') {
      const box = h('div', 'media-audio');
      box.appendChild(h('div', 'media-name', m.name));
      const au = document.createElement('audio');
      au.controls = true; au.preload = 'none'; au.src = m.url;
      box.appendChild(au);
      wrap.appendChild(box);
    } else if (m.kind === 'video') {
      const v = document.createElement('video');
      v.controls = true; v.preload = 'none'; v.src = m.url; v.className = 'clue-video';
      wrap.appendChild(v);
    } else {
      const box = h('div', 'media-doc');
      const a = h('a', null, m.name);
      a.href = m.url; a.target = '_blank'; a.rel = 'noreferrer';
      box.appendChild(a);
      if (m.text) {
        const det = document.createElement('details');
        det.appendChild(document.createElement('summary')).textContent = '预览正文';
        det.appendChild(h('pre', null, m.text));
        box.appendChild(det);
      }
      wrap.appendChild(box);
    }
  });
  return wrap;
}

function addSystem(text) {
  $('#log').appendChild(h('div', 'msg system', text));
  scrollLog();
}
function clearThinking() {
  document.querySelectorAll('[data-thinking]').forEach((n) => n.remove());
}
function scrollLog() {
  if (S.scrollLock) return;
  const log = $('#log');
  requestAnimationFrame(() => { log.scrollTop = log.scrollHeight; });
}

/* ---------------- 侧栏 ---------------- */
function renderTrack(phase) {
  const ol = $('#track');
  ol.textContent = '';
  const now = PHASES.indexOf(phase);
  PHASES.forEach((p, i) => {
    const li = h('li', i < now ? 'done' : (i === now ? 'now' : ''), PLABEL[p]);
    ol.appendChild(li);
  });
}

function clueItem(c) {
  const it = h('div', 'clue-item');
  const head = h('div', 'clue-head');
  head.appendChild(h('b', null, c.name));
  const vis = { public: '须公开', must_public: '压不住', private: '可私藏' }[c.vis] || '';
  if (vis) head.appendChild(h('span', 'vis-tag ' + c.vis, vis));
  it.appendChild(head);
  if (c.place) it.appendChild(h('div', 'clue-place', c.place));
  if (c.desc) it.appendChild(h('div', 'd', c.desc));
  if (c.doc) it.appendChild(docBlock(c.doc));
  const media = mediaBlock(c.media);
  if (media) { media.classList.add('small'); it.appendChild(media); }
  return it;
}

function renderPublicClues(m) {
  const box = $('#public-clues');
  box.textContent = '';
  const items = m.public_clue_items || [];
  $('#public-count').textContent = items.length;
  if (!items.length) { box.appendChild(h('div', 'empty', '还没有线索被公开')); }
  items.forEach((c) => box.appendChild(clueItem(c)));
}

function renderRules(m) {
  const r = m.rules || {};
  $('#rule-requests').textContent = `${r.requests_per_round ?? 1} 次`;
  $('#rule-private').textContent = `${r.max_private_clues ?? 3} 条`;
  $('#rule-hide').textContent = `${r.hide_rounds ?? 1} 轮`;
  $('#rule-pending').textContent = `${m.dm_pending ?? 0} 条`;
}

/* ---------------- 牌桌 ---------------- */
function avatarOf(cid) {
  return ((S.meta && S.meta.avatars) || {})[cid] || '';
}

function renderTable(m) {
  const box = $('#table');
  box.textContent = '';
  const seats = m.seats || {};
  Object.entries(m.characters || {}).forEach(([id, name]) => {
    const seat = h('div', 'seat');
    seat.dataset.cid = id;
    if (S.drawerCid === id) seat.classList.add('active');
    const img = h('img');
    img.src = avatarOf(id);
    img.alt = name;
    img.onerror = () => { img.style.visibility = 'hidden'; };
    seat.appendChild(img);
    seat.appendChild(h('div', 'sname', name));
    seat.appendChild(h('div', 'sbadge' + (seats[id] ? ' me' : ' ai'),
                        seats[id] ? ('玩家·' + seats[id]) : 'AI'));
    seat.onclick = () => openDrawer(id);
    box.appendChild(seat);
  });
  const dot = $('#online');
  if (dot) {
    dot.textContent = '';
    (m.online || []).forEach(() => dot.appendChild(h('i')));
  }
}

/* ---------------- 棋牌统一 felt 牌桌（旁观上帝视角：手牌可见） ----------------
 * 五个棋牌共用：椭圆深绿毡面、座位环绕（座位 0 在下方）、头像+名牌+
 * 筹码/分数牌、中央区（底池/公共牌/桌面牌）、庄家标记、当前座位光圈。
 * 动画靠 applyMeta 前后快照对比触发（S._feltPrev）：
 * hand_no 变化 → 发牌动画（deal-in，逐张间隔）；底池变大 → 筹码飞入
 * （chip-fly）；跨局时数值变大的座位 → win-glow。动画时长系数读该
 * 游戏配置的 anim_speed（normal=1 / fast=0.35 / off=0 不加动画类）。
 */
const ANIM_FACTOR = { normal: 1, fast: 0.35, off: 0 };

function animFactorOf(m) {
  const cfg = m[m.game_type + '_config'] || {};
  const v = ANIM_FACTOR[cfg.anim_speed || 'normal'];
  return v == null ? 1 : v;
}

function seatPos(i, n) {
  const ang = Math.PI / 2 + (i * 2 * Math.PI) / n;
  return { x: 50 + 42 * Math.cos(ang), y: 50 + 38 * Math.sin(ang) };
}

function pcardEl(tok) {
  if (tok === '小王' || tok === '大王') {
    const el = h('span', 'pcard joker' + (tok === '大王' ? ' red' : ''));
    el.appendChild(h('b', null, tok));
    return el;
  }
  const red = tok.includes('♥') || tok.includes('♦');
  const el = h('span', 'pcard' + (red ? ' red' : ''));
  el.appendChild(h('b', null, tok.slice(1)));
  el.appendChild(h('i', null, tok[0]));
  return el;
}

function pcardsEl(text, dealBase, factor) {
  const wrap = h('div', 'pcards');
  String(text || '').split(/\s+/).filter(Boolean).forEach((tok, j) => {
    const c = pcardEl(tok);
    if (dealBase != null && factor > 0) {
      c.classList.add('deal-in');
      c.style.animationDelay = `${Math.round((dealBase + j * 60) * factor)}ms`;
      c.style.animationDuration = `${Math.round(420 * factor)}ms`;
    }
    wrap.appendChild(c);
  });
  return wrap;
}

function avatarEl(name) {
  const el = h('div', 'felt-avatar', (name || '?').slice(-1));
  el.style.background = color(name || '');
  return el;
}

function feltSnapshot(kind, z) {
  const metric = { zhajinhua: 'chips', texas: 'chips',
                   paodekuai: 'score', doudizhu: 'score',
                   mahjong: 'total' }[kind];
  return {
    hand_no: z.hand_no || 0,
    pot: z.pot || 0,
    seats: (z.seats || []).map((s) => ({
      metric: s[metric] || 0,
      contrib: s.total_contrib != null ? s.total_contrib
        : (s.contributed || 0),
    })),
  };
}

function feltSeatFx(prev, snap, i) {
  // 返回该座位应加的效果类：deal / chip / win
  const fx = { deal: false, chip: false, win: false };
  if (!prev) return fx;
  if (prev.hand_no !== snap.hand_no) {
    fx.deal = true;
    if ((snap.seats[i] || {}).metric > (prev.seats[i] || {}).metric) {
      fx.win = true;
    }
  } else if (snap.pot > prev.pot
             && (snap.seats[i] || {}).contrib > (prev.seats[i] || {}).contrib) {
    fx.chip = true;
  }
  return fx;
}

const TX_STREETS = { preflop: '翻牌前', flop: '翻牌', turn: '转牌', river: '河牌' };
const PDK_FIRST = { spade3: '黑桃3先出', winner: '赢家先出', random: '随机先出' };
const DDZ_LANDLORD = { bid: '叫分定地主', grab: '抢地主', random: '随机地主', rotate: '轮流坐庄' };

function renderCardTable(m) {
  const kind = m.game_type;
  const z = m[kind] || {};
  const cfg = m[kind + '_config'] || {};
  const factor = animFactorOf(m);
  const box = $('#table');
  box.textContent = '';
  const snap = feltSnapshot(kind, z);
  const prev = (S._feltPrev && S._feltPrev.kind === kind)
    ? S._feltPrev.snap : null;
  const wrap = h('div', 'felt-wrap');
  // ---- 顶部状态条 ----
  let head = '';
  if (kind === 'zhajinhua') {
    head = `第 ${z.hand_no || 0}/${z.total_hands || 0} 局 · 底池 ${z.pot || 0} · 注档 ${z.tier || 1} · 下注第 ${z.round || 0} 轮`
      + (cfg.rule_235 ? ' · 235 规则开' : '');
  } else if (kind === 'texas') {
    head = `第 ${z.hand_no || 0}/${z.total_hands || 0} 局 · 盲注 ${cfg.small_blind || 5}/${cfg.big_blind || 10}`
      + ` · ${TX_STREETS[z.street] || '等待开始'} · 底池 ${z.pot || 0}`
      + (cfg.betting === 'limit' ? ' · 限注' : ' · 无限注');
  } else if (kind === 'paodekuai') {
    head = `第 ${z.hand_no || 0}/${z.total_hands || 0} 局 · ${PDK_FIRST[cfg.first_mode] || ''}`
      + ` · 桌面 ${z.last_play || '—'}`;
  } else if (kind === 'doudizhu') {
    const landlordName = z.landlord != null
      ? ((z.seats[z.landlord] || {}).name || '') : '—';
    const phaseTxt = z.phase === 'bidding'
      ? `定地主中（${DDZ_LANDLORD[cfg.landlord_mode] || '叫分'}，最高 ${z.highest_bid || 0} 分）`
      : (z.phase === 'playing' ? `出牌中 · 桌面 ${z.last_play || '—'}`
        : (z.status === 'done' ? '已结束' : '等待开始'));
    head = `第 ${z.hand_no || 0}/${z.total_hands || 0} 局 · ${phaseTxt} · 地主 ${landlordName}`
      + (cfg.shuffle === false ? ' · 🚫 不洗牌' : '');
  }
  wrap.appendChild(h('div', 'zj-pot', head));
  // ---- 毡面 ----
  const felt = h('div', 'felt');
  const center = h('div', 'felt-center');
  if (kind === 'texas') {
    if ((z.board || []).length) {
      center.appendChild(pcardsEl((z.board || []).join(' '), null, factor));
    } else {
      center.appendChild(h('div', 'felt-pot-label', '公共牌待翻开'));
    }
    center.appendChild(h('div', 'felt-pot', `底池 ${z.pot || 0}`));
  } else if (kind === 'zhajinhua') {
    center.appendChild(h('div', 'felt-pot', `底池 ${z.pot || 0}`));
    center.appendChild(h('div', 'felt-pot-label',
      `注档 ${z.tier || 1} · 第 ${z.round || 0} 轮`));
  } else {
    center.appendChild(h('div', 'felt-pot-label',
      z.last_play ? `桌面：${z.last_play}` : '等待领出'));
    if (kind === 'doudizhu' && z.bottom) {
      center.appendChild(h('div', 'felt-pot-label', '底牌'));
      center.appendChild(pcardsEl(z.bottom, null, factor));
    }
  }
  felt.appendChild(center);
  const seats = z.seats || [];
  seats.forEach((s, i) => {
    const fx = feltSeatFx(prev, snap, i);
    const pos = seatPos(i, seats.length);
    const isCurrent = z.current === i && z.status === 'running';
    const seat = h('div', 'felt-seat'
      + (s.folded ? ' folded' : '') + (isCurrent ? ' active' : '')
      + (fx.win && factor > 0 ? ' win-glow' : ''));
    seat.style.left = pos.x + '%';
    seat.style.top = pos.y + '%';
    const plate = h('div', 'felt-plate');
    plate.appendChild(avatarEl(s.name));
    const nm = h('div', 'felt-name');
    let badges = '';
    if (kind === 'zhajinhua' && z.dealer === i) badges += '庄 ';
    if (kind === 'texas') {
      if (s.is_button) badges += 'D ';
      if (s.is_sb) badges += '小盲 ';
      if (s.is_bb) badges += '大盲 ';
      if (s.allin) badges += '全下 ';
    }
    if (kind === 'doudizhu' && s.landlord) badges += '👑地主 ';
    if (s.report) badges += '⚠️报张 ';
    nm.appendChild(h('div', 'sname', (badges + (s.name || ''))));
    let info = '';
    if (kind === 'zhajinhua') {
      info = `筹码 ${s.chips} · 投入 ${s.contributed}`
        + (s.folded ? ' · 已弃牌' : (s.seen ? ' · 已看牌' : ' · 闷牌'));
      if (s.hand_name) info += ` · ${s.hand_name.split('（')[0]}`;
    } else if (kind === 'texas') {
      info = `筹码 ${s.chips} · 本街投入 ${s.contributed}`
        + (s.folded ? ' · 已弃牌' : '');
    } else {
      info = `剩 ${s.count} 张 · 总分 ${s.score}`;
    }
    nm.appendChild(h('div', 'sbadge ai', info));
    plate.appendChild(nm);
    seat.appendChild(plate);
    if (s.cards) {
      seat.appendChild(pcardsEl(s.cards,
        fx.deal ? i * 120 : null, factor));
    }
    if (isCurrent) seat.appendChild(h('div', 'turn-bar'));
    felt.appendChild(seat);
    if (fx.chip && factor > 0) {
      const chip = h('div', 'chip-fly', '●');
      chip.style.left = pos.x + '%';
      chip.style.top = pos.y + '%';
      chip.style.animationDuration = `${Math.round(650 * factor)}ms`;
      felt.appendChild(chip);
    }
  });
  wrap.appendChild(felt);
  // ---- 结算面板 ----
  if (kind === 'doudizhu' && z.last_breakdown) {
    const bd = z.last_breakdown;
    const panel = h('div', 'zj-settle');
    panel.appendChild(h('div', 'zj-settle-title', '上局结算倍数明细'));
    panel.appendChild(h('div', 'zj-settle-row',
      `基础 ${bd.base} 分 · 炸弹 ${bd.bombs} 个 · 王炸 ${bd.rockets} 个 · 春天 ${bd.spring ? '是' : '否'}`
      + (bd.grabs ? ` · 抢夺 ${bd.grabs} 次` : '')
      + (bd.bomb_double === false ? ' · 炸弹翻倍关' : '')
      + ` → 倍数 ×${bd.multiplier}，单份 ${bd.unit} 分`));
    wrap.appendChild(panel);
  }
  if (z.settlement) {
    const panel = h('div', 'zj-settle');
    panel.appendChild(h('div', 'zj-settle-title',
      kind === 'zhajinhua' || kind === 'texas' ? '系列总账' : '系列总分榜'));
    z.settlement.forEach((r) => {
      let line;
      if (kind === 'zhajinhua' || kind === 'texas') {
        line = `${r.name}：筹码 ${r.chips}，净收益 ${r.net >= 0 ? '+' : ''}${r.net}，赢 ${r.hands_won} 局，补仓 ${r.rebuys} 次`;
      } else if (kind === 'paodekuai') {
        line = `${r.name}：总分 ${r.score}，赢 ${r.hands_won} 局`;
      } else {
        line = `${r.name}：总分 ${r.score}，胜 ${r.hands_won} 局，当地主 ${r.landlord_hands} 次（胜 ${r.landlord_wins} 次）`;
      }
      panel.appendChild(h('div', 'zj-settle-row', line));
    });
    wrap.appendChild(panel);
  }
  box.appendChild(wrap);
  S._feltPrev = { kind, snap };
  const dot = $('#online');
  if (dot) {
    dot.textContent = '';
    (m.online || []).forEach(() => dot.appendChild(h('i')));
  }
}

/* ---------------- 麻将牌桌（四川血战到底，四方座位） ---------------- */
const MJ_POS = ['pos-b', 'pos-r', 'pos-t', 'pos-l'];

function mtileEl(tok, small, dealDelay, factor) {
  const suit = tok.slice(-1);
  const cls = suit === '万' ? 'wan' : (suit === '条' ? 'tiao' : 'tong');
  const el = h('span', 'mtile ' + cls + (small ? ' small' : ''));
  el.appendChild(h('b', null, tok.slice(0, -1)));
  el.appendChild(h('i', null, suit));
  if (dealDelay != null && factor > 0) {
    el.classList.add('deal-in');
    el.style.animationDelay = `${Math.round(dealDelay * factor)}ms`;
    el.style.animationDuration = `${Math.round(380 * factor)}ms`;
  }
  return el;
}

function mtilesEl(text, small, dealSeat, factor) {
  const wrap = h('div', small ? 'mtiles small' : 'mtiles');
  String(text || '').split(/\s+/).filter(Boolean).forEach((tok, j) => {
    wrap.appendChild(mtileEl(tok, small,
      dealSeat != null ? dealSeat * 100 + j * 45 : null, factor));
  });
  return wrap;
}

function renderMjTable(m) {
  const z = m.mahjong || {};
  const cfg = m.mahjong_config || {};
  const factor = animFactorOf(m);
  const box = $('#table');
  box.textContent = '';
  const snap = feltSnapshot('mahjong', z);
  const prev = (S._feltPrev && S._feltPrev.kind === 'mahjong')
    ? S._feltPrev.snap : null;
  const wrap = h('div', 'felt-wrap');
  wrap.appendChild(h('div', 'zj-pot',
    `第 ${z.hand_no || 0}/${z.total_hands || 0} 局 · 四川血战到底`
    + ` · ${cfg.dingque === false ? '不定缺' : '定缺'}`
    + ` · 封顶番 ${cfg.cap_fan === 0 ? '不限' : (cfg.cap_fan || 3)}`
    + ` · ${cfg.mode === 'one' ? '一胡即止' : '血战到底'}`
    + ` · 牌墙剩 ${z.wall || 0} 张`));
  const table = h('div', 'mj-table');
  const center = h('div', 'mj-center');
  center.appendChild(h('div', 'felt-pot-label', `牌墙 ${z.wall || 0}`));
  if (z.last_discard) {
    center.appendChild(h('div', 'mj-last-label',
      `${(z.seats[z.last_discard_seat] || {}).name || ''} 打出`));
    const one = h('div', 'mtiles');
    one.appendChild(mtileEl(z.last_discard, false, null, factor));
    center.appendChild(one);
  }
  if (z.current != null && z.status === 'running') {
    center.appendChild(h('div', 'mj-turn-label',
      `▶ ${(z.seats[z.current] || {}).name || ''} 行动中`));
  }
  table.appendChild(center);
  (z.seats || []).forEach((s, i) => {
    const fx = feltSeatFx(prev, snap, i);
    const seat = h('div', 'mj-seat ' + MJ_POS[i]
      + (z.current === i && z.status === 'running' ? ' active' : '')
      + (s.hu ? ' hu' : '') + (fx.win && factor > 0 ? ' win-glow' : ''));
    const plate = h('div', 'felt-plate');
    plate.appendChild(avatarEl(s.name));
    const nm = h('div', 'felt-name');
    let badges = '';
    if (z.dealer === i) badges += '庄 ';
    if (s.missing_name) badges += `缺${s.missing_name} `;
    if (s.hu) badges += `胡 ${s.hu_text || ''} `;
    nm.appendChild(h('div', 'sname', badges + (s.name || '')));
    nm.appendChild(h('div', 'sbadge ai',
      `本局 ${s.score >= 0 ? '+' : ''}${s.score} · 总分 ${s.total}`));
    plate.appendChild(nm);
    seat.appendChild(plate);
    if (s.melds) seat.appendChild(h('div', 'mj-melds', s.melds));
    seat.appendChild(mtilesEl(s.tiles, false, fx.deal ? i : null, factor));
    if (s.river) {
      const rv = h('div', 'mj-river');
      rv.appendChild(h('span', 'mj-river-label', '牌河'));
      rv.appendChild(mtilesEl(s.river, true, null, factor));
      seat.appendChild(rv);
    }
    table.appendChild(seat);
  });
  wrap.appendChild(table);
  if (z.settlement) {
    const panel = h('div', 'zj-settle');
    panel.appendChild(h('div', 'zj-settle-title', '系列总分榜'));
    z.settlement.forEach((r) => {
      panel.appendChild(h('div', 'zj-settle-row',
        `${r.name}：总分 ${r.score}，胡 ${r.hands_won} 局，杠 ${r.gangs} 次`));
    });
    wrap.appendChild(panel);
  }
  box.appendChild(wrap);
  S._feltPrev = { kind: 'mahjong', snap };
  const dot = $('#online');
  if (dot) {
    dot.textContent = '';
    (m.online || []).forEach(() => dot.appendChild(h('i')));
  }
}

/* ---------------- 角色抽屉 ---------------- */
async function openDrawer(cid) {
  S.drawerCid = cid;
  $('#drawer').classList.remove('hidden');
  $('#drawer-mask').classList.remove('hidden');
  document.querySelectorAll('.seat').forEach((s) => {
    s.classList.toggle('active', s.dataset.cid === cid);
  });
  const m = S.meta || {};
  $('#d-av').src = avatarOf(cid);
  $('#d-name').textContent = (m.characters || {})[cid] || cid;
  $('#d-body').textContent = '';
  try {
    const r = await fetch(`/api/rooms/${S.room}/role/${cid}`);
    if (!r.ok) throw new Error('HTTP ' + r.status);
    S.drawerData = await r.json();
  } catch (e) {
    $('#d-body').textContent = '加载失败：' + e.message;
    return;
  }
  const d = S.drawerData;
  renderDrawerTab();
}

function closeDrawer() {
  $('#drawer').classList.add('hidden');
  $('#drawer-mask').classList.add('hidden');
  S.drawerCid = null;
  document.querySelectorAll('.seat').forEach((s) => s.classList.remove('active'));
}

function renderDrawerTab() {
  const d = S.drawerData;
  if (!d) return;
  const box = $('#d-body');
  box.textContent = '';
  document.querySelectorAll('.dtab').forEach((t) => {
    t.classList.toggle('active', t.dataset.dtab === S.drawerTab);
  });
  if (S.drawerTab === 'graph') { renderGraphSvg(d.graph); return; }
  if (S.drawerTab === 'goals') { renderGoals(d); return; }

  if (!d.thoughts.length) {
    box.appendChild(h('div', 'empty-tip', '还没有推理记录，等这一轮开始。'));
    return;
  }
  d.thoughts.forEach((t) => {
    const it = h('div', 't-item');
    it.appendChild(h('div', 't-meta', `第 ${t.round} 轮 · ${PLABEL[t.phase] || t.phase}`));
    it.appendChild(h('div', 't-text', t.thought));
    if (t.suspect) {
      const nm = ((S.meta || {}).characters || {})[t.suspect] || t.suspect;
      it.appendChild(h('div', 't-sus', `怀疑：${nm}`));
    }
    if (t.relation) it.appendChild(h('div', 't-sus', `线索：${t.relation}`));
    box.appendChild(it);
  });
}

const NODE_COLOR = { person: '#e0a458', clue: '#7aa7e8', place: '#6cc08d', motive: '#e07078' };

function renderGraphSvg(g) {
  const box = $('#d-body');
  const nodes = (g.nodes || []).slice(0, 16);
  const edges = g.edges || [];
  if (!nodes.length) {
    box.appendChild(h('div', 'empty-tip', '这张图谱还是空的，等他听到更多线索。'));
    return;
  }
  const W = 380, H = 300, cx = W / 2, cy = H / 2;
  const persons = nodes.filter((n) => n.type === 'person');
  const others = nodes.filter((n) => n.type !== 'person');
  const pos = {};
  persons.forEach((n, i) => {
    const a = -Math.PI / 2 + i * 2 * Math.PI / Math.max(persons.length, 1);
    pos[n.id] = { x: cx + Math.cos(a) * 120, y: cy + Math.sin(a) * 96 };
  });
  others.forEach((n, i) => {
    const a = -Math.PI / 2 + i * 2 * Math.PI / Math.max(others.length, 1);
    pos[n.id] = { x: cx + Math.cos(a) * 76, y: cy + Math.sin(a) * 58 };
  });
  const wrap = h('div', 'g-wrap');
  const parts = [`<svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">`];
  edges.forEach((e) => {
    const a = pos[e.s], b = pos[e.t];
    if (!a || !b) return;
    parts.push(`<line x1="${a.x.toFixed(1)}" y1="${a.y.toFixed(1)}" x2="${b.x.toFixed(1)}" y2="${b.y.toFixed(1)}" stroke="#2b3441" stroke-width="1.2"/>`);
  });
  // 标签避让：同一高度附近的标签依次下移，别叠在一起
  const placed = [];
  nodes.forEach((n) => {
    const p = pos[n.id];
    if (!p) return;
    const col = NODE_COLOR[n.type] || '#8a93a2';
    const r = n.type === 'person' ? 12 : 7;
    parts.push(`<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${r}" fill="${col}" fill-opacity="0.18" stroke="${col}" stroke-width="1.3"/>`);
    let ly = p.y + (n.type === 'person' ? 24 : 18);
    for (let guard = 0; guard < 6; guard++) {
      const clash = placed.some((q) => Math.abs(q.x - p.x) < 42 && Math.abs(q.y - ly) < 11);
      if (!clash) break;
      ly += 10;
    }
    placed.push({ x: p.x, y: ly });
    parts.push(`<text x="${p.x.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" font-size="${n.type === 'person' ? 11 : 9.5}" fill="#c3cad6">${escapeXml(n.label)}</text>`);
  });
  parts.push('</svg>');
  wrap.innerHTML = parts.join('');
  box.appendChild(wrap);
  const legend = h('div', 'g-legend');
  [['person', '人物'], ['clue', '线索'], ['place', '地点'], ['motive', '动机']].forEach(([k, label]) => {
    const item = h('span');
    const dot = h('i');
    dot.style.background = NODE_COLOR[k];
    item.appendChild(dot);
    item.appendChild(document.createTextNode(label));
    legend.appendChild(item);
  });
  box.appendChild(legend);
}

function escapeXml(v) {
  return String(v).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

function renderGoals(d) {
  const box = $('#d-body');
  const goals = d.goals || [];
  if (!goals.length) {
    box.appendChild(h('div', 'empty-tip', '这个角色没有写任务。'));
    return;
  }
  const results = S.goalResults || [];
  goals.forEach((g) => {
    const hit = results.find((x) => x.character === d.id && x.goal === g);
    const it = h('div', 'goal-item' + (hit ? (hit.done ? ' done' : ' fail') : ''));
    it.appendChild(h('div', null, g));
    if (hit) it.appendChild(h('div', 'g-res', (hit.done ? '达成：' : '未达成：') + hit.reason));
    else it.appendChild(h('div', 'g-res', '未结算'));
    box.appendChild(it);
  });
}

/* ---------------- 剧本上传 ---------------- */
async function loadScripts() {
  try {
    const r = await fetch('/api/scripts');
    const d = await r.json();
    const sel = $('#in-script');
    const cur = sel.value;
    sel.textContent = '';
    // 数据库里已确认的剧本优先（中文名，值 db:<script_id>）；
    // 再列未进数据库的 YAML 文件——同一剧本以数据库条目为准，不重复出现。
    const dbScripts = d.db_scripts || [];
    const covered = new Set(dbScripts.map((s) => s.source_file).filter(Boolean));
    dbScripts.forEach((s) => {
      const o = h('option', null, s.name); o.value = 'db:' + s.script_id; sel.appendChild(o);
    });
    (d.scripts || []).filter((n) => !covered.has(n)).forEach((n) => {
      const o = h('option', null, n); o.value = n; sel.appendChild(o);
    });
    if (cur && [...sel.options].some((o) => o.value === cur)) sel.value = cur;
  } catch (_) {}
}

async function uploadScript(name, content) {
  const msg = $('#up-msg');
  msg.className = 'up-msg';
  msg.textContent = '保存中…';
  try {
    const r = await fetch('/api/scripts/upload', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, content }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    if (d.ok) {
      msg.textContent = `已保存 ${d.name}` + (d.warnings.length ? `（${d.warnings.length} 条提醒）` : '');
      await loadScripts();
      $('#in-script').value = d.name;
    } else {
      msg.className = 'up-msg err';
      msg.textContent = '校验未通过：' + (d.errors[0] || '');
    }
  } catch (e) {
    msg.className = 'up-msg err';
    msg.textContent = '上传失败：' + e.message;
  }
}

/* ---------------- 阶段与输入 ---------------- */
function applyAuto(m) {
  const isAuto = (m.mode || 'pvp') === 'auto';
  $('#auto-panel').classList.toggle('hidden', !isAuto);
  if (!isAuto) return;

  // 轮数下拉：按剧本轮数（默认）+ 1~N 手动选，N 取剧本轮数与当前已选的较大值
  const scriptRounds = Math.max(1, parseInt(m.script_rounds, 10) || 2);
  const sel = $('#in-rounds');
  if (sel) {
    const prev = sel.value;
    const maxN = Math.max(scriptRounds, parseInt(prev, 10) || 0);
    const opts = [['0', `按剧本轮数（${scriptRounds} 轮）`]];
    for (let i = 1; i <= maxN; i++) opts.push([String(i), `${i} 轮`]);
    sel.innerHTML = opts.map(([v, t]) => `<option value="${v}">${t}</option>`).join('');
    sel.value = prev || '0';
  }

  const btn = $('#btn-auto');
  const running = !!m.auto_running;
  btn.disabled = running || m.phase === 'end';
  btn.textContent = running ? '运行中…' : (m.phase === 'end' ? '已结束' : '开始');
  $('#auto-hint').textContent = running
    ? 'AI 正在推理，页面会自动刷新。'
    : (m.phase === 'end' ? '本局结束，可查看结算。'
       : `全 AI 自动推进，默认按剧本 ${scriptRounds} 轮跑完（含最后一轮线索）。`);
}

function applyPhase(phase) {
  // 输入条已删：只剩“推进阶段”一个手动控制
  $('#btn-next').disabled = phase === 'end';
}

function setRoleBadge() {
  const t = $('#role-line');
  if (t) t.textContent = S.roleName || '旁观';
}

/* ---------------- 绑定 ---------------- */
$('#btn-create').onclick = createRoom;
if ($('#in-game-type')) { $('#in-game-type').onchange = syncGameTypeUI; syncGameTypeUI(); }
$('#btn-next').onclick = () => send({ type: 'next' });
$('#btn-state').onclick = () => send({ type: 'state' });
$('#d-close').onclick = closeDrawer;
$('#drawer-mask').onclick = closeDrawer;
document.querySelectorAll('.dtab').forEach((t) => {
  t.onclick = () => { S.drawerTab = t.dataset.dtab; renderDrawerTab(); };
});

/* ---------------- 素材投放 ---------------- */
function lobbyMsg(text, isErr) {
  const el = $('#up-msg');
  el.textContent = text;
  el.className = 'up-msg' + (isErr ? ' err' : '');
}

const ASSET_ICON = { image: '图', audio: '音频', video: '视频', doc: '文档' };
const TEXT_FILE = /\.(txt|md|csv|json|ya?ml)$/i;

function renderAssets() {
  const box = $('#asset-tray');
  box.textContent = '';
  box.classList.toggle('hidden', !S.assets.length);
  S.assets.forEach((a) => {
    const chip = h('div', 'asset-chip');
    if (a.kind === 'image') {
      const im = h('img');
      im.src = a.url; im.alt = a.name;
      chip.appendChild(im);
    } else {
      chip.appendChild(h('span', 'asset-ico', ASSET_ICON[a.kind] || '文档'));
    }
    const meta = h('div', 'asset-meta');
    meta.appendChild(h('div', 'asset-name', a.name));
    meta.appendChild(h('code', null, a.id));
    chip.appendChild(meta);
    const x = h('button', 'asset-x', '×');
    x.title = '从这次整理里移除（文件仍留在素材库）';
    x.onclick = () => {
      S.assets = S.assets.filter((z) => z.id !== a.id);
      renderAssets();
    };
    chip.appendChild(x);
    box.appendChild(chip);
  });
  // 拼图下拉只列图片素材
  const sel = $('#sel-sheet');
  if (sel) {
    const keep = sel.value;
    sel.textContent = '';
    const imgs = S.assets.filter((a) => a.kind === 'image');
    imgs.forEach((a) => {
      const o = h('option', null, `${a.name} · ${a.id}`);
      o.value = a.id;
      sel.appendChild(o);
    });
    if (imgs.some((a) => a.id === keep)) sel.value = keep;
    else if (imgs.length) sel.value = imgs[imgs.length - 1].id;
    sel.disabled = !imgs.length;
  }
  // 文档下拉只列 doc 素材（Word / PDF / 文本），供裁线索
  const dsel = $('#sel-doc');
  if (dsel) {
    const keep = dsel.value;
    dsel.textContent = '';
    const docs = S.assets.filter((a) => a.kind === 'doc' && (a.text || a.excerpt));
    docs.forEach((a) => {
      const o = h('option', null, `${a.name} · ${a.id}`);
      o.value = a.id;
      dsel.appendChild(o);
    });
    if (docs.some((a) => a.id === keep)) dsel.value = keep;
    else if (docs.length) dsel.value = docs[docs.length - 1].id;
    dsel.disabled = !docs.length;
  }
  // 手册编译下拉同步刷新
  if (typeof fillManualSelect === 'function') fillManualSelect();
}

function appendText(text) {
  const el = $('#in-script-text');
  const start = el.selectionStart == null ? el.value.length : el.selectionStart;
  const end = el.selectionEnd == null ? start : el.selectionEnd;
  el.value = el.value.slice(0, start) + text + el.value.slice(end);
  el.selectionStart = el.selectionEnd = start + text.length;
}

// 二进制直传：文件原样 POST，不经 base64/JSON。批量拖图时不会因为
// data URL 膨胀撑爆请求体，也不会让一张失败拖累整批。
async function uploadFileRaw(file) {
  const q = new URLSearchParams({ name: file.name || 'pasted', mime: file.type || '' });
  const r = await fetch('/api/assets/upload?' + q.toString(), {
    method: 'POST',
    headers: { 'Content-Type': file.type || 'application/octet-stream' },
    body: file,
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
  if (!S.assets.some((a) => a.id === d.id)) S.assets.push(d);
  renderAssets();
  return d;
}

async function handleFiles(files) {
  const list = Array.from(files || []);
  if (!list.length) return;
  lobbyMsg(`正在收下 ${list.length} 个文件……`);
  let ok = 0;
  const failed = [];
  // 逐个独立处理：一张失败不影响其余；全部结束后一次性汇总，避免
  // lobbyMsg 被每张覆盖、只看到最后一条而误以为"只进了一部分"。
  for (const f of list) {
    try {
      if (TEXT_FILE.test(f.name) && f.size < 2 * 1024 * 1024) {
        const text = await f.text();
        if (/\.ya?ml$/i.test(f.name) && /^\s*meta\s*:/m.test(text)) {
          $('#in-script-text').value = text;
          $('#in-script-name').value = f.name;
        } else {
          appendText(`\n\n===== ${f.name} =====\n${text}`);
        }
      } else {
        await uploadFileRaw(f);
      }
      ok += 1;
    } catch (e) {
      failed.push(`${f.name}（${e.message}）`);
    }
  }
  if (failed.length) {
    lobbyMsg(`收下 ${ok}/${list.length} 个文件；失败 ${failed.length}：${failed.join('；')}`, true);
  } else {
    lobbyMsg(`全部收下 ${ok} 个文件`);
  }
}

$('#in-script-text').addEventListener('paste', async (e) => {
  const cd = e.clipboardData;
  if (!cd) return;
  const files = Array.from(cd.items || [])
    .filter((i) => i.kind === 'file').map((i) => i.getAsFile()).filter(Boolean);
  if (!files.length) return;              // 纯文字交给浏览器默认插入
  e.preventDefault();
  const text = cd.getData('text/plain');
  if (text) appendText(text);
  await handleFiles(files);
});

const dropArea = $('#drop-area');
['dragenter', 'dragover'].forEach((ev) => dropArea.addEventListener(ev, (e) => {
  e.preventDefault();
  dropArea.classList.add('drag');
}));
['dragleave', 'drop'].forEach((ev) => dropArea.addEventListener(ev, (e) => {
  e.preventDefault();
  dropArea.classList.remove('drag');
}));
dropArea.addEventListener('drop', async (e) => {
  const files = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
  const text = e.dataTransfer ? e.dataTransfer.getData('text/plain') : '';
  if (text && !files.length) appendText(text);
  if (files.length) await handleFiles(files);
});

$('#file-any').onchange = (e) => {
  handleFiles(Array.from(e.target.files || []));
  e.target.value = '';
};

function renderSplitResult(d) {
  const box = $('#card-result');
  box.textContent = '';
  box.classList.remove('hidden');
  const head = h('div', 'split-head');
  head.appendChild(h('b', null, `✂️ 切出 ${d.count} 张卡`));
  head.appendChild(h('span', 'mini', `内部卡 ${d.internal_count} 张 · ${d.vl_used ? '已读卡面' : '未读卡面（仅切图）'}`));
  const apply = h('button', 'btn tiny ghost', '写入编辑框');
  apply.onclick = () => {
    $('#in-script-text').value = d.merged_yaml;
    lobbyMsg(`已写入 ${d.count} 条线索，检查 media 与 holder 后保存`);
  };
  head.appendChild(apply);
  box.appendChild(head);
  const grid = h('div', 'split-grid');
  d.cards.forEach((c) => {
    const card = h('div', 'split-card');
    if (c.asset && c.asset.url) {
      const im = h('img'); im.src = c.asset.url; im.alt = c.name;
      card.appendChild(im);
    }
    const meta = h('div', 'split-meta');
    meta.appendChild(h('b', null, `#${c.number} ${c.name}`));
    if (c.kind === 'internal') meta.appendChild(h('span', 'seal', '内部 · 封存'));
    meta.appendChild(h('small', null, `${c.place} · ${c.rotated}`));
    card.appendChild(meta);
    grid.appendChild(card);
  });
  box.appendChild(grid);
}

function renderDocSplitResult(d) {
  const box = $('#doc-result');
  box.textContent = '';
  box.classList.remove('hidden');
  const head = h('div', 'split-head');
  head.appendChild(h('b', null, `裁出 ${d.count} 条线索`));
  head.appendChild(h('span', 'mini',
    `批次 ${Object.entries(d.batches || {}).map(([r,n]) => `${r}轮${n}条`).join(' · ')} · 阵营卡 ${d.camp_count} 张`));
  box.appendChild(head);
  const grid = h('div', 'split-grid');
  Object.entries(d.clues || {}).forEach(([cid, c]) => {
    const card = h('div', 'split-card');
    const meta = h('div', 'split-meta');
    meta.appendChild(h('b', null, `${cid} ${c.name}`));
    if (c.camp_change) meta.appendChild(h('span', 'seal',
      `阵营→${c.camp_change.to === 'ghost' ? '鬼' : '人'}`));
    const r = (c.dm || {}).round;
    meta.appendChild(h('small', null, r ? `第${r}轮发放` : 'DM处'));
    meta.appendChild(h('div', 'mini', (c.desc || '').slice(0, 60)));
    card.appendChild(meta);
    grid.appendChild(card);
  });
  box.appendChild(grid);
  // 显示导入行，默认带上当前剧本名
  $('#doc-import-row').classList.remove('hidden');
  if (!$('#in-doc-target').value.trim()) {
    const cur = ($('#in-script-name').value || '').trim();
    $('#in-doc-target').value = cur.endsWith('.yaml') ? cur : '剧本1.yaml';
  }
}

$('#btn-split-doc').onclick = async () => {
  const id = $('#sel-doc').value;
  if (!id) { lobbyMsg('先添加一份 Word / 文本文档（如主持人手册）', true); return; }
  const btn = $('#btn-split-doc');
  btn.disabled = true;
  lobbyMsg('裁判正在按编号批次裁线索……');
  try {
    const r = await fetch('/api/clues/split-doc', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ asset_id: id }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    S.lastDocSplit = { ...d, asset_id: id };
    renderDocSplitResult(d);
    lobbyMsg(`裁出 ${d.count} 条线索（阵营卡 ${d.camp_count} 张）。填好剧本名可「导入为官方线索」`);
  } catch (e) {
    lobbyMsg('裁线索失败：' + e.message, true);
  } finally {
    btn.disabled = false;
  }
};

$('#btn-doc-import').onclick = async () => {
  if (!S.lastDocSplit) { lobbyMsg('先裁一次 Word 线索', true); return; }
  const target = $('#in-doc-target').value.trim();
  if (!target.endsWith('.yaml')) { lobbyMsg('剧本名要以 .yaml 结尾', true); return; }
  if (!confirm(`把裁出的 ${S.lastDocSplit.count} 条线索导入「${target}」？原文件会备份为 .bak`)) return;
  const btn = $('#btn-doc-import');
  btn.disabled = true;
  try {
    const r = await fetch('/api/clues/split-doc', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ asset_id: S.lastDocSplit.asset_id,
                             import_to: target, replace: true }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    lobbyMsg(`已导入 ${d.count} 条到「${target}」（备份 ${d.backup}）。刷新剧本列表即可用`);
    if (d.warnings && d.warnings.length) lobbyMsg('校验提示：' + d.warnings.join('；'), true);
  } catch (e) {
    lobbyMsg('导入失败：' + e.message, true);
  } finally {
    btn.disabled = false;
  }
};

$('#btn-split-cards').onclick = async () => {
  const id = $('#sel-sheet').value;
  if (!id) { lobbyMsg('先粘贴或拖入一张含多张线索卡的拼图', true); return; }
  const btn = $('#btn-split-cards');
  btn.disabled = true;
  lobbyMsg('裁判正在切卡、摆正、逐张读字……约 10~30 秒');
  try {
    const r = await fetch('/api/cards/split', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ asset_id: id, use_vl: true,
                             base_yaml: $('#in-script-text').value.trim() }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    S.lastSplit = d;
    renderSplitResult(d);
    if (!$('#in-script-text').value.trim()) $('#in-script-text').value = d.merged_yaml;
    lobbyMsg(`切出 ${d.count} 张卡（其中 ${d.internal_count} 张判为玩家内部卡，正文对裁判封存）`);
    (d.assets || []).forEach((a) => {
      if (!S.assets.some((z) => z.id === a.id)) S.assets.push(a);
    });
    renderAssets();
  } catch (e) {
    lobbyMsg('切卡失败：' + e.message, true);
  } finally {
    btn.disabled = false;
  }
};

$('#btn-ingest').onclick = async () => {
  const text = $('#in-script-text').value.trim();
  if (!text && !S.assets.length) {
    lobbyMsg('先贴点剧本文字，或者把图片 / 音频 / 文档拖进来', true);
    return;
  }
  const btn = $('#btn-ingest');
  btn.disabled = true;
  lobbyMsg('裁判正在读素材、分配线索……大约 20~60 秒');
  try {
    const r = await fetch('/api/scripts/ingest', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: $('#in-script-name').value.trim() || 'pasted.yaml',
        text,
        assets: S.assets.map((a) => a.id),
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    if (d.yaml) $('#in-script-text').value = d.yaml;
    if (d.ok) {
      lobbyMsg(`已生成 ${d.name}` + ((d.warnings || []).length ? `（${d.warnings.length} 条提醒）` : ''));
      await loadScripts();
      $('#in-script').value = d.name;
    } else {
      lobbyMsg('结构还差一点，已填回编辑框，改完点「保存当前 YAML」：'
        + ((d.errors || [])[0] || ''), true);
    }
  } catch (e) {
    lobbyMsg('整理失败：' + e.message, true);
  } finally {
    btn.disabled = false;
  }
};

$('#btn-upload-text').onclick = () => {
  const name = $('#in-script-name').value.trim() || 'pasted.yaml';
  const text = $('#in-script-text').value.trim();
  if (!text) { lobbyMsg('编辑框是空的', true); return; }
  uploadScript(name, text);
};

$('#file-yaml').onchange = (e) => {
  const f = e.target.files && e.target.files[0];
  if (!f) return;
  const rd = new FileReader();
  rd.onload = () => uploadScript(f.name, rd.result);
  rd.readAsText(f, 'utf-8');
};

// 每轮发言密度档位 -> 后端参数
const DENSITY = {
  minimal: { chat_rounds: 1, search_times: 2, private_time_limit: 60, ask_times: 1 },
  normal:  { chat_rounds: 2, search_times: 3, private_time_limit: 120, ask_times: 2 },
  rich:    { chat_rounds: 3, search_times: 4, private_time_limit: 180, ask_times: 3 },
};

$('#btn-auto').onclick = async () => {
  if (!S.room) return;
  const rounds = parseInt($('#in-rounds').value, 10) || 0;  // 0 = 按剧本轮数
  const density = DENSITY[$('#in-density').value] || DENSITY.normal;
  $('#btn-auto').disabled = true;
  $('#auto-hint').textContent = '启动中…';
  try {
    const r = await fetch(`/api/rooms/${S.room}/auto`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rounds, delay: 0.4, ...density, round_time_limit: 180 }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    const actual = d.rounds || rounds;
    const who = d.by_script ? `按剧本 ${actual} 轮` : `${actual} 轮`;
    $('#auto-hint').textContent = `AI 正在${who}推理（每轮公聊 ${density.chat_rounds} 轮，每轮上限 3 分钟），页面会自动刷新。`;
  } catch (e) {
    $('#auto-hint').textContent = '启动失败：' + e.message;
    $('#btn-auto').disabled = false;
  }
};

$('#btn-share').onclick = async () => {
  try {
    await navigator.clipboard.writeText(location.href);
    $('#btn-share').textContent = '已复制';
    setTimeout(() => { $('#btn-share').textContent = '邀请链接'; }, 1600);
  } catch (_) { prompt('复制这个链接给朋友：', location.href); }
};

/* ---------------- 视图切换：边栏六模块 ---------------- */
const VIEW_META = {
  home: ['首页', '正在进行的对局和剧本库。'],
  upload: ['上传剧本', '把手册、角色本、线索卡拖进来，裁判编译进剧本库。'],
  start: ['开始游戏', '选一个已确认的剧本，开一桌。'],
  referee: ['裁判页面', ''],
  admin: ['管理页面', '模块、评分和管理后台。'],
  settings: ['设置参数', '厂家、模型和参数。改完只对新开的局生效。'],
};
let currentView = 'home';
function showView(name) {
  currentView = name;
  document.querySelectorAll('.portal-tabs .tab')
    .forEach((b) => b.classList.toggle('active', b.dataset.view === name));
  document.querySelectorAll('.view')
    .forEach((v) => v.classList.toggle('active', v.dataset.view === name));
  const head = $('#pagehead');
  const meta = VIEW_META[name] || ['', ''];
  if (head) head.style.display = name === 'referee' ? 'none' : '';
  const t = $('#view-title'); if (t) t.textContent = meta[0];
  const s = $('#view-sub'); if (s) s.textContent = meta[1];
  if (name === 'home') { loadRooms(); loadLibrary(); }
  if (name === 'upload') { loadCompileList(); fillManualSelect(); }
  if (name === 'start') { loadScripts(); loadModelSnapshotPreview(); }
  if (name === 'settings' && window.loadSettingsPage) window.loadSettingsPage();
}

async function loadRooms() {
  const list = $('#room-list');
  const msg = $('#room-list-msg');
  if (!list) return;
  try {
    const r = await fetch('/api/rooms');
    const rooms = await r.json();
    list.textContent = '';
    if (!rooms.length) {
      list.appendChild(h('p', 'empty', '现在没有对局，去「开始游戏」开一桌。'));
      if (msg) msg.textContent = '';
      return;
    }
    rooms.forEach((m) => {
      const card = h('div', 'room-card', null);
      const main = h('div', 'r-main', null);
      main.appendChild(h('div', 'r-script', m.script || m.room));
      const meta = h('div', 'r-meta', null);
      const phase = PLABEL[m.phase] || m.phase || '—';
      meta.innerHTML =
        `<span>房间 ${esc(m.room)}</span>` +
        `<span>${esc(phase)}</span>` +
        `<span>第 ${m.round} 轮</span>` +
        `<span>${m.seq} 条记录</span>`;
      main.appendChild(meta);
      card.appendChild(main);
      list.appendChild(card);
    });
    if (msg) msg.textContent = `共 ${rooms.length} 个房间。进房要房间号和令牌，见下方。`;
  } catch (e) {
    if (msg) msg.textContent = '对局列表加载失败：' + e.message;
  }
}

function joinRoom() {
  const rid = ($('#in-join-room') || {}).value || '';
  const token = ($('#in-join-token') || {}).value || '';
  if (!rid.trim() || !token.trim()) {
    const msg = $('#room-list-msg');
    if (msg) msg.textContent = '进房要填房间号和令牌。';
    return;
  }
  S.room = rid.trim(); S.token = token.trim();
  S.player = ($('#in-name') || {}).value.trim() || '观战';
  location.hash = `r=${S.room}&t=${S.token}&n=${encodeURIComponent(S.player)}`;
  enterGame();
}

async function loadModelSnapshotPreview() {
  const box = $('#model-snapshot-preview');
  if (!box) return;
  try {
    const d = await fetch('/api/model-settings').then((r) => r.json());
    const st = d.settings || {};
    const ag = st.agents || {};
    const names = { referee: '裁判', player: '玩家默认', compile: '编译', admin: '管理' };
    const rows = Object.keys(names).map((k) => {
      const label = names[k];
      const p = ag[k] || {};
      const fast = p.fast_model && p.fast_model !== p.model ? ` / 快问 ${p.fast_model}` : '';
      return `<div class="mp-row"><span>${label}</span><b>${esc(p.model || '—')}${esc(fast)}</b></div>`;
    }).join('');
    const rowsNote = `<div class="mp-row"><span>玩家行</span><b>${st.player_count || 5} 行，按出场顺序对应玩家 A/B/C…</b></div>`;
    const vl = ag.compile && ag.compile.vl_model
      ? `<div class="mp-row"><span>编译视觉</span><b>${esc(ag.compile.vl_model)}</b></div>` : '';
    box.innerHTML = rows + rowsNote + vl;
  } catch (e) {
    box.innerHTML = '<p class="mini">模型配置加载失败：' + esc(e.message) + '</p>';
  }
}

/* ==================== 门户：多面板 ==================== */
const LIB_FILTERS = [
  { id: 'all', label: '全部' },
  { id: 'confirmed', label: '已确认' },
  { id: 'draft', label: '草稿' },
  { id: 'small', label: '≤5 人' },
  { id: 'mid', label: '6-8 人' },
  { id: 'large', label: '9 人+' },
];

function initPortal() {
  // 边栏导航：切视图
  document.querySelectorAll('.portal-tabs .tab').forEach((btn) => {
    btn.onclick = () => showView(btn.dataset.view);
  });
  const bj = $('#btn-join');
  if (bj) bj.onclick = joinRoom;
  const ls = $('#link-settings');
  if (ls) ls.onclick = (e) => { e.preventDefault(); showView('settings'); };

  // 剧本库
  const filters = $('#lib-filters');
  if (filters) {
    LIB_FILTERS.forEach((f, i) => {
      const b = h('button', 'lib-chip' + (i === 0 ? ' on' : ''), f.label);
      b.dataset.filter = f.id;
      b.onclick = () => {
        filters.querySelectorAll('.lib-chip').forEach((x) => x.classList.toggle('on', x === b));
        renderLibrary();
      };
      filters.appendChild(b);
    });
  }
  const search = $('#lib-search');
  if (search) search.oninput = renderLibrary;
  const tagFilter = $('#lib-tag-filter');
  if (tagFilter) tagFilter.onchange = renderLibrary;
  const refresh = $('#btn-lib-refresh');
  if (refresh) refresh.onclick = loadLibrary;

  // 手册编译
  const bcm = $('#btn-compile-manual');
  if (bcm) bcm.onclick = compileManual;

  // 评分（仅主持人）
  const bls = $('#btn-load-scores');
  if (bls) bls.onclick = () => loadScores(false);
  const brs = $('#btn-recompute-scores');
  if (brs) brs.onclick = () => loadScores(true);

  // 模块化调度
  const blm = $('#btn-load-modules');
  if (blm) blm.onclick = loadModules;

  // 点击卡片 → 打开编译详情（数据库剧本当前用于确认与发放，不直接建房）
  const grid = $('#lib-grid');
  if (grid) {
    grid.addEventListener('click', (e) => {
      const card = e.target.closest('.lib-card');
      if (!card || !card.dataset.id) return;
      showView('upload');
      showCompileDetail(card.dataset.id);
    });
  }
}

async function loadLibrary() {
  const grid = $('#lib-grid');
  if (!grid) return;
  grid.textContent = '加载中…';
  try {
    const r = await fetch('/api/director/scripts');
    const d = await r.json();
    S.library = d.scripts || [];
    renderLibrary();
  } catch (e) {
    grid.textContent = '';
    const p = h('p', 'up-msg', '加载失败：' + e.message);
    grid.appendChild(p);
  }
}

function _libMatch(item, filter) {
  const n = item.player_count || 0;
  const st = item.status || 'draft';
  if (filter === 'confirmed') return st === 'confirmed';
  if (filter === 'draft') return st !== 'confirmed';
  if (filter === 'small') return n > 0 && n <= 5;
  if (filter === 'mid') return n >= 6 && n <= 8;
  if (filter === 'large') return n >= 9;
  return true;
}

function refreshTagOptions() {
  const sel = $('#lib-tag-filter');
  if (!sel) return;
  const cur = sel.value;
  const tags = [...new Set((S.library || []).flatMap((it) => it.tags || []))].sort();
  sel.textContent = '';
  const all = h('option', null, '全部标签');
  all.value = '';
  sel.appendChild(all);
  tags.forEach((t) => {
    const o = h('option', null, t);
    o.value = t;
    sel.appendChild(o);
  });
  if (tags.includes(cur)) sel.value = cur;
}

function renderLibrary() {
  const grid = $('#lib-grid');
  if (!grid) return;
  grid.textContent = '';
  refreshTagOptions();
  const on = document.querySelector('#lib-filters .lib-chip.on');
  const filter = on ? on.dataset.filter : 'all';
  const kw = (($('#lib-search') || {}).value || '').trim().toLowerCase();
  const tag = (($('#lib-tag-filter') || {}).value || '').trim();
  const items = (S.library || []).filter((it) => {
    if (!_libMatch(it, filter)) return false;
    if (tag && !(it.tags || []).includes(tag)) return false;
    if (kw && !(it.name || '').toLowerCase().includes(kw) && !(it.id || '').includes(kw)) return false;
    return true;
  });
  if (!items.length) {
    grid.appendChild(h('p', 'empty', '还没有编译过的剧本。去「编译与确认」上传手册，或先在「素材」里导入 YAML。'));
    return;
  }
  items.forEach((it) => {
    const card = h('div', 'lib-card');
    card.dataset.id = it.id;
    card.dataset.name = it.name || it.id;
    card.appendChild(h('b', null, it.name || it.id));
    const meta = [];
    if (it.player_count) meta.push(`${it.player_count} 人`);
    if (it.killer_count) meta.push(`${it.killer_count} 凶`);
    if (it.rounds) meta.push(`${it.rounds} 轮`);
    card.appendChild(h('small', null, meta.join(' · ') || it.id));
    const badge = h('span', 'badge' + (it.status === 'confirmed' ? '' : ' draft'),
      it.status === 'confirmed' ? '已确认' : '草稿');
    card.appendChild(badge);
    (it.tags || []).forEach((t) => {
      card.appendChild(h('span', 'badge tag-badge', t));
    });
    grid.appendChild(card);
  });
}

/* --------- 编译与确认 --------- */
async function loadCompileList() {
  const list = $('#compile-list');
  if (!list) return;
  list.textContent = '加载中…';
  fillManualSelect();
  try {
    const r = await fetch('/api/director/scripts');
    const d = await r.json();
    const items = d.scripts || [];
    list.textContent = '';
    if (!items.length) {
      list.appendChild(h('p', 'empty', '数据库里还没有剧本。选一本手册点「裁判编译手册」。'));
      return;
    }
    items.forEach((it) => {
      const row = h('div', 'compile-row');
      row.appendChild(h('span', 'grow', `${it.name || it.id} · ${it.player_count || '?'} 人 · ${it.status === 'confirmed' ? '已确认' : '草稿'}`));
      const view = h('button', 'btn tiny ghost', '查看');
      view.onclick = () => showCompileDetail(it.id);
      row.appendChild(view);
      if (it.status !== 'confirmed') {
        const ok = h('button', 'btn tiny primary', '确认生效');
        ok.onclick = () => confirmScript(it.id);
        row.appendChild(ok);
      }
      list.appendChild(row);
    });
  } catch (e) {
    list.textContent = '加载失败：' + e.message;
  }
}

async function showCompileDetail(sid) {
  const box = $('#compile-detail');
  if (!box) return;
  box.classList.add('on');
  box.textContent = '加载中…';
  try {
    const r = await fetch('/api/director/scripts/' + encodeURIComponent(sid));
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    box.textContent = '';
    const st = d.stats || {};
    const s = st.script || {};

    const info = h('div', 'cd-sec');
    info.appendChild(h('b', null, `${s.name || sid}　${s.status === 'confirmed' ? '已确认' : '草稿（未生效）'}`));
    info.appendChild(h('div', 'cd-item',
      `角色 ${st.characters || 0} · 线索 ${st.clues || 0} · 步骤 ${st.steps || 0} · 物料 ${st.assets || 0} · 角色剧本 ${st.role_scripts || 0}`));
    if (s.status === 'confirmed') {
      const play = h('button', 'btn tiny primary', '用这个剧本开一局');
      play.style.marginTop = '8px';
      play.onclick = () => createRoomFromDB(sid);
      info.appendChild(play);
      info.appendChild(h('div', 'cd-item',
        '由裁判按流程数据库编排：DM 发言、线索发放、物料展示都走 dm_steps。'));
    }
    box.appendChild(info);

    const warns = (d.logs || []).filter(
      (l) => (l.level === 'warn' || l.level === 'confirm') && !l.resolved);
    const remaining = (d.logs || []).filter(
      (l) => l.level === 'confirm' && !l.resolved).length;
    const wsec = h('div', 'cd-sec');
    wsec.appendChild(h('b', null, `待人工确认（${warns.length}）· 剩余未确认 ${remaining}`));
    // 批量通过：全选 + 选中通过 + 全部通过（只标记单条确认已处理，
    // 整本"确认生效"仍走原有的"确认生效"按钮，不混在一起）
    const head = h('div', 'cd-head');
    const selAll = document.createElement('input');
    selAll.type = 'checkbox';
    selAll.className = 'cd-check-all';
    selAll.title = '全选';
    selAll.onchange = () => {
      document.querySelectorAll('.cd-check').forEach((cb) => { cb.checked = selAll.checked; });
    };
    head.appendChild(selAll);
    head.appendChild(h('span', 'cd-head-label', '全选'));
    const btnSel = h('button', 'btn tiny primary', '批量通过选中');
    btnSel.onclick = async () => {
      const ids = [...document.querySelectorAll('.cd-check:checked')]
        .map((cb) => parseInt(cb.dataset.logId, 10)).filter((n) => !Number.isNaN(n));
      if (!ids.length) { lobbyMsg('先勾选要通过的确认项', true); return; }
      try {
        const res = await confirmLogs(sid, { log_ids: ids });
        lobbyMsg(`已通过 ${res.resolved} 条，剩余未确认 ${res.remaining}`);
        showCompileDetail(sid);
      } catch (e) { lobbyMsg('批量通过失败：' + e.message, true); }
    };
    head.appendChild(btnSel);
    const btnAll = h('button', 'btn tiny ghost', '全部通过');
    btnAll.onclick = async () => {
      try {
        const res = await confirmLogs(sid, { all: true });
        lobbyMsg(`已通过 ${res.resolved} 条，剩余未确认 ${res.remaining}`);
        showCompileDetail(sid);
      } catch (e) { lobbyMsg('全部通过失败：' + e.message, true); }
    };
    head.appendChild(btnAll);
    wsec.appendChild(head);
    const wl = h('div', 'cd-list');
    if (!warns.length) wl.appendChild(h('div', 'cd-item', '没有需要确认的项'));
    warns.forEach((l) => {
      const row = h('div', 'cd-item ' + (l.level === 'confirm' ? 'cd-confirm' : 'cd-warn'));
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'cd-check';
      cb.dataset.logId = l.id;
      row.appendChild(cb);
      row.appendChild(h('span', null, (l.level === 'confirm' ? '待确认：' : '注意：') + l.message));
      wl.appendChild(row);
    });
    wsec.appendChild(wl);
    box.appendChild(wsec);

    const steps = (d.steps || []).slice(0, 12);
    const ssec = h('div', 'cd-sec');
    ssec.appendChild(h('b', null, `流程步骤（前 ${steps.length} 条）`));
    const sl = h('div', 'cd-list');
    steps.forEach((x) => {
      const pl = x.payload || {};
      const txt = pl.text || pl.clue || pl.name || '';
      sl.appendChild(h('div', 'cd-item',
        `R${x.round} · ${x.phase} · ${x.action_type}${txt ? '：' + String(txt).slice(0, 50) : ''}`));
    });
    ssec.appendChild(sl);
    box.appendChild(ssec);
    renderAssetSection(box, sid);
  } catch (e) {
    box.textContent = '加载失败：' + e.message;
  }
}

/* --------- 物料（NPC / 音频 / 地图 / 道具） --------- */
async function renderAssetSection(box, sid) {
  const sec = h('div', 'cd-sec');
  sec.appendChild(h('b', null, '物料（NPC / 音频 / 地图 / 道具）'));
  const listBox = h('div', 'cd-list');
  listBox.textContent = '加载中…';
  sec.appendChild(listBox);

  // 新增物料的行
  const addRow = h('div', 'up-row mt6');
  const selType = document.createElement('select');
  [['npc', 'NPC'], ['audio', '音频'], ['map', '地图'], ['photo', '照片'], ['prop', '道具']]
    .forEach(([v, t]) => { const o = h('option', null, t); o.value = v; selType.appendChild(o); });
  const inName = h('input', null, ''); inName.placeholder = '名称';
  const inRound = h('input', null, ''); inRound.type = 'number'; inRound.min = 1; inRound.value = 1;
  const inLines = h('input', null, ''); inLines.placeholder = 'NPC 台词（多句用 | 分隔）';
  const btnAdd = h('button', 'btn tiny primary', '新增物料');
  addRow.appendChild(selType); addRow.appendChild(inName);
  addRow.appendChild(inRound); addRow.appendChild(inLines); addRow.appendChild(btnAdd);
  sec.appendChild(addRow);

  const msg = h('p', 'up-msg', '');
  sec.appendChild(msg);
  box.appendChild(sec);

  const load = async () => {
    try {
      const r = await fetch('/api/director/assets/' + encodeURIComponent(sid));
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
      listBox.textContent = '';
      if (!(d.assets || []).length) {
        listBox.appendChild(h('div', 'cd-item', '还没有物料。手册编译时会自动登记；也可以在上面手动新增。'));
        return;
      }
      (d.assets || []).forEach((a) => {
        const row = h('div', 'cd-item');
        const bound = a.media_id ? '已绑定素材' : '未绑定素材';
        row.appendChild(h('span', null,
          `R${a.round} · ${a.type} · ${a.name || '(无名)'} · ${a.trigger} · ${bound}`));
        if (a.type === 'npc' && (a.payload || {}).lines) {
          row.appendChild(h('div', 'cd-item',
            '台词：' + ((a.payload.lines || []).join(' / ') || '（无）')));
        }
        const inMid = h('input', null, ''); inMid.placeholder = '素材 id';
        const bind = h('button', 'btn tiny ghost', '绑定');
        bind.onclick = async () => {
          const mid = (inMid.value || '').trim();
          if (!mid) { msg.textContent = '先填素材 id'; return; }
          try {
            const rr = await fetch(`/api/director/assets/${encodeURIComponent(sid)}/link`, {
              method: 'POST', headers: _modHeaders(),
              body: JSON.stringify({ name: a.name, media_id: mid, round: a.round }),
            });
            const dd = await rr.json();
            if (!rr.ok) throw new Error(dd.detail || ('HTTP ' + rr.status));
            msg.textContent = `已绑定「${a.name}」`;
            load();
          } catch (e2) { msg.textContent = '绑定失败：' + e2.message; }
        };
        row.appendChild(inMid); row.appendChild(bind);
        listBox.appendChild(row);
      });
    } catch (e) {
      listBox.textContent = '物料加载失败：' + e.message;
    }
  };

  btnAdd.onclick = async () => {
    const name = (inName.value || '').trim();
    if (!name) { msg.textContent = '先填物料名称'; return; }
    const lines = (inLines.value || '').split('|').map((s) => s.trim()).filter(Boolean);
    try {
      const r = await fetch('/api/director/assets/' + encodeURIComponent(sid), {
        method: 'POST', headers: _modHeaders(),
        body: JSON.stringify({
          type: selType.value, name, round: parseInt(inRound.value || '1', 10),
          trigger: 'phase_start', lines,
        }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
      msg.textContent = `已新增「${name}」`;
      inName.value = ''; inLines.value = '';
      load();
    } catch (e) {
      msg.textContent = '新增失败：' + e.message;
    }
  };

  load();
}

async function confirmLogs(sid, body) {
  const r = await fetch('/api/director/confirm-logs', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ script_id: sid, ...body }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
  return d;
}

async function confirmScript(sid) {
  if (!confirm(`确认「${sid}」生效？确认后可用于建房。`)) return;
  try {
    const r = await fetch('/api/director/confirm?script_id=' + encodeURIComponent(sid),
      { method: 'POST' });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    lobbyMsg('已确认生效');
    loadCompileList();
  } catch (e) {
    lobbyMsg('确认失败：' + e.message, true);
  }
}

async function createRoomFromDB(sid) {
  const name = (($('#in-name') || {}).value || '').trim() || '玩家';
  try {
    const r = await fetch('/api/rooms', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ script_id: sid, player_name: name }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    S.room = d.room; S.token = d.token; S.player = name;
    location.hash = `r=${d.room}&t=${d.token}&n=${encodeURIComponent(name)}`;
    enterGame();
  } catch (e) {
    lobbyMsg('建房失败：' + e.message, true);
  }
}

function fillManualSelect() {
  const sel = $('#sel-manual');
  if (!sel || !S.assets) return;
  const keep = sel.value;
  sel.textContent = '';
  const docs = S.assets.filter((a) => a.kind === 'doc' && a.text);
  docs.forEach((a) => {
    const o = h('option', null, `${a.name} · ${a.id}`);
    o.value = a.id;
    sel.appendChild(o);
  });
  if (docs.some((a) => a.id === keep)) sel.value = keep;
  else if (docs.length) sel.value = docs[docs.length - 1].id;
  sel.disabled = !docs.length;
}

async function compileManual() {
  const aid = $('#sel-manual').value;
  const msg = $('#compile-msg');
  if (!aid) { lobbyMsg('先在「素材」里上传一本手册（PDF / Word / 文本）', true); return; }
  const sid = 'm_' + Date.now().toString(36);
  const btn = $('#btn-compile-manual');
  btn.disabled = true;
  if (msg) msg.textContent = '裁判正在读手册、抽流程、切线索……约 1~3 分钟，请勿关闭页面。';
  try {
    const r = await fetch('/api/director/compile-manual', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ script_id: sid, asset_id: aid }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    if (msg) {
      msg.textContent = `编译完成：${d.name}｜线索 ${d.clues} · 步骤 ${d.steps} · 物料 ${d.assets} · 角色 ${d.characters}` +
        (d.notes && d.notes.length ? `｜${d.notes.length} 项待人工确认` : '');
    }
    loadCompileList();
    showCompileDetail(sid);
  } catch (e) {
    if (msg) msg.textContent = '编译失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

/* --------- 评分（仅主持人） --------- */
function _scoreHeaders() {
  const t = (($('#in-score-token') || {}).value || '').trim();
  return t ? { 'x-referee-token': t } : {};
}

async function loadScores(recompute) {
  const room = (($('#in-score-room') || {}).value || '').trim();
  const msg = $('#score-msg');
  const list = $('#score-list');
  if (!room) { if (msg) msg.textContent = '先填房间号'; return; }
  if (msg) msg.textContent = recompute ? '裁判正在重算（含扮演评估，可能较慢）…' : '加载中…';
  try {
    let url = `/api/director/scores/${encodeURIComponent(room)}`;
    let opt = { method: 'GET', headers: _scoreHeaders() };
    if (recompute) {
      url += '?use_llm=true';
      opt = { method: 'POST', headers: _scoreHeaders() };
    }
    const r = await fetch(url, opt);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    const cards = d.cards || (d.cards === undefined && d.ok ? [] : []);
    if (msg) msg.textContent = cards.length ? `共 ${cards.length} 张评分卡` : '本局还没有评分（对局结束后自动生成）';
    renderScores(cards);
  } catch (e) {
    if (msg) msg.textContent = '失败：' + e.message;
    if (list) list.textContent = '';
  }
}

function renderScores(cards) {
  const list = $('#score-list');
  if (!list) return;
  list.textContent = '';
  (cards || []).forEach((c) => {
    const card = h('div', 'score-card');
    const top = h('div', 'score-top');
    top.appendChild(h('b', null, `#${c.rank || '-'}  ${c.name || c.role_id}`));
    top.appendChild(h('span', 'score-total', `总分 ${Number(c.total || 0).toFixed(1)}`));
    card.appendChild(top);

    const dims = c.dims || {};
    const bar = h('div', 'score-dims');
    Object.entries(dims).forEach(([k, v]) => {
      const chip = h('span', 'score-chip');
      chip.appendChild(h('i', null, k));
      chip.appendChild(h('em', null, v == null ? '未评' : Number(v).toFixed(0)));
      bar.appendChild(chip);
    });
    card.appendChild(bar);

    const reasons = c.reasons || {};
    const det = h('div', 'score-reasons');
    Object.entries(reasons).forEach(([k, v]) => {
      if (!v) return;
      det.appendChild(h('div', 'cd-item', `${k}：${v}`));
    });
    card.appendChild(det);
    list.appendChild(card);
  });
}

/* --------- 模块化调度 --------- */
// 模型字段下拉用的百炼全量模型列表：加载模块前拉一次并缓存；
// 拉取失败时为空数组，渲染时回落到 registry 自带的 options。
let _modFullModels = null;
async function _loadModFullModels() {
  if (_modFullModels) return _modFullModels;
  try {
    const r = await fetch('/api/providers/dashscope/models');
    const d = await r.json();
    _modFullModels = (d.models || []).filter(Boolean);
  } catch (e) { _modFullModels = []; }
  return _modFullModels;
}

function _modHeaders() {
  const t = (($('#in-mod-token') || {}).value || '').trim();
  return { 'Content-Type': 'application/json', ...(t ? { 'x-referee-token': t } : {}) };
}

async function loadModules() {
  const msg = $('#mod-msg');
  const sel = $('#sel-mod-script');
  if (!sel) return;
  let sid = sel.value;
  try {
    if (!sel.options.length) {
      const r0 = await fetch('/api/director/scripts');
      const d0 = await r0.json();
      (d0.scripts || []).forEach((it) => {
        const o = h('option', null, `${it.name || it.id}${it.status === 'confirmed' ? '' : '（草稿）'}`);
        o.value = it.id;
        sel.appendChild(o);
      });
      sid = sel.value;
    }
    if (!sid) { if (msg) msg.textContent = '还没有可配置的剧本，先去「编译与确认」编译一本手册'; return; }
    if (msg) msg.textContent = '加载中…';
    const r = await fetch('/api/director/modules/' + encodeURIComponent(sid));
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    if (msg) msg.textContent = `已加载 ${Object.keys(d.modules || {}).length} 个模块（改完逐个保存）`;
    await _loadModFullModels();
    renderModules(d);
  } catch (e) {
    if (msg) msg.textContent = '加载失败：' + e.message;
  }
}

function renderModules(d) {
  const list = $('#mod-list');
  if (!list) return;
  list.textContent = '';
  const sid = (d.script_id || (($('#sel-mod-script') || {}).value || ''));
  const reg = d.registry || [];
  reg.forEach((m) => {
    const cur = (d.modules || {})[m.id] || { enabled: true, params: {} };
    const card = h('div', 'mod-card' + (cur.enabled ? '' : ' off'));

    const head = h('div', 'mod-head');
    const title = h('div', 'mod-title');
    title.appendChild(h('b', null, m.name));
    title.appendChild(h('small', null, m.desc || ''));
    head.appendChild(title);

    const sw = document.createElement('label');
    sw.className = 'mod-switch';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = !!cur.enabled;
    cb.dataset.module = m.id;
    cb.onchange = () => card.classList.toggle('off', !cb.checked);
    sw.appendChild(cb);
    sw.appendChild(h('span', null, '启用'));
    head.appendChild(sw);
    card.appendChild(head);

    const body = h('div', 'mod-params');
    (m.params || []).forEach((p) => {
      const row = h('div', 'mod-row');
      row.appendChild(h('span', 'mod-label', p.label || p.key));
      let input;
      if (p.type === 'bool') {
        input = document.createElement('input');
        input.type = 'checkbox';
        input.checked = !!cur.params[p.key];
      } else if (p.type === 'str' && p.options) {
        input = document.createElement('select');
        let opts = (p.options || []).slice();
        // 模型字段：在原有 options 基础上追加实时拉取的全量模型（去重）；
        // 当前已选值即使不在列表里也要保留选中。
        if ((p.key === 'answer_model' || p.key === 'fast_model') && _modFullModels) {
          for (const m of _modFullModels) if (!opts.includes(m)) opts.push(m);
        }
        const curVal = cur.params[p.key];
        if (curVal && !opts.includes(curVal)) opts.unshift(curVal);
        opts.forEach((op) => {
          const o = h('option', null, op);
          o.value = op;
          input.appendChild(o);
        });
        input.value = cur.params[p.key];
      } else if (p.type === 'str') {
        input = document.createElement('input');
        input.type = 'text';
        input.value = cur.params[p.key] ?? '';
      } else {
        input = document.createElement('input');
        input.type = 'number';
        if (p.type === 'float') input.step = '0.05';
        if (p.min != null) input.min = p.min;
        if (p.max != null) input.max = p.max;
        input.value = cur.params[p.key];
      }
      input.dataset.param = p.key;
      input.className = 'mod-input';
      row.appendChild(input);
      if (p.hint) row.appendChild(h('small', 'mod-hint', p.hint));
      body.appendChild(row);
    });
    card.appendChild(body);

    // 本模块单独配的模型（留空=走全局默认）
    const mrow = h('div', 'mod-row');
    mrow.appendChild(h('span', 'mod-label', '本模块模型（留空=默认）'));
    const minput = document.createElement('input');
    minput.type = 'text';
    minput.className = 'mod-input mod-model-input';
    minput.value = cur.model || '';
    minput.placeholder = '留空=默认';
    mrow.appendChild(minput);
    card.appendChild(mrow);

    const foot = h('div', 'mod-foot');
    const save = h('button', 'btn tiny primary', '保存');
    save.onclick = () => saveModule(sid, m.id, card);
    foot.appendChild(save);
    card.appendChild(foot);
    list.appendChild(card);
  });
}

async function saveModule(sid, mid, card) {
  const msg = $('#mod-msg');
  const params = {};
  card.querySelectorAll('.mod-input').forEach((el) => {
    const k = el.dataset.param;
    if (!k) return;   // 本模块模型输入没有 dataset.param，不进 params
    if (el.type === 'checkbox') params[k] = el.checked;
    else if (el.type === 'number') {
      params[k] = el.step ? parseFloat(el.value || '0') : parseInt(el.value || '0', 10);
    } else params[k] = el.value;
  });
  const enabled = !!card.querySelector('.mod-switch input').checked;
  const body = { enabled, params };
  const modelEl = card.querySelector('.mod-model-input');
  const modelVal = modelEl ? modelEl.value.trim() : '';
  if (modelVal) body.model = modelVal;   // 留空则不传
  try {
    const r = await fetch(`/api/director/modules/${encodeURIComponent(sid)}/${encodeURIComponent(mid)}`, {
      method: 'PUT', headers: _modHeaders(),
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    if (msg) msg.textContent = `已保存「${mid}」：${enabled ? '启用' : '关闭'} ${JSON.stringify(d.params || {})}`;
  } catch (e) {
    if (msg) msg.textContent = '保存失败：' + e.message;
  }
}

boot();
initPortal();
