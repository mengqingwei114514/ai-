'use strict';
(function () {
  const ROOT = document.getElementById('tabletopRoot');
  const SOLO_MAIN = document.getElementById('soloMain');
  const MODE_BTN = document.getElementById('modeTabletopBtn');
  const SAVE_BTN = document.getElementById('saveMgrBtn');

  if (!ROOT || !SOLO_MAIN || !MODE_BTN) return;

  const PHASE_LABELS = {
    lobby: '大厅选角中',
    act1_intro: '第一幕 · 开场自白',
    act1_search: '第一幕 · 现场搜证',
    act1_discuss: '第一幕 · 圆桌质证',
    act2_search: '第二幕 · 深度搜证',
    act2_discuss: '第二幕 · 终极对质',
    voting: '最终投票指认',
    reveal: '结案真相复盘'
  };

  const ROLE_AVATARS = {
    role_detective: '<img src="/assets/portrait_linmo.jpg" alt="林墨">',
    role_john: '<img src="/assets/portrait_john.jpg" alt="约翰·卡特">',
    role_lily: '<img src="/assets/portrait_lily.jpg" alt="莉莉·艾文">',
    role_vincent: '<img src="/assets/portrait_vincent.jpg" alt="文森特·布莱克">'
  };

  const LOC_IMAGES = {
    loc_study: '/assets/scene_study.jpg',
    loc_greenhouse: '/assets/scene_greenhouse.jpg',
    loc_pantry: '/assets/scene_billiard.jpg',
    loc_quarters: '/assets/scene_quarters.jpg'
  };

  const EV_IMAGES = {
    ev_brandy_pot: '/assets/card_brandy_pot.jpg',
    ev_muddy_prints: '/assets/card_muddy_prints.jpg',
    ev_brandy_glass: '/assets/card_brandy_glass.jpg',
    ev_poison_log: '/assets/card_poison_cabinet.jpg',
    ev_greenhouse_keys: '/assets/card_keys.jpg',
    ev_aconite_note: '/assets/card_aconite_note.jpg',
    ev_hearth_ashes: '/assets/card_hearth_ashes.jpg',
    ev_billiard_dust: '/assets/card_billiard_dust.jpg',
    ev_servant_timing: '/assets/card_servant_timing.jpg',
    ev_vincent_iou: '/assets/card_iou.jpg',
    ev_lily_letters: '/assets/card_letters.jpg',
    ev_forged_will: '/assets/card_forged_will.jpg'
  };

  const tt = {
    active: false,
    meta: null,
    roomId: '',
    roleId: '',
    playerId: '',
    token: '',
    lobbyData: null,
    snapshot: null,
    ws: null,
    pingTimer: null,
    tickTimer: null,
    activeChannel: 'public',
    unreadChannels: new Set(),
    streams: {}, // stream_id -> {channel, sender_name, text}
    showScriptModal: false,
    showRevealModal: false,
    lastSearchNote: ''
  };

  function authKey(rid) { return 'tt_room_auth_' + rid; }
  function saveAuth() {
    if (!tt.roomId || !tt.token) return;
    try {
      localStorage.setItem(authKey(tt.roomId), JSON.stringify({
        roomId: tt.roomId, roleId: tt.roleId, playerId: tt.playerId, token: tt.token
      }));
      localStorage.setItem('tt_last_room', tt.roomId);
    } catch (e) {}
  }
  function loadAuth(rid) {
    try {
      const raw = localStorage.getItem(authKey(rid));
      return raw ? JSON.parse(raw) : null;
    } catch (e) { return null; }
  }

  function esc(str) {
    return String(str == null ? '' : str);
  }
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  async function api(path, opts) {
    const res = await fetch(path, opts);
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
    return data;
  }

  function setTabletopMode(on) {
    tt.active = on;
    SOLO_MAIN.style.display = on ? 'none' : 'grid';
    ROOT.style.display = on ? 'flex' : 'none';
    if (SAVE_BTN) SAVE_BTN.style.display = on ? 'none' : 'inline-block';
    MODE_BTN.textContent = on ? '↩ 返回单人探案' : '🎭 4人实体本';
    if (on) bootTabletop();
  }

  MODE_BTN.addEventListener('click', () => setTabletopMode(!tt.active));

  async function bootTabletop() {
    if (!tt.meta) {
      try {
        tt.meta = await api('/api/tabletop/meta');
      } catch (e) {
        toast('加载实体本元数据失败: ' + e.message);
        return;
      }
    }
    const qRoom = new URLSearchParams(location.search).get('room');
    const targetRoom = (qRoom || tt.roomId || localStorage.getItem('tt_last_room') || '').trim().toUpperCase();
    if (targetRoom && !tt.snapshot) {
      const saved = loadAuth(targetRoom);
      if (saved && saved.token) {
        try {
          const r = await api('/api/tabletop/rooms/' + encodeURIComponent(targetRoom) + '/rejoin', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token: saved.token })
          });
          tt.roomId = r.room_id;
          tt.roleId = r.role_id;
          tt.playerId = r.player_id;
          tt.token = saved.token;
          tt.snapshot = r.snapshot;
          connectWS();
          render();
          return;
        } catch (e) {
          // 凭证失效则退回大厅展示该房间空位
        }
      }
      try {
        tt.lobbyData = await api('/api/tabletop/rooms/' + encodeURIComponent(targetRoom));
        tt.roomId = tt.lobbyData.room_id;
      } catch (e) {
        tt.lobbyData = null;
      }
    }
    render();
  }

  function connectWS() {
    if (!tt.roomId || !tt.token) return;
    if (tt.ws) { try { tt.ws.close(); } catch (e) {} }
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = proto + '//' + location.host + '/ws/tabletop/' + encodeURIComponent(tt.roomId) + '?token=' + encodeURIComponent(tt.token);
    const ws = new WebSocket(url);
    tt.ws = ws;
    ws.onopen = () => {
      clearInterval(tt.pingTimer);
      tt.pingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'ping' }));
      }, 25000);
    };
    ws.onmessage = (ev) => {
      let msg = null;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      handleWS(msg);
    };
    ws.onclose = () => {
      clearInterval(tt.pingTimer);
      if (tt.active && tt.token && tt.roomId && tt.ws === ws) {
        setTimeout(() => { if (tt.active && tt.ws === ws) connectWS(); }, 2500);
      }
    };
  }

  function sendWS(payload) {
    if (!tt.ws || tt.ws.readyState !== WebSocket.OPEN) {
      toast('连接尚未就绪，正在重连…');
      return false;
    }
    tt.ws.send(JSON.stringify(payload));
    return true;
  }

  function handleWS(msg) {
    if (!msg || !msg.type) return;
    if (msg.type === 'pong') return;
    if (msg.type === 'error') {
      toast(msg.message || '操作失败');
      return;
    }
    if (msg.type === 'room_snapshot') {
      const prevPhase = tt.snapshot ? tt.snapshot.phase : '';
      tt.snapshot = msg.snapshot;
      if (tt.snapshot.phase === 'lobby' && prevPhase !== 'lobby') {
        tt.showRevealModal = false;
        tt.showScriptModal = false;
        tt.activeChannel = 'public';
        tt.unreadChannels.clear();
        tt.streams = {};
        tt.lastSearchNote = '';
      } else if (tt.snapshot.phase === 'reveal' && prevPhase !== 'reveal') {
        tt.showRevealModal = true;
      }
      render();
      return;
    }
    if (msg.type === 'seats_update') {
      if (tt.snapshot) {
        tt.snapshot.phase = msg.phase;
        tt.snapshot.host_player_id = msg.host_player_id;
        tt.snapshot.players = msg.players;
        render();
      } else if (tt.lobbyData) {
        tt.lobbyData.phase = msg.phase;
        tt.lobbyData.players = msg.players;
        render();
      }
      return;
    }
    if (msg.type === 'search_result' && msg.card) {
      tt.lastSearchNote = '摸到线索【' + msg.card.title + '】（当前为私藏，可在右侧决定是否公开）';
      toast('搜得新线索：' + msg.card.title);
      render();
      return;
    }
    if (msg.type === 'chat_message' && msg.message) {
      if (tt.snapshot) {
        tt.snapshot.messages.push(msg.message);
        if (msg.message.channel !== tt.activeChannel) {
          tt.unreadChannels.add(msg.message.channel);
        }
        renderMessagesOnly();
      }
      return;
    }
    if (msg.type === 'ai_stream_start') {
      tt.streams[msg.stream_id] = {
        stream_id: msg.stream_id,
        channel: msg.channel,
        sender_name: msg.sender_name,
        text: ''
      };
      renderMessagesOnly();
      return;
    }
    if (msg.type === 'ai_stream_chunk') {
      const s = tt.streams[msg.stream_id];
      if (s) {
        s.text += msg.content || '';
        const node = document.getElementById('stream-' + msg.stream_id);
        if (node) {
          node.textContent = s.text;
          const log = document.getElementById('ttChatLog');
          if (log) log.scrollTop = log.scrollHeight;
        }
      }
      return;
    }
    if (msg.type === 'ai_stream_end') {
      delete tt.streams[msg.stream_id];
      if (tt.snapshot && msg.message) {
        tt.snapshot.messages.push(msg.message);
        if (msg.message.channel !== tt.activeChannel) {
          tt.unreadChannels.add(msg.message.channel);
        }
      }
      renderMessagesOnly();
    }
  }

  /* ---------- 渲染入口 ---------- */
  function render() {
    clearInterval(tt.tickTimer);
    const prevInp = document.getElementById('ttInput');
    const draft = prevInp ? prevInp.value : '';
    const hadFocus = prevInp && document.activeElement === prevInp;
    ROOT.textContent = '';
    if (!tt.snapshot || tt.snapshot.phase === 'lobby') {
      renderLobby();
    } else {
      renderWorkspace();
      const nextInp = document.getElementById('ttInput');
      if (nextInp && draft) {
        nextInp.value = draft;
        if (hadFocus) nextInp.focus();
      }
    }
  }

  function renderLobby() {
    const box = el('div', 'tt-lobby');
    const world = (tt.meta && tt.meta.world) || {};
    const banner = el('img', 'tt-lobby-banner');
    banner.src = '/assets/scene_manor.jpg';
    banner.alt = '雾隐庄园';
    box.appendChild(banner);
    box.appendChild(el('h2', '', (world.title || '雾隐庄园 · 实体圆桌本')));
    box.appendChild(el('div', 'tt-lobby-desc', (world.background || '') + '\n提示：4 名角色空位将由具备独立推理大脑的 AI 自动补位，1 名真人也可立即开局！'));

    const bar = el('div', 'tt-join-bar');
    const nickInput = el('input', 'tt-input');
    nickInput.placeholder = '你的昵称（选填）';
    nickInput.value = localStorage.getItem('tt_nick') || '';
    nickInput.addEventListener('change', () => localStorage.setItem('tt_nick', nickInput.value.trim()));

    const createBtn = el('button', 'tt-btn', '＋ 创建新房间');
    createBtn.addEventListener('click', async () => {
      try {
        const res = await api('/api/tabletop/rooms', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ host_nickname: nickInput.value.trim() || '房主' })
        });
        tt.roomId = res.room_id;
        tt.playerId = res.host_player_id;
        tt.lobbyData = await api('/api/tabletop/rooms/' + res.room_id);
        tt.snapshot = null;
        tt.token = '';
        history.replaceState(null, '', '?room=' + res.room_id);
        render();
      } catch (e) { toast('建房失败: ' + e.message); }
    });

    const codeInput = el('input', 'tt-input');
    codeInput.placeholder = '输入6位房间码';
    codeInput.style.width = '140px';
    codeInput.value = tt.roomId || '';

    const joinBtn = el('button', 'tt-btn-ghost', '进入房间大厅');
    joinBtn.addEventListener('click', async () => {
      const rid = codeInput.value.trim().toUpperCase();
      if (!rid) return;
      try {
        tt.lobbyData = await api('/api/tabletop/rooms/' + encodeURIComponent(rid));
        tt.roomId = tt.lobbyData.room_id;
        tt.snapshot = null;
        tt.token = '';
        history.replaceState(null, '', '?room=' + tt.roomId);
        render();
      } catch (e) { toast('找不到房间: ' + e.message); }
    });

    bar.appendChild(nickInput);
    bar.appendChild(createBtn);
    bar.appendChild(codeInput);
    bar.appendChild(joinBtn);
    box.appendChild(bar);

    const activeRoom = tt.snapshot || tt.lobbyData;
    if (activeRoom) {
      const infoRow = el('div', 'tt-join-bar');
      infoRow.appendChild(el('span', 'tt-badge gold', '房间码：' + activeRoom.room_id));
      const copyBtn = el('button', 'tt-btn-ghost tt-btn-sm', '复制邀请链接');
      copyBtn.addEventListener('click', () => {
        const link = location.origin + '/?room=' + activeRoom.room_id;
        if (navigator.clipboard) navigator.clipboard.writeText(link).catch(() => {});
        toast('已复制房间链接：' + activeRoom.room_id);
      });
      infoRow.appendChild(copyBtn);
      box.appendChild(infoRow);

      const grid = el('div', 'tt-role-grid');
      const players = activeRoom.players || [];
      for (const p of players) {
        const card = el('div', 'tt-role-card' + (tt.snapshot && tt.snapshot.viewer_role_id === p.role_id ? ' mine' : ''));
        const top = el('div', 'tt-role-top');
        const port = el('div', 'portrait');
        port.innerHTML = ROLE_AVATARS[p.role_id] || AVATARS.generic;
        const meta = el('div');
        meta.appendChild(el('div', 'tt-role-title', p.name));
        meta.appendChild(el('div', 'tt-role-sub', p.title));
        top.appendChild(port);
        top.appendChild(meta);
        card.appendChild(top);
        card.appendChild(el('div', 'tt-role-bio', p.public_bio || ''));

        const statusBadge = el('span', 'tt-badge ' + (p.is_ai ? '' : 'green'), p.is_ai ? '空位（AI 自动推理补位）' : ('真人：' + p.nickname));
        card.appendChild(statusBadge);

        const isMine = tt.snapshot && tt.snapshot.viewer_role_id === p.role_id;
        const claimBtn = el('button', isMine ? 'tt-btn-ghost' : 'tt-btn', isMine ? '✓ 我已入座此角色' : '认领此角色');
        claimBtn.disabled = isMine || (!p.is_ai && p.player_id !== tt.playerId);
        claimBtn.addEventListener('click', async () => {
          try {
            const res = await api('/api/tabletop/rooms/' + encodeURIComponent(activeRoom.room_id) + '/claim', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                role_id: p.role_id,
                nickname: nickInput.value.trim(),
                player_id: tt.playerId || '',
                is_host: activeRoom.host_player_id === tt.playerId
              })
            });
            tt.roleId = res.role_id;
            tt.playerId = res.player_id;
            tt.token = res.player_token;
            tt.snapshot = res.snapshot;
            saveAuth();
            connectWS();
            render();
          } catch (e) { toast('认领失败: ' + e.message); }
        });
        card.appendChild(claimBtn);
        grid.appendChild(card);
      }
      box.appendChild(grid);

      if (tt.snapshot) {
        const isHost = tt.snapshot.host_player_id === tt.playerId;
        const footer = el('div', 'tt-join-bar');
        const startBtn = el('button', 'tt-btn', isHost ? '▶ 开始 4 人实体本' : '等待房主开局…');
        startBtn.disabled = !isHost;
        startBtn.addEventListener('click', () => sendWS({ type: 'start_game' }));
        footer.appendChild(startBtn);
        box.appendChild(footer);
      }
    }
    ROOT.appendChild(box);
  }

  function renderWorkspace() {
    const snap = tt.snapshot;
    const isHost = snap.host_player_id === tt.playerId;

    // 顶部栏
    const topbar = el('div', 'tt-topbar');
    topbar.appendChild(el('span', 'tt-room-code', snap.room_id));
    const cp = el('button', 'tt-btn-ghost tt-btn-sm', '复制邀请');
    cp.addEventListener('click', () => {
      const link = location.origin + '/?room=' + snap.room_id;
      if (navigator.clipboard) navigator.clipboard.writeText(link).catch(() => {});
      toast('已复制房间链接');
    });
    topbar.appendChild(cp);
    topbar.appendChild(el('span', 'tt-badge gold', PHASE_LABELS[snap.phase] || snap.phase));

    const scriptBtn = el('button', 'tt-btn-ghost tt-btn-sm', '📜 我的剧本与秘密');
    scriptBtn.addEventListener('click', () => { tt.showScriptModal = true; render(); });
    topbar.appendChild(scriptBtn);

    if (snap.phase === 'reveal') {
      const revBtn = el('button', 'tt-btn tt-btn-sm', '🔍 查看真相与AI心路');
      revBtn.addEventListener('click', () => { tt.showRevealModal = true; render(); });
      topbar.appendChild(revBtn);

      const againBtn = el('button', 'tt-btn tt-btn-sm', isHost ? '🔄 再来一局' : '🔄 另开新局');
      againBtn.addEventListener('click', () => {
        if (isHost) { sendWS({ type: 'reset_room' }); } else { leaveRoom(false); }
      });
      topbar.appendChild(againBtn);

      const endBtn = el('button', 'tt-btn-ghost tt-btn-sm', '🚪 结束本局');
      endBtn.addEventListener('click', () => leaveRoom(false));
      topbar.appendChild(endBtn);
    } else if (isHost) {
      const nextBtn = el('button', 'tt-btn-ghost tt-btn-sm', '⏭ 推进下一阶段');
      nextBtn.addEventListener('click', () => sendWS({ type: 'advance_phase' }));
      topbar.appendChild(nextBtn);
    }

    const timerEl = el('span', 'tt-timer', '');
    topbar.appendChild(timerEl);
    function updateTimer() {
      if (!snap.deadline_at || snap.phase === 'reveal') { timerEl.textContent = ''; return; }
      const sec = Math.max(0, Math.floor(snap.deadline_at - Date.now() / 1000));
      const m = String(Math.floor(sec / 60)).padStart(2, '0');
      const s = String(sec % 60).padStart(2, '0');
      timerEl.textContent = '⏱ ' + m + ':' + s;
    }
    updateTimer();
    tt.tickTimer = setInterval(updateTimer, 1000);
    ROOT.appendChild(topbar);

    // 三栏主工作区
    const grid = el('div', 'tt-grid');

    // 左栏：4 人席位
    const left = el('aside', 'panel');
    left.appendChild(el('div', 'panel-title', '◈ 圆桌四席'));
    const leftBody = el('div', 'panel-body');
    for (const p of snap.players) {
      const isMe = p.role_id === snap.viewer_role_id;
      const seat = el('div', 'tt-seat' + (isMe ? ' mine' : ''));
      const head = el('div', 'tt-seat-head');
      const port = el('div', 'portrait');
      port.innerHTML = ROLE_AVATARS[p.role_id] || AVATARS.generic;
      const info = el('div');
      info.appendChild(el('div', 'tt-role-title', p.name + (isMe ? '（我）' : '')));
      const status = el('div', 'tt-role-sub');
      const dot = el('span', 'tt-dot' + ((p.is_ai || p.is_online) ? ' on' : ''));
      status.appendChild(dot);
      status.appendChild(document.createTextNode(p.title + ' · ' + (p.is_ai ? 'AI推理中' : p.nickname)));
      info.appendChild(status);
      head.appendChild(port);
      head.appendChild(info);
      seat.appendChild(head);

      const tags = el('div', 'tt-ev-meta');
      if (snap.phase === 'act1_search' || snap.phase === 'act2_search') {
        tags.appendChild(el('span', 'tt-badge gold', 'AP ' + p.ap_left));
      }
      if (snap.phase === 'act1_intro') {
        tags.appendChild(el('span', 'tt-badge ' + (p.intro_done ? 'green' : ''), p.intro_done ? '已陈述' : '待陈述'));
      }
      if (snap.phase === 'voting') {
        tags.appendChild(el('span', 'tt-badge ' + (p.has_voted ? 'green' : ''), p.has_voted ? '已投票' : '思考中'));
      }
      seat.appendChild(tags);

      if (!isMe) {
        const acts = el('div', 'tt-seat-actions');
        const dmBtn = el('button', 'tt-btn-ghost tt-btn-sm', '私聊');
        dmBtn.addEventListener('click', () => {
          tt.activeChannel = dmName(snap.viewer_role_id, p.role_id);
          tt.unreadChannels.delete(tt.activeChannel);
          render();
        });
        acts.appendChild(dmBtn);
        if (isHost && p.player_id) {
          const aiBtn = el('button', 'tt-btn-ghost tt-btn-sm', p.is_ai ? '交还真人' : 'AI暂代');
          aiBtn.addEventListener('click', () => sendWS({
            type: 'toggle_ai_takeover', target_role_id: p.role_id, enable_ai: !p.is_ai
          }));
          acts.appendChild(aiBtn);
        }
        seat.appendChild(acts);
      }
      leftBody.appendChild(seat);
    }
    left.appendChild(leftBody);
    grid.appendChild(left);

    // 中栏：阶段操作 + 公聊/私聊
    const center = el('section', 'panel chat-panel');
    center.appendChild(renderPhaseHeader(snap));

    // 频道 Tabs
    const tabs = el('div', 'tt-tabs');
    const pubTab = el('button', 'tt-tab' + (tt.activeChannel === 'public' ? ' active' : ''), '圆桌公聊' + (tt.unreadChannels.has('public') ? ' •' : ''));
    pubTab.addEventListener('click', () => { tt.activeChannel = 'public'; tt.unreadChannels.delete('public'); render(); });
    tabs.appendChild(pubTab);

    for (const p of snap.players) {
      if (p.role_id === snap.viewer_role_id) continue;
      const ch = dmName(snap.viewer_role_id, p.role_id);
      const hasDm = snap.messages.some(m => m.channel === ch) || tt.activeChannel === ch;
      if (!hasDm) continue;
      const t = el('button', 'tt-tab' + (tt.activeChannel === ch ? ' active' : ''), '私聊·' + p.name + (tt.unreadChannels.has(ch) ? ' •' : ''));
      t.addEventListener('click', () => { tt.activeChannel = ch; tt.unreadChannels.delete(ch); render(); });
      tabs.appendChild(t);
    }
    center.appendChild(tabs);

    const chatLog = el('div', 'panel-body');
    chatLog.id = 'ttChatLog';
    center.appendChild(chatLog);

    if (tt.activeChannel === 'public') {
      const chips = el('div', 'tt-chips');
      for (const p of snap.players) {
        if (p.role_id === snap.viewer_role_id) continue;
        const c = el('button', 'tt-chip', '@' + p.name);
        c.type = 'button';
        c.addEventListener('click', () => {
          const inp = document.getElementById('ttInput');
          if (inp) { inp.value = (inp.value ? inp.value + ' ' : '') + '@' + p.name + ' '; inp.focus(); }
        });
        chips.appendChild(c);
      }
      center.appendChild(chips);
    }

    const form = el('form', 'composer');
    const inp = el('input');
    inp.id = 'ttInput';
    inp.type = 'text';
    inp.autocomplete = 'off';
    const isIntro = snap.phase === 'act1_intro' && !isIntroDone(snap);
    inp.placeholder = isIntro ? '输入你的开场行踪陈述…' : (tt.activeChannel === 'public' ? '在圆桌发言或 @角色 质证…' : '发送 1v1 秘密私聊…');
    inp.disabled = snap.phase === 'reveal';
    const sendBtn = el('button', '', isIntro ? '提交陈述' : '发送');
    sendBtn.type = 'submit';
    sendBtn.disabled = snap.phase === 'reveal';
    form.appendChild(inp);
    form.appendChild(sendBtn);
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const text = inp.value.trim();
      if (!text) return;
      if (isIntro) {
        if (sendWS({ type: 'submit_intro', content: text })) inp.value = '';
      } else if (tt.activeChannel === 'public') {
        if (sendWS({ type: 'chat_public', content: text })) inp.value = '';
      } else {
        const peer = peerFromDm(tt.activeChannel, snap.viewer_role_id);
        if (sendWS({ type: 'chat_dm', target_role_id: peer, content: text })) inp.value = '';
      }
    });
    center.appendChild(form);
    grid.appendChild(center);

    // 右栏：线索 & 投票
    const right = el('aside', 'panel');
    right.appendChild(el('div', 'panel-title', '◈ 线索桌面与投票'));
    const rightBody = el('div', 'panel-body');

    if (snap.phase === 'voting') {
      rightBody.appendChild(renderVoteBox(snap));
    }

    const privEv = snap.evidence.filter(e => e.visibility !== 'public');
    const pubEv = snap.evidence.filter(e => e.visibility === 'public');

    if (privEv.length) {
      rightBody.appendChild(el('div', 'tt-role-sub', '🔒 我私藏 / 收到分享的线索'));
      for (const ev of privEv) rightBody.appendChild(renderEvidenceCard(ev, snap));
    }
    rightBody.appendChild(el('div', 'tt-role-sub', '📢 圆桌公开线索 (' + pubEv.length + ')'));
    if (!pubEv.length) {
      rightBody.appendChild(el('div', 'clue empty', '尚无公开线索'));
    } else {
      for (const ev of pubEv) rightBody.appendChild(renderEvidenceCard(ev, snap));
    }

    right.appendChild(rightBody);
    grid.appendChild(right);
    ROOT.appendChild(grid);

    renderMessagesOnly();
    if (tt.showScriptModal) ROOT.appendChild(renderScriptModal(snap));
    if (tt.showRevealModal && snap.reveal_data) ROOT.appendChild(renderRevealModal(snap));
  }

  function isIntroDone(snap) {
    const me = snap.players.find(p => p.role_id === snap.viewer_role_id);
    return !!(me && me.intro_done);
  }

  function renderPhaseHeader(snap) {
    const box = el('div', 'tt-phase-box');
    const latestBulletin = (snap.bulletins || [])[snap.bulletins.length - 1];
    if (latestBulletin && latestBulletin.bulletin) {
      box.appendChild(el('div', '', '📌 ' + latestBulletin.bulletin));
    }
    if (snap.phase === 'act1_intro' && !isIntroDone(snap)) {
      const row = el('div', 'tt-seat-actions');
      const fillBtn = el('button', 'tt-btn-ghost tt-btn-sm', '填入剧本推荐开场白');
      fillBtn.addEventListener('click', () => {
        const inp = document.getElementById('ttInput');
        if (inp) { inp.value = (snap.my_script && snap.my_script.default_intro) || ''; inp.focus(); }
      });
      row.appendChild(fillBtn);
      box.appendChild(row);
    }
    if (snap.phase === 'act1_search' || snap.phase === 'act2_search') {
      const me = snap.players.find(p => p.role_id === snap.viewer_role_id);
      const ap = me ? me.ap_left : 0;
      box.appendChild(el('div', 'tt-role-sub', '🔎 点击下方地点搜证（剩余行动点：' + ap + '）' + (tt.lastSearchNote ? ' · ' + tt.lastSearchNote : '')));
      const lg = el('div', 'tt-loc-grid');
      for (const loc of snap.locations || []) {
        const lc = el('div', 'tt-loc-card');
        const locImg = LOC_IMAGES[loc.location_id];
        if (locImg) {
          const im = el('img', 'tt-loc-img');
          im.src = locImg;
          im.alt = loc.name;
          im.loading = 'lazy';
          lc.appendChild(im);
        }
        const row = el('div', 'tt-loc-row');
        const txt = el('div');
        txt.appendChild(el('div', 'tt-role-title', loc.name));
        txt.appendChild(el('div', 'tt-role-sub', '可搜卡牌：' + loc.remaining));
        const btn = el('button', 'tt-btn tt-btn-sm', '搜查');
        btn.disabled = ap <= 0 || loc.remaining <= 0;
        btn.addEventListener('click', () => sendWS({ type: 'search_location', location_id: loc.location_id }));
        row.appendChild(txt);
        row.appendChild(btn);
        lc.appendChild(row);
        lg.appendChild(lc);
      }
      box.appendChild(lg);
    }
    return box;
  }

  function renderEvidenceCard(ev, snap) {
    const isPriv = ev.visibility !== 'public';
    const card = el('div', 'tt-ev-card' + (isPriv ? ' private' : ''));
    const evImg = EV_IMAGES[ev.card_id];
    if (evImg) {
      const im = el('img', 'tt-ev-img');
      im.src = evImg;
      im.alt = ev.title;
      im.loading = 'lazy';
      card.appendChild(im);
    }
    card.appendChild(el('div', 'tt-ev-title', (isPriv ? '🔒 ' : '🔍 ') + ev.title));
    card.appendChild(el('div', 'tt-ev-desc', ev.description));
    const meta = el('div', 'tt-ev-meta');
    meta.appendChild(el('span', '', '发现者：' + (ev.holder_name || ev.holder_role_id)));
    if (isPriv && ev.holder_role_id === snap.viewer_role_id) {
      const pubBtn = el('button', 'tt-btn tt-btn-sm', '公开到桌面');
      pubBtn.addEventListener('click', () => sendWS({ type: 'reveal_evidence', card_id: ev.card_id }));
      meta.appendChild(pubBtn);
      const sel = el('select', 'tt-input tt-btn-sm');
      sel.appendChild(el('option', '', '私聊分享给…'));
      for (const p of snap.players) {
        if (p.role_id === snap.viewer_role_id) continue;
        const opt = el('option', '', p.name);
        opt.value = p.role_id;
        sel.appendChild(opt);
      }
      sel.addEventListener('change', () => {
        if (!sel.value) return;
        sendWS({ type: 'reveal_evidence', card_id: ev.card_id, target_role_id: sel.value });
        sel.value = '';
      });
      meta.appendChild(sel);
    }
    card.appendChild(meta);
    return card;
  }

  function renderVoteBox(snap) {
    const me = snap.players.find(p => p.role_id === snap.viewer_role_id);
    const box = el('div', 'tt-vote-box');
    box.appendChild(el('div', 'tt-ev-title', '⚖️ 最终投票指认凶手'));
    if (me && me.has_voted) {
      box.appendChild(el('div', 'tt-ev-desc', '你已完成投票，等待其他角色及 AI 推理落票…'));
      return box;
    }
    const sel = el('select', 'tt-input');
    sel.style.width = '100%';
    sel.style.marginBottom = '8px';
    for (const p of snap.players) {
      const opt = el('option', '', p.name + '（' + p.title + '）');
      opt.value = p.role_id;
      if (p.role_id === snap.viewer_role_id) opt.textContent += ' [不建议投自己]';
      sel.appendChild(opt);
    }
    const reason = el('input', 'tt-input');
    reason.style.width = '100%';
    reason.style.marginBottom = '8px';
    reason.placeholder = '一句话说明你的推理理由…';
    const btn = el('button', 'tt-btn', '确认投出此票');
    btn.style.width = '100%';
    btn.addEventListener('click', () => {
      sendWS({ type: 'submit_vote', target_role_id: sel.value, reason: reason.value });
    });
    box.appendChild(sel);
    box.appendChild(reason);
    box.appendChild(btn);
    return box;
  }

  function renderMessagesOnly() {
    const log = document.getElementById('ttChatLog');
    if (!log || !tt.snapshot) return;
    log.textContent = '';
    const msgs = tt.snapshot.messages.filter(m => m.channel === tt.activeChannel);
    for (const m of msgs) {
      if (m.sender_role_id === 'system') {
        log.appendChild(el('div', 'msg narration', m.content));
      } else {
        const isMine = m.sender_role_id === tt.snapshot.viewer_role_id;
        const wrap = el('div', 'msg ' + (isMine ? 'player' : 'npc'));
        wrap.appendChild(el('div', 'who', m.sender_name + ' · ' + (m.created_at || '')));
        wrap.appendChild(el('div', 'bubble', m.content));
        log.appendChild(wrap);
      }
    }
    for (const sid of Object.keys(tt.streams)) {
      const s = tt.streams[sid];
      if (s.channel !== tt.activeChannel) continue;
      const wrap = el('div', 'msg npc');
      wrap.appendChild(el('div', 'who', s.sender_name + '（正在发言…）'));
      const b = el('div', 'bubble');
      b.id = 'stream-' + sid;
      b.textContent = s.text;
      wrap.appendChild(b);
      log.appendChild(wrap);
    }
    log.scrollTop = log.scrollHeight;
  }

  function renderScriptModal(snap) {
    const bg = el('div', 'tt-modal-bg');
    const modal = el('div', 'tt-modal');
    const head = el('div', 'tt-modal-head');
    const ms = snap.my_script || {};
    head.appendChild(el('span', '', '📜 个人剧本 · ' + ms.name + '（' + ms.title + '）'));
    const close = el('button', 'tt-btn-ghost tt-btn-sm', '关闭');
    close.addEventListener('click', () => { tt.showScriptModal = false; render(); });
    head.appendChild(close);
    modal.appendChild(head);

    const body = el('div', 'tt-modal-body');
    if (ms.is_culprit) {
      body.appendChild(el('div', 'tt-badge red', '⚠ 你的秘密身份：本案真凶（切勿自爆，引导他人互疑）'));
    }
    body.appendChild(el('h4', '', '第一幕剧本'));
    body.appendChild(el('p', '', ms.act1_script || ''));
    if (ms.act2_script) {
      body.appendChild(el('h4', '', '第二幕补充剧本'));
      body.appendChild(el('p', '', ms.act2_script));
    }
    body.appendChild(el('h4', '', '核心秘密（仅自己可见）'));
    body.appendChild(el('p', '', ms.core_secret || ''));
    body.appendChild(el('h4', '', '真实时间线'));
    body.appendChild(el('p', '', ms.true_timeline || ''));
    body.appendChild(el('h4', '', '公开伪装参考'));
    body.appendChild(el('p', '', ms.fake_timeline || ''));
    body.appendChild(el('h4', '', '个人任务'));
    for (const g of ms.side_goals || []) body.appendChild(el('div', '', '• ' + g));
    modal.appendChild(body);

    const isHost = snap.host_player_id === tt.playerId;
    const foot = el('div', 'tt-modal-foot');
    const closeFoot = el('button', 'tt-btn-ghost', '关闭弹窗继续复盘聊天');
    closeFoot.addEventListener('click', () => { tt.showRevealModal = false; render(); });
    const endBtn = el('button', 'tt-btn-ghost', '🚪 结束游戏');
    endBtn.addEventListener('click', () => leaveRoom(false));
    const againBtn = el('button', 'tt-btn', isHost ? '🔄 再来一局（重开本房）' : '🔄 另开新局');
    againBtn.addEventListener('click', () => {
      if (isHost) {
        sendWS({ type: 'reset_room' });
      } else {
        leaveRoom(false);
      }
    });
    foot.appendChild(closeFoot);
    foot.appendChild(endBtn);
    foot.appendChild(againBtn);
    modal.appendChild(foot);

    bg.appendChild(modal);
    return bg;
  }

  function leaveRoom(backToSolo) {
    clearInterval(tt.pingTimer);
    clearInterval(tt.tickTimer);
    const oldWs = tt.ws;
    tt.ws = null;
    if (oldWs) { try { oldWs.close(); } catch (e) {} }
    if (tt.roomId) {
      try { localStorage.removeItem(authKey(tt.roomId)); } catch (e) {}
    }
    try { localStorage.removeItem('tt_last_room'); } catch (e) {}
    tt.roomId = '';
    tt.roleId = '';
    tt.token = '';
    tt.snapshot = null;
    tt.lobbyData = null;
    tt.showRevealModal = false;
    tt.showScriptModal = false;
    tt.activeChannel = 'public';
    tt.unreadChannels.clear();
    tt.streams = {};
    tt.lastSearchNote = '';
    try { history.replaceState(null, '', location.pathname); } catch (e) {}
    if (backToSolo) {
      setTabletopMode(false);
    } else {
      render();
    }
  }

  function renderRevealModal(snap) {
    const rev = snap.reveal_data;
    const bg = el('div', 'tt-modal-bg');
    const modal = el('div', 'tt-modal');
    const head = el('div', 'tt-modal-head');
    head.appendChild(el('span', '', '🎭 真相大白与 AI 心路复盘'));
    const close = el('button', 'tt-btn-ghost tt-btn-sm', '关闭');
    close.addEventListener('click', () => { tt.showRevealModal = false; render(); });
    head.appendChild(close);
    modal.appendChild(head);

    const body = el('div', 'tt-modal-body');
    body.appendChild(el('span', 'tt-badge ' + (rev.detectives_win ? 'green' : 'red'),
      (rev.detectives_win ? '🎉 侦探阵营胜！成功指认真凶：' : '🕵️ 真凶逃脱！本局真凶是：') + rev.culprit_name));
    body.appendChild(el('p', '', '\n' + (rev.truth_summary || '')));

    body.appendChild(el('h4', '', '\n📊 全员投票详情'));
    for (const v of rev.votes || []) {
      body.appendChild(el('div', '', '• ' + v.voter_name + (v.is_ai ? ' [AI]' : ' [真人]') + ' 投给了 【' + v.target_name + '】 — ' + v.reason));
    }

    body.appendChild(el('h4', '', '\n🧠 AI 角色内心推理账本复盘'));
    const rolesMap = {};
    for (const r of rev.all_roles || []) rolesMap[r.role_id] = r;
    for (const rid of Object.keys(rev.ai_beliefs || {})) {
      const rInfo = rolesMap[rid] || { name: rid };
      const byAct = rev.ai_beliefs[rid] || {};
      const card = el('div', 'tt-belief-card');
      card.appendChild(el('div', 'tt-ev-title', rInfo.name + (rInfo.is_culprit ? '（真凶）' : '')));
      for (const actKey of Object.keys(byAct)) {
        const b = byAct[actKey] || {};
        const suspText = Object.keys(b.suspicion || {})
          .map(k => ((rolesMap[k] || {}).name || k) + ':' + b.suspicion[k])
          .join('，');
        card.appendChild(el('div', '', '第 ' + actKey + ' 幕嫌疑度：' + suspText));
        if ((b.discovered_contradictions || []).length) {
          card.appendChild(el('div', 'tt-role-sub', '抓到的矛盾：' + b.discovered_contradictions.join('；')));
        }
        card.appendChild(el('div', 'tt-role-bio', '内心策略：' + (b.strategy || '')));
      }
      body.appendChild(card);
    }

    body.appendChild(el('h4', '', '\n📜 全员秘密与真实时间线'));
    for (const r of rev.all_roles || []) {
      const card = el('div', 'tt-belief-card');
      const headRow = el('div', 'tt-seat-head');
      const port = el('div', 'portrait');
      port.innerHTML = ROLE_AVATARS[r.role_id] || AVATARS.generic;
      headRow.appendChild(port);
      const headTxt = el('div');
      headTxt.appendChild(el('div', 'tt-ev-title', r.name + ' · ' + r.title + (r.is_culprit ? '【真凶】' : '')));
      headRow.appendChild(headTxt);
      card.appendChild(headRow);
      card.appendChild(el('div', '', '核心秘密：' + r.core_secret));
      card.appendChild(el('div', 'tt-role-sub', '真实时间线：' + r.true_timeline));
      body.appendChild(card);
    }
    modal.appendChild(body);

    const isHost = snap.host_player_id === tt.playerId;
    const foot = el('div', 'tt-modal-foot');
    const closeFoot = el('button', 'tt-btn-ghost', '关闭弹窗继续复盘聊天');
    closeFoot.addEventListener('click', () => { tt.showRevealModal = false; render(); });
    const endBtn = el('button', 'tt-btn-ghost', '🚪 结束游戏');
    endBtn.addEventListener('click', () => leaveRoom(false));
    const againBtn = el('button', 'tt-btn', isHost ? '🔄 再来一局（重开本房）' : '🔄 另开新局');
    againBtn.addEventListener('click', () => {
      if (isHost) {
        sendWS({ type: 'reset_room' });
      } else {
        leaveRoom(false);
      }
    });
    foot.appendChild(closeFoot);
    foot.appendChild(endBtn);
    foot.appendChild(againBtn);
    modal.appendChild(foot);

    bg.appendChild(modal);
    return bg;
  }

  function leaveRoom(backToSolo) {
    clearInterval(tt.pingTimer);
    clearInterval(tt.tickTimer);
    const oldWs = tt.ws;
    tt.ws = null;
    if (oldWs) { try { oldWs.close(); } catch (e) {} }
    if (tt.roomId) {
      try { localStorage.removeItem(authKey(tt.roomId)); } catch (e) {}
    }
    try { localStorage.removeItem('tt_last_room'); } catch (e) {}
    tt.roomId = '';
    tt.roleId = '';
    tt.token = '';
    tt.snapshot = null;
    tt.lobbyData = null;
    tt.showRevealModal = false;
    tt.showScriptModal = false;
    tt.activeChannel = 'public';
    tt.unreadChannels.clear();
    tt.streams = {};
    tt.lastSearchNote = '';
    try { history.replaceState(null, '', location.pathname); } catch (e) {}
    if (backToSolo) {
      setTabletopMode(false);
    } else {
      render();
    }
  }

  function dmName(a, b) {
    return 'dm:' + [a, b].sort().join(':');
  }
  function peerFromDm(ch, me) {
    const parts = ch.split(':');
    return parts[1] === me ? parts[2] : parts[1];
  }

  // URL 携带 ?room=XXXXXX 时自动切到 4 人实体本大厅
  if (new URLSearchParams(location.search).get('room')) {
    setTabletopMode(true);
  }
})();
