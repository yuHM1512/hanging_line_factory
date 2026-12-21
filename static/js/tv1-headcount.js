/* TV-1: nút "icon người" mờ ở góc trái dưới (cùng kiểu nút đổi nguồn TV-3), mở bảng 2 tab:
   - Lao động: nhập LĐ thực tế (CN trực tiếp + gián tiếp) của kế hoạch đang mở, ngày đang xem.
     Khi đang gõ (chưa lưu) hiện OWE ước tính; bấm Lưu mới áp dụng cho TV.
     OWE = SAM × SL đạt ÷ (phút làm việc × số CN) — cùng công thức tv._owe_pct.
   - Nguyên nhân: chọn mốc giờ, nhập Nguyên nhân + HĐKP (cùng bảng app.tHourlyAction với /entry),
     lưu xong hiện ngay ở khung "Nguyên nhân & HĐKP" của TV-1. */
(function () {
  const SLOTS = ['7:30 – 9:30', '9:30 – 11:30', '12:30 – 14:30', '14:30 – 16:30', 'Sau 16:30'];
  const SLOT_ENDS = [570, 690, 870, 990];   // phút trong ngày kết thúc mốc 1..4
  let ctx = null;          // { mono, date, owe: stats.OWE, hdkp: [{Slot, RootCause, CAPAction}] }
  let onSaved = null;
  let tab = 'hc';

  const css = document.createElement('style');
  css.textContent = `
    #hc-btn{position:fixed;left:14px;bottom:14px;z-index:999;width:28px;height:28px;padding:0;border-radius:50%;
      border:1px solid rgba(255,255,255,.25);background:rgba(15,30,60,.55);color:#fff;cursor:pointer;
      opacity:.22;transition:opacity .2s;display:none;align-items:center;justify-content:center}
    #hc-btn:hover,#hc-btn:focus-visible{opacity:1}
    #hc-btn.set{box-shadow:0 0 0 2px rgba(89,199,140,.85)}
    #hc-modal{position:fixed;inset:0;z-index:1000;display:none;align-items:center;justify-content:center;
      background:rgba(10,20,40,.45);backdrop-filter:blur(3px)}
    #hc-modal.open{display:flex}
    #hc-modal *{box-sizing:border-box}
    #hc-modal .box{width:min(460px,92vw);background:#fff;border-radius:14px;box-shadow:0 20px 60px rgba(0,0,0,.3);
      font-family:Inter,system-ui,sans-serif;color:#14233B;overflow:hidden}
    #hc-modal .hd{background:linear-gradient(120deg,#1A3567,#2B5494);color:#fff;padding:14px 18px 0}
    #hc-modal .hd small{opacity:.8;font-size:12px;display:block;margin-bottom:10px}
    #hc-modal .tabs{display:flex;gap:4px}
    #hc-modal .tab{border:0;background:transparent;color:rgba(255,255,255,.7);font:600 14px Inter,sans-serif;
      padding:9px 14px;border-radius:8px 8px 0 0;cursor:pointer}
    #hc-modal .tab.on{background:#fff;color:#1A3567}
    #hc-modal .pane{display:none} #hc-modal .pane.on{display:block}
    #hc-modal .bd{padding:16px 18px}
    #hc-modal .row{display:flex;justify-content:space-between;font-size:13px;padding:4px 0;color:#4a5568}
    #hc-modal .row b{color:#14233B;font-family:'Roboto Mono',monospace}
    #hc-modal label{display:block;font-size:13px;font-weight:600;margin:12px 0 6px}
    #hc-modal input,#hc-modal select,#hc-modal textarea{width:100%;border-radius:8px;border:2px solid #d6deea;
      outline:none;color:#14233B;font-family:Inter,sans-serif}
    #hc-modal input{font:700 26px 'Roboto Mono',monospace;padding:8px 12px}
    #hc-modal select{font-size:15px;font-weight:600;padding:9px 10px;background:#fff}
    #hc-modal textarea{font-size:14px;padding:9px 11px;resize:vertical;min-height:64px;line-height:1.45}
    #hc-modal input:focus,#hc-modal select:focus,#hc-modal textarea:focus{border-color:#3C68AE}
    #hc-modal .cnt{font-size:11px;color:#9aa3b2;text-align:right;margin-top:2px}
    #hc-modal .est{margin-top:12px;border-radius:10px;padding:12px 14px;background:#F3F7FD}
    #hc-modal .est .v{font:800 30px Manrope,Inter,sans-serif}
    #hc-modal .est .pass{color:#14693F} #hc-modal .est .fail{color:#A6332F}
    #hc-modal .est small{display:block;font-size:12px;color:#6b7280;margin-top:2px}
    #hc-modal .hint{font-size:12px;color:#6b7280;margin-top:8px}
    #hc-modal .ft{display:flex;gap:8px;justify-content:flex-end;padding:0 18px 16px}
    #hc-modal button.b{border:0;border-radius:8px;padding:9px 16px;font:600 14px Inter,sans-serif;cursor:pointer}
    #hc-modal .b.pri{background:#1A3567;color:#fff} #hc-modal .b.pri:disabled{opacity:.45;cursor:default}
    #hc-modal .b.sec{background:#EEF2F7;color:#1C3A6E}
    #hc-modal .b.del{background:transparent;color:#A6332F;margin-right:auto}
    #hc-modal .msg{font-size:12px;color:#A6332F;min-height:16px;margin-top:8px}`;
  document.head.appendChild(css);

  const btn = document.createElement('button');
  btn.id = 'hc-btn';
  btn.type = 'button';
  btn.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">' +
    '<circle cx="12" cy="7" r="4"/><path d="M4 21c0-4.4 3.6-8 8-8s8 3.6 8 8z"/></svg>';
  document.body.appendChild(btn);

  const modal = document.createElement('div');
  modal.id = 'hc-modal';
  modal.innerHTML = `<div class="box" role="dialog" aria-modal="true" aria-label="Lao động & Nguyên nhân">
    <div class="hd"><small id="hc-sub"></small>
      <div class="tabs" role="tablist">
        <button class="tab" data-tab="hc" type="button" role="tab">Lao động</button>
        <button class="tab" data-tab="rc" type="button" role="tab">Nguyên nhân</button>
      </div></div>

    <div class="pane" data-pane="hc">
      <div class="bd">
        <div class="row"><span>LĐ định biên / Planned</span><b id="hc-plan">—</b></div>
        <div class="row"><span>SL đạt / Output</span><b id="hc-qty">—</b></div>
        <div class="row"><span>Phút làm việc / Working min</span><b id="hc-min">—</b></div>
        <div class="row"><span>SAM</span><b id="hc-sam">—</b></div>
        <label for="hc-input">Số CN thực tế (trực tiếp + gián tiếp)</label>
        <input id="hc-input" type="number" min="1" max="500" step="1" inputmode="numeric">
        <div class="est"><span>OWE ước tính / Estimated</span><div class="v" id="hc-est">—</div>
          <small id="hc-now"></small></div>
        <div class="msg" id="hc-msg"></div>
      </div>
      <div class="ft">
        <button class="b del" id="hc-del" type="button">Về định biên</button>
        <button class="b sec" data-close type="button">Huỷ</button>
        <button class="b pri" id="hc-save" type="button">Lưu</button>
      </div>
    </div>

    <div class="pane" data-pane="rc">
      <div class="bd">
        <label for="rc-slot" style="margin-top:0">Mốc giờ / Time slot</label>
        <select id="rc-slot"></select>
        <label for="rc-root">Nguyên nhân / Root cause</label>
        <textarea id="rc-root" maxlength="500" placeholder="Vì sao mốc này không đạt kế hoạch?"></textarea>
        <div class="cnt" id="rc-root-n"></div>
        <label for="rc-cap">HĐKP / Corrective action</label>
        <textarea id="rc-cap" maxlength="500" placeholder="Hành động khắc phục"></textarea>
        <div class="cnt" id="rc-cap-n"></div>
        <div class="hint">Lưu xong hiện ngay ở khung "Nguyên nhân &amp; HĐKP" trên TV-1. Xoá trống cả hai ô rồi Lưu = xoá mốc.</div>
        <div class="msg" id="rc-msg"></div>
      </div>
      <div class="ft">
        <button class="b del" id="rc-del" type="button">Xoá mốc</button>
        <button class="b sec" data-close type="button">Huỷ</button>
        <button class="b pri" id="rc-save" type="button">Lưu</button>
      </div>
    </div></div>`;
  document.body.appendChild(modal);

  const $ = id => document.getElementById(id);
  const input = $('hc-input');
  const fmt = n => (n === null || n === undefined) ? '—' : Number(n).toLocaleString('vi-VN');

  function owe(sam, qty, minutes, workers) {
    if (!(sam && qty && minutes && workers)) return 0;
    return Math.round(sam * qty / (minutes * workers) * 1000) / 10;
  }

  function showTab(name) {
    tab = name;
    modal.querySelectorAll('.tab').forEach(t => t.classList.toggle('on', t.dataset.tab === name));
    modal.querySelectorAll('.pane').forEach(p => p.classList.toggle('on', p.dataset.pane === name));
    setTimeout(() => {
      if (name === 'hc') { input.focus(); input.select(); } else $('rc-root').focus();
    }, 30);
  }

  // ---------------- Lao động ----------------
  function estimate() {
    const o = ctx.owe;
    const w = parseInt(input.value, 10);
    const valid = Number.isInteger(w) && w >= 1 && w <= 500;
    $('hc-save').disabled = !valid || w === o.WorkersActual;
    if (!valid) { $('hc-est').textContent = '—'; $('hc-est').className = 'v'; return; }
    const v = owe(o.SAM, o.Qty, o.Minutes, w);
    $('hc-est').textContent = v + '%';
    $('hc-est').className = 'v ' + (v >= o.Target ? 'pass' : 'fail');
  }

  function fillHeadcount() {
    const o = ctx.owe;
    $('hc-plan').textContent = fmt(o.WorkersPlan);
    $('hc-qty').textContent = fmt(o.Qty);
    $('hc-min').textContent = fmt(o.Minutes);
    $('hc-sam').textContent = o.SAM ? o.SAM : '—';
    $('hc-now').textContent = 'Đang hiển thị: ' + o.Pct + '% với ' + fmt(o.Workers) + ' CN' +
      (o.WorkersActual ? ' (đã nhập)' : ' (định biên)') + ' · Mục tiêu ' + o.Target + '%';
    $('hc-del').style.visibility = o.WorkersActual ? 'visible' : 'hidden';
    $('hc-msg').textContent = o.SAM ? '' : 'Mã hàng chưa có SAM nên chưa tính được OWE.';
    input.value = o.WorkersActual || o.WorkersPlan || '';
    estimate();
  }

  // ---------------- Nguyên nhân ----------------
  const slotRow = slot => (ctx.hdkp || []).find(r => Number(r.Slot) === slot) || {};
  const hasText = r => [r.RootCause, r.CAPAction].some(v => String(v ?? '').trim());

  function defaultSlot() {
    const now = new Date();
    const today = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' +
      String(now.getDate()).padStart(2, '0');
    if (ctx.date === today) {
      const m = now.getHours() * 60 + now.getMinutes();
      return SLOT_ENDS.filter(end => m >= end).length + 1;   // mốc đang chạy
    }
    const filled = (ctx.hdkp || []).filter(hasText).map(r => Number(r.Slot));
    return filled.length ? Math.max(...filled) : 1;
  }

  function counters() {
    $('rc-root-n').textContent = $('rc-root').value.length + '/500';
    $('rc-cap-n').textContent = $('rc-cap').value.length + '/500';
  }

  function rcValidate() {
    const slot = Number($('rc-slot').value);
    const cur = slotRow(slot);
    const root = $('rc-root').value.trim(), cap = $('rc-cap').value.trim();
    const changed = root !== String(cur.RootCause ?? '').trim() || cap !== String(cur.CAPAction ?? '').trim();
    const missingRoot = cap && !root;
    $('rc-msg').textContent = missingRoot ? 'Cần nhập nguyên nhân trước khi nhập HĐKP.' : '';
    $('rc-save').disabled = !changed || missingRoot;
    $('rc-del').style.visibility = hasText(cur) ? 'visible' : 'hidden';
    counters();
  }

  function loadSlot() {
    const r = slotRow(Number($('rc-slot').value));
    $('rc-root').value = r.RootCause || '';
    $('rc-cap').value = r.CAPAction || '';
    rcValidate();
  }

  function fillCause(keepSlot) {
    const sel = $('rc-slot');
    const keep = keepSlot ? Number(sel.value) : null;
    sel.innerHTML = SLOTS.map((label, i) => {
      const done = hasText(slotRow(i + 1));
      return `<option value="${i + 1}">Mốc ${i + 1} · ${label}${done ? '  ✓ đã nhập' : ''}</option>`;
    }).join('');
    sel.value = String(keep || defaultSlot());
    loadSlot();
  }

  // ---------------- chung ----------------
  function open() {
    if (!ctx) return;
    $('hc-sub').textContent = ctx.mono + ' · ' + ctx.date;
    fillHeadcount();
    fillCause(false);
    modal.classList.add('open');
    showTab(tab);
  }

  function close() { modal.classList.remove('open'); }

  async function put(url, body, saveBtn, msgEl) {
    saveBtn.disabled = true;
    msgEl.textContent = '';
    try {
      const r = await fetch(url, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mono: ctx.mono, date: ctx.date, ...body }),
      });
      if (!r.ok) {
        const e = await r.json().catch(() => ({}));
        throw new Error(typeof e.detail === 'string' ? e.detail : (e.detail ? 'Dữ liệu không hợp lệ' : 'HTTP ' + r.status));
      }
      close();
      if (onSaved) onSaved();
    } catch (e) {
      msgEl.textContent = 'Không lưu được: ' + e.message;
      saveBtn.disabled = false;
    }
  }

  const saveHeadcount = hc => put('/tv/api/tv1/headcount', { headcount: hc }, $('hc-save'), $('hc-msg'));
  const saveCause = (root, cap) => put('/tv/api/tv1/hourly-action',
    { slot: Number($('rc-slot').value), root_cause: root, cap_action: cap }, $('rc-save'), $('rc-msg'));

  btn.addEventListener('click', open);
  modal.querySelectorAll('.tab').forEach(t => t.addEventListener('click', () => showTab(t.dataset.tab)));
  modal.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', close));
  modal.addEventListener('click', e => { if (e.target === modal) close(); });
  modal.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });

  input.addEventListener('input', estimate);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !$('hc-save').disabled) saveHeadcount(parseInt(input.value, 10));
  });
  $('hc-save').addEventListener('click', () => saveHeadcount(parseInt(input.value, 10)));
  $('hc-del').addEventListener('click', () => saveHeadcount(null));

  $('rc-slot').addEventListener('change', loadSlot);
  $('rc-root').addEventListener('input', rcValidate);
  $('rc-cap').addEventListener('input', rcValidate);
  $('rc-save').addEventListener('click', () => saveCause($('rc-root').value.trim(), $('rc-cap').value.trim()));
  $('rc-del').addEventListener('click', () => saveCause('', ''));

  window.TV1Headcount = {
    /** Gọi sau mỗi lần render TV-1. Ẩn nút với chuyền bệt / dữ liệu không có đầu vào OWE. */
    update(mono, date, owe, reload, hdkp) {
      onSaved = reload;
      const ok = owe && 'WorkersPlan' in owe && !String(mono).startsWith('flat:');
      ctx = ok ? { mono, date, owe, hdkp: hdkp || [] } : null;
      btn.style.display = ok ? 'flex' : 'none';
      if (!ok) return;
      btn.classList.toggle('set', !!owe.WorkersActual);
      btn.title = 'Lao động thực tế & Nguyên nhân / HĐKP' + (owe.WorkersActual
        ? ' — LĐ đã nhập: ' + owe.WorkersActual + ' CN'
        : ' — đang dùng LĐ định biên ' + owe.WorkersPlan + ' CN');
      btn.setAttribute('aria-label', btn.title);
      // Bảng đang mở thì không nạp lại (auto-refresh 1 phút không xoá chữ đang gõ).
    },
  };
})();
