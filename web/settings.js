/* 设置参数页：厂家管理 + 四类 agent + 玩家行 + 复制 + 建议值 + 保存前验证。
 * key 绝不经过前端：接口只返回厂家名/base_url/key_env 名和“已配”标志。
 * 保存流程：先逐个不同模型做真实小调用验证，全部通过才保存。
 */
'use strict';

const S2 = {
  loaded: false,
  data: null,      // GET /api/model-settings 返回的整包
  settings: null,  // data.settings（可编辑的副本）
  copied: null,    // 复制板：{label, profile}
};

const $2 = (s, root) => (root || document).querySelector(s);
const $2all = (s, root) => [...(root || document).querySelectorAll(s)];

const CATS = [
  ['referee', '裁判'],
  ['player', '玩家默认'],
  ['compile', '编译'],
  ['admin', '管理'],
];

// 每行可调的参数：键、标签、输入类型、步进
const PARAMS = [
  ['temperature', '温度', 'number', '0.05'],
  ['fast_temperature', '快问温度', 'number', '0.05'],
  ['top_p', 'top_p', 'number', '0.05'],
  ['max_tokens', '最大 tokens', 'number', '1'],
  ['timeout', '超时（秒）', 'number', '1'],
  ['retries', '重试次数', 'number', '1'],
];

function esc2(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function h2(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
  return d;
}

function providerOptions(selected) {
  const provs = S2.data.providers || [];
  return provs.map((p) =>
    `<option value="${esc2(p.id)}" ${p.id === selected ? 'selected' : ''}>${esc2(p.name)}</option>`,
  ).join('');
}

function modelInput(profile, key) {
  // 模型名：下拉（厂家实时拉取的全量模型，失败时回落到常用模型）+ 手动输入共用一个 datalist
  const full = (S2.data.full_models || {})[profile.provider || 'dashscope'] || [];
  const common = S2.data.common_models || [];
  const list = full.length ? full : common;
  const dlId = 'dl-' + key + '-' + Math.random().toString(36).slice(2, 8);
  const wrap = h2('span', null, null);
  wrap.innerHTML =
    `<input class="model-input" data-field="model" list="${dlId}" value="${esc2(profile.model || '')}" placeholder="模型名，如 glm-5.3">` +
    `<datalist id="${dlId}">` +
    list.map((m) => `<option value="${esc2(m)}">`).join('') +
    `</datalist>`;
  return wrap;
}

function profileRow(label, profile, where, opts) {
  // where: ['agents', cat] 或 ['player_rows', i]；opts.vl 表示编译行（带 vl 字段）
  const tr = h2('tr', null, null);
  const sug = S2.data.suggestions || {};
  const catKey = opts && opts.cat;
  const s = (catKey && sug[catKey]) || {};
  const cells = [];
  cells.push(`<td><b>${esc2(label)}</b></td>`);
  cells.push(`<td><select data-field="provider">${providerOptions(profile.provider || 'dashscope')}</select></td>`);
  const tdModel = document.createElement('td');
  tdModel.appendChild(modelInput(profile, where.join('-')));
  if (s.model) {
    const hint = h2('span', 'hint', s.model);
    tdModel.appendChild(hint);
  }
  cells.push(tdModel.outerHTML);
  for (const [key, name, type, step] of PARAMS) {
    const val = profile[key];
    const hint = s[key] ? `<span class="hint">${esc2(s[key])}</span>` : '';
    cells.push(`<td><input type="${type}" step="${step}" data-field="${key}" value="${val == null ? '' : esc2(val)}">${hint}</td>`);
  }
  if (opts && opts.vl) {
    const vlm = document.createElement('td');
    vlm.innerHTML = `<input class="model-input" data-field="vl_model" value="${esc2(profile.vl_model || '')}" placeholder="视觉模型">` +
      (s.vl_model ? `<span class="hint">${esc2(s.vl_model)}</span>` : '');
    cells.push(vlm.outerHTML);
    const vlt = `<td><input type="number" step="0.05" data-field="vl_temperature" value="${profile.vl_temperature == null ? '' : esc2(profile.vl_temperature)}">` +
      (s.vl_temperature ? `<span class="hint">${esc2(s.vl_temperature)}</span>` : '') + `</td>`;
    cells.push(vlt);
  } else {
    cells.push('<td>—</td><td>—</td>');
  }
  // 操作：复制 / 粘贴
  const op = document.createElement('td');
  const copyBtn = h2('button', 'btn tiny', '复制');
  copyBtn.onclick = () => {
    S2.copied = { label, profile: readRow(tr) };
    setStatus(`已复制「${label}」的模型和参数，再点目标行的「粘贴」。`);
    renderSettings();
  };
  const pasteBtn = h2('button', 'btn tiny', '粘贴');
  pasteBtn.disabled = !S2.copied;
  pasteBtn.title = S2.copied ? `粘贴「${S2.copied.label}」的配置` : '先点某一行的「复制」';
  pasteBtn.onclick = () => {
    if (!S2.copied) return;
    applyProfile(tr, S2.copied.profile);
    setStatus(`已把「${S2.copied.label}」的配置粘贴到「${label}」。`);
  };
  op.appendChild(copyBtn);
  op.appendChild(document.createTextNode(' '));
  op.appendChild(pasteBtn);
  cells.push(op.outerHTML);
  tr.innerHTML = cells.join('');
  tr.dataset.where = JSON.stringify(where);
  return tr;
}

function readRow(tr) {
  const out = {};
  $2all('[data-field]', tr).forEach((el) => {
    const k = el.dataset.field;
    if (el.tagName === 'SELECT' || el.type === 'text' || el.type === '' || el.getAttribute('list')) {
      out[k] = el.value.trim();
    } else if (el.type === 'number') {
      out[k] = el.value === '' ? null : Number(el.value);
    } else {
      out[k] = el.value;
    }
  });
  return out;
}

function applyProfile(tr, profile) {
  $2all('[data-field]', tr).forEach((el) => {
    const k = el.dataset.field;
    if (profile[k] != null && profile[k] !== '') el.value = profile[k];
  });
}

function readAll() {
  const st = S2.settings;
  $2all('#settings-root tr[data-where]').forEach((tr) => {
    const where = JSON.parse(tr.dataset.where);
    const prof = readRow(tr);
    if (where[0] === 'agents') {
      st.agents[where[1]] = Object.assign({}, st.agents[where[1]], prof);
    } else if (where[0] === 'player_rows') {
      st.player_rows[where[1]] = Object.assign({}, st.player_rows[where[1]], prof);
    }
  });
  const countEl = $2('#set-player-count');
  if (countEl) st.player_count = Math.max(1, Math.min(12, parseInt(countEl.value, 10) || 5));
  return st;
}

function setStatus(text, isErr) {
  const el = $2('#set-status');
  if (!el) return;
  el.textContent = text || '';
  el.classList.toggle('err', !!isErr);
}

function renderProviders(root) {
  const sec = h2('div', 'view-block', null);
  sec.appendChild(h2('h2', null, '厂家'));
  const note = h2('p', 'set-note',
    '百炼 DashScope 是内置厂家，key 走服务端环境变量。自定义厂家填 OpenAI 兼容地址和 key 的环境变量名，key 本身只配在服务端，不会写进设置文件。');
  sec.appendChild(note);
  (S2.data.providers || []).forEach((p) => {
    const row = h2('div', 'prov-row', null);
    row.innerHTML =
      `<span class="p-name">${esc2(p.name)}</span>` +
      `<span class="p-meta">${esc2(p.base_url)}</span>` +
      `<span class="p-key ${p.key_configured ? 'ok' : ''}">${p.key_configured ? 'key 已配' : 'key 未配（' + esc2(p.key_env || '') + '）'}</span>` +
      (p.builtin ? '' : `<button class="btn tiny" data-del="${esc2(p.id)}">删除</button>`);
    sec.appendChild(row);
  });
  $2all('[data-del]', sec).forEach((b) => {
    b.onclick = async () => {
      try {
        await api('/api/providers/' + encodeURIComponent(b.dataset.del), { method: 'DELETE' });
        await loadSettings(true);
        setStatus('已删除厂家。');
      } catch (e) { setStatus('删除失败：' + e.message, true); }
    };
  });
  const add = h2('div', 'up-row', null);
  add.innerHTML =
    `<input id="prov-name" placeholder="厂家名，如 DeepSeek" class="grow">` +
    `<input id="prov-url" placeholder="https://api.deepseek.com/v1" class="grow">` +
    `<input id="prov-keyenv" placeholder="key 环境变量名，如 DEEPSEEK_API_KEY" class="grow">` +
    `<button class="btn tiny primary" id="btn-prov-add">添加厂家</button>`;
  sec.appendChild(add);
  const msg = h2('p', 'up-msg', null);
  msg.id = 'prov-msg';
  sec.appendChild(msg);
  root.appendChild(sec);
  $2('#btn-prov-add', sec).onclick = async () => {
    const body = {
      name: $2('#prov-name', sec).value.trim(),
      base_url: $2('#prov-url', sec).value.trim(),
      key_env: $2('#prov-keyenv', sec).value.trim(),
    };
    try {
      await api('/api/providers', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      await loadSettings(true);
      setStatus('厂家已添加。');
    } catch (e) { setStatus('添加失败：' + e.message, true); }
  };
}

function renderAgents(root) {
  const sec = h2('div', 'view-block', null);
  sec.appendChild(h2('h2', null, 'Agent 模型'));
  sec.appendChild(h2('p', 'set-note',
    '每类 agent 各用一套模型和参数。玩家行按出场顺序对应玩家 A/B/C…，超出个数的玩家回落到「玩家默认」。角色23杀也用这同一套玩家行：按座位顺序，角色23先，接着预言家、角色22、猎人、守卫、白痴、骑士，最后平民（9 人局：A/B/C=狼 1/2/3 号，D=预言家，E=角色22，F=猎人，G/H/I=平民）。改完只对新开的局生效，正在跑的局不受影响。'));
  const wrap = h2('div', 'set-table-wrap', null);
  const table = h2('table', 'set-table', null);
  const headCells = ['Agent', '厂家', '模型', ...PARAMS.map((p) => p[1]), '视觉模型', '视觉温度', '操作'];
  table.innerHTML = `<thead><tr>${headCells.map((t) => `<th>${esc2(t)}</th>`).join('')}</tr></thead>`;
  const tbody = h2('tbody', null, null);
  const st = S2.settings;
  for (const [cat, name] of CATS) {
    tbody.appendChild(profileRow(name, st.agents[cat] || {}, ['agents', cat],
      { cat, vl: cat === 'compile' }));
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
  sec.appendChild(wrap);

  // 玩家个数 + 玩家行
  const countRow = h2('div', 'up-row', null);
  countRow.innerHTML =
    `<label class="field" style="margin:0"><span>玩家个数</span>` +
    `<input id="set-player-count" type="number" min="1" max="12" value="${st.player_count || 5}" style="width:84px"></label>` +
    `<button class="btn tiny" id="btn-player-count">生成玩家行</button>` +
    `<button class="btn tiny" id="btn-copy-default-rows">把玩家默认复制到全部玩家行</button>`;
  sec.appendChild(countRow);
  const wrap2 = h2('div', 'set-table-wrap', null);
  const table2 = h2('table', 'set-table', null);
  table2.innerHTML = `<thead><tr>${headCells.map((t) => `<th>${esc2(t)}</th>`).join('')}</tr></thead>`;
  const tbody2 = h2('tbody', null, null);
  const rows = st.player_rows || [];
  const n = st.player_count || 5;
  // 只渲染 n 行：多余的行保留在配置里（个数改大时再出现），不显示出来
  for (let i = 0; i < n; i++) {
    const prof = rows[i] || st.agents.player || {};
    tbody2.appendChild(profileRow('玩家 ' + String.fromCharCode(65 + i), prof,
      ['player_rows', i], { cat: 'player' }));
  }
  table2.appendChild(tbody2);
  wrap2.appendChild(table2);
  sec.appendChild(wrap2);
  root.appendChild(sec);

  // 改个数立即生效：不用再点按钮（按钮保留，点一下也是重新渲染）
  const countEl = $2('#set-player-count', sec);
  if (countEl) countEl.onchange = () => { readAll(); renderSettings(); };
  $2('#btn-player-count', sec).onclick = () => {
    readAll();
    renderSettings();
    setStatus('已按玩家个数重新生成玩家行。');
  };
  $2('#btn-copy-default-rows', sec).onclick = () => {
    const st2 = readAll();
    const base = JSON.parse(JSON.stringify(st2.agents.player));
    st2.player_rows = st2.player_rows.map(() => JSON.parse(JSON.stringify(base)));
    S2.settings = st2;
    renderSettings();
    setStatus('已把玩家默认复制到全部玩家行。');
  };
}

function renderActions(root) {
  const sec = h2('div', 'set-actions', null);
  sec.innerHTML =
    `<button class="btn primary" id="btn-set-save">验证并保存</button>` +
    `<button class="btn" id="btn-set-reload">放弃修改</button>` +
    `<span class="set-status" id="set-status"></span>`;
  root.appendChild(sec);
  $2('#btn-set-reload', sec).onclick = () => loadSettings(true);
  $2('#btn-set-save', sec).onclick = async () => {
    const st = readAll();
    setStatus('正在逐个验证模型…');
    // 收集全部不同（厂家，模型），先真实调用验证，通过才保存
    const seen = new Map();
    const collect = (prof, where) => {
      for (const f of ['model', 'fast_model', 'vl_model']) {
        const m = (prof || {})[f];
        if (!m) continue;
        const key = (prof.provider || 'dashscope') + '|' + m;
        if (!seen.has(key)) seen.set(key, { provider: prof.provider || 'dashscope', model: m, where });
      }
    };
    for (const [cat, prof] of Object.entries(st.agents || {})) collect(prof, cat);
    (st.player_rows || []).forEach((prof, i) => collect(prof, '玩家行 ' + String.fromCharCode(65 + i)));
    try {
      for (const { provider, model, where } of seen.values()) {
        setStatus(`正在验证 ${model}（${where}）…`);
        await api('/api/model-settings/test', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider, model }),
        });
      }
      const saved = await api('/api/model-settings', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(st),
      });
      S2.data = saved;
      S2.settings = JSON.parse(JSON.stringify(saved.settings));
      renderSettings();
      setStatus(`已保存，${seen.size} 个模型全部验证通过。新开的局按这套配置走。`);
    } catch (e) {
      setStatus('保存失败：' + e.message, true);
    }
  };
}

function renderSettings() {
  const root = $2('#settings-root');
  if (!root || !S2.data) return;
  root.textContent = '';
  renderProviders(root);
  renderAgents(root);
  renderActions(root);
}

async function loadSettings(force) {
  if (S2.loaded && !force) return;
  const root = $2('#settings-root');
  if (root && !S2.loaded) root.innerHTML = '<p class="mini">加载中…</p>';
  try {
    S2.data = await api('/api/model-settings');
    S2.settings = JSON.parse(JSON.stringify(S2.data.settings));
    S2.loaded = true;
    // 实时拉取百炼全量模型列表（191 个）供下拉用；拉取失败时回落到常用模型
    try {
      const md = await api('/api/providers/dashscope/models');
      S2.data.full_models = { dashscope: md.models || [] };
    } catch (e) { /* 回落到 common_models */ }
    renderSettings();
  } catch (e) {
    if (root) root.innerHTML = '<p class="up-msg err">设置加载失败：' + esc2(e.message) + '</p>';
  }
}

// 供 app.js 的视图切换调用
window.loadSettingsPage = loadSettings;
