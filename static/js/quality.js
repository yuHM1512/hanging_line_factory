/* =========================================================
   Chất lượng chuyền treo — logic render (vanilla ES2020)
   - Yêu cầu: Chart.js 4.4 đã nạp (global `Chart`).
   - Không biến toàn cục (bọc IIFE).
   - Dữ liệu: /quality/api/filters, /quality/api/data (admin).
   ========================================================= */
(function () {
  'use strict';

  /* -------------------------------------------------------
     DỮ LIỆU — API /quality/* (app/quality_dashboard.py)
     ------------------------------------------------------- */
  async function loadFilters() {
    return Admin.fetchJSON('/quality/api/filters');
  }
  async function loadData(params) {
    const q = new URLSearchParams();
    Object.keys(params).forEach(function (k) { if (params[k] != null && params[k] !== '') q.set(k, params[k]); });
    history.replaceState(null, '', '/quality?' + q.toString());
    return Admin.fetchJSON('/quality/api/data?' + q.toString());
  }

  /* -------------------------------------------------------
     DRILL-DOWN
     ------------------------------------------------------- */
  function onDrillDay(dateISO) {
    $('[data-q-from]').value = dateISO;
    $('[data-q-to]').value = dateISO;
    apply().then(function () { showTab('station'); });
  }
  function onDrillPlan(mono) {
    const p = ((curFilters && curFilters.plans) || []).find(function (x) { return x.MONo === mono; });
    if (p && selLine !== 'all' && String(p.LineNo) !== String(selLine)) {
      selLine = 'all';
      $('[data-q-line]').value = 'all';
    }
    selPlan = mono;
    buildPlanCombo();
    apply().then(function () { showTab('station'); });
  }

  /* -------------------------------------------------------
     TIỆN ÍCH
     ------------------------------------------------------- */
  const C = {
    blue: '#0056d2', navy: '#001848', sec: '#435b9f',
    err: '#D74C4C', errSoft: 'rgba(215,76,76,.82)', ok: '#59C78C', okInk: '#14693F',
    amber: '#E0A53B', ink2: '#424654',
    grid: '#eceef1', lower: '#edeeef'
  };
  const nfInt = new Intl.NumberFormat('vi-VN');
  function vnInt(n) { return n == null ? '—' : nfInt.format(Math.round(n)); }
  function vnDec(n, d) {
    return n == null ? '—' : new Intl.NumberFormat('vi-VN', { minimumFractionDigits: d, maximumFractionDigits: d }).format(n);
  }
  function vnPct(n, d) { d = d == null ? 2 : d; return n == null ? '—' : vnDec(n, d) + '%'; }
  function vnHours(n) { return n == null ? '—' : vnDec(n, 1) + ' giờ'; }
  /* % tính từ tử/mẫu thô: không để làm tròn hiện "100,00%" khi còn thiếu,
     hay "0,00%" khi có lỗi. */
  function vnPctN(num, den, d) {
    d = d == null ? 2 : d;
    if (num == null || !den) return '—';
    const v = num / den * 100;
    const step = Math.pow(10, -d);
    if (num > 0 && v < step) return '< ' + vnDec(step, d) + '%';
    if (num < den && v > 100 - step) return '> ' + vnDec(100 - step, d) + '%';
    return vnDec(v, d) + '%';
  }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function dmy(iso) { const p = String(iso).split('-'); return p.length === 3 ? p[2] + '/' + p[1] : iso; }
  function todayISO() {
    const d = new Date();
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
  }
  function isoAdd(iso, days) {
    const d = new Date(iso + 'T12:00:00');
    d.setDate(d.getDate() + days);
    return d.toISOString().slice(0, 10);
  }
  function trunc(s, n) { s = String(s == null ? '' : s); return s.length > n ? s.slice(0, n - 1) + '…' : s; }

  /* -------------------------------------------------------
     TRẠNG THÁI NỘI BỘ
     ------------------------------------------------------- */
  let root = null;
  let curData = null;
  let curTab = 'overview';
  let curPMode = 'split';
  let curFilters = null;
  let selLine = 'all';
  let selPlan = 'all';
  const charts = {};

  function $(sel, base) { return (base || root).querySelector(sel); }
  function $all(sel, base) { return Array.prototype.slice.call((base || root).querySelectorAll(sel)); }
  function canvas(name) { return $('[data-q-chart="' + name + '"]'); }
  function destroy(name) { if (charts[name]) { charts[name].destroy(); delete charts[name]; } }

  /* Plugin vẽ đường/vạch mục tiêu (nét đứt cam) — tránh dùng plugin ngoài. */
  function targetPlugin(axis, getValue) {
    return {
      id: 'qtarget_' + axis + '_' + Math.random().toString(36).slice(2),
      afterDatasetsDraw: function (chart) {
        const v = getValue();
        if (v == null) return;
        const area = chart.chartArea, sc = chart.scales, ctx = chart.ctx;
        ctx.save();
        ctx.beginPath();
        ctx.setLineDash([5, 4]);
        ctx.lineWidth = 1.5;
        ctx.strokeStyle = C.amber;
        if (axis === 'y') {
          const y = sc.y.getPixelForValue(v);
          ctx.moveTo(area.left, y); ctx.lineTo(area.right, y);
        } else {
          const x = sc.x.getPixelForValue(v);
          ctx.moveTo(x, area.top); ctx.lineTo(x, area.bottom);
        }
        ctx.stroke();
        ctx.restore();
      }
    };
  }

  const BASE_SCALE_X = { grid: { display: false }, ticks: { color: '#9aa1ab', font: { size: 10, family: 'Inter, system-ui, sans-serif' } } };
  const BASE_SCALE_Y = { beginAtZero: true, grid: { color: C.grid, drawTicks: false }, border: { display: false }, ticks: { color: '#9aa1ab', font: { size: 10, family: 'Inter, system-ui, sans-serif' } } };

  /* -------------------------------------------------------
     setState('loading' | 'empty' | 'error' | 'data')
     ------------------------------------------------------- */
  function setState(s) {
    $all('[data-q-state]').forEach(function (el) { el.hidden = el.getAttribute('data-q-state') !== s; });
  }

  /* -------------------------------------------------------
     CHUYỂN TAB
     ------------------------------------------------------- */
  function showTab(tab) {
    curTab = tab;
    $all('.q-seg [data-q-tab]').forEach(function (b) { b.classList.toggle('q-on', b.getAttribute('data-q-tab') === tab); });
    $all('[data-q-panel]').forEach(function (p) { p.hidden = p.getAttribute('data-q-panel') !== tab; });
    // Chart cần resize khi panel vừa hiện
    Object.keys(charts).forEach(function (k) { if (charts[k]) charts[k].resize(); });
  }

  /* =======================================================
     RENDER(DATA)
     ======================================================= */
  function render(data) {
    curData = data;
    if (!data) { setState('empty'); return; }

    renderChips(data);
    renderKpis(data);
    renderTrend(data);
    renderBars(data);
    renderQc(data);
    renderRank(data);
    renderPlanTable(data);
    renderPareto(data);
    renderTram(data);
    renderInsights(data);
    renderRepeat(data);
    renderWorkers(data);
    renderQcStaff(data);
    renderSlots(data);
    renderRepair(data);
    renderPending(data);

    // Ẩn legend mục tiêu nếu không có target
    const hasTarget = data.target != null;
    const lt = $('[data-q-legend-target]'); if (lt) lt.style.display = hasTarget ? '' : 'none';
    const lo = $('[data-q-legend-over]'); if (lo) lo.style.display = hasTarget ? '' : 'none';
    const rs = $('[data-q-rank-sub]');
    if (rs) rs.textContent = 'Vạch cam = mục tiêu ' + vnPct(data.target_default != null ? data.target_default : data.target, 1) + ' (chỉ áp cho kế hoạch đã gắn Nhu cầu mẹ). Xanh = đạt, đỏ = vượt, xám xanh = chưa có mục tiêu.';
  }

  function renderChips(d) {
    const el = $('[data-q-chips]');
    const chips = [
      { ic: 'event', tx: vnInt(d.plans) + ' kế hoạch' },
      { ic: 'groups', tx: selLine === 'all' ? 'Tất cả tổ' : 'Tổ ' + selLine },
      { ic: 'date_range', tx: dmy(d.range.from) + ' → ' + dmy(d.range.to) }
    ];
    if (d.target != null) chips.push({ ic: 'flag', tx: 'Mục tiêu ≤ ' + vnPct(d.target, 1) });
    el.innerHTML = chips.map(function (c) {
      return '<span class="q-chip"><span class="q-ms">' + c.ic + '</span>' + esc(c.tx) + '</span>';
    }).join('');
  }

  function renderKpis(d) {
    const k = d.kpi, t = d.target;
    const has = t != null && k.ti_le_loi != null;
    const over = has && k.ti_le_loi > t;
    const rateTone = !has ? 'neu' : over ? 'fail' : 'pass';
    const badge = !has ? ''
      : over ? '<span class="q-badge q-badge-err"><span class="q-ms">warning</span>VƯỢT MỤC TIÊU</span>'
             : '<span class="q-badge q-badge-ok"><span class="q-ms">check_circle</span>ĐẠT MỤC TIÊU</span>';
    // Thước đo tỉ lệ so với mục tiêu: mục tiêu nằm giữa thước
    let gauge = '';
    if (has) {
      const scale = t * 2;
      const w = Math.max(2, Math.min(100, k.ti_le_loi / scale * 100));
      gauge = '<div class="q-gauge"><i style="width:' + w + '%"></i><b style="left:50%"></b></div>'
        + '<span class="q-khint">Mục tiêu ≤ ' + vnPct(t, 1) + (over
          ? ' · cao hơn ' + vnDec(k.ti_le_loi - t, 2) + ' điểm %'
          : ' · thấp hơn ' + vnDec(t - k.ti_le_loi, 2) + ' điểm %') + '</span>';
    } else {
      gauge = '<span class="q-khint">Chưa có mục tiêu (kế hoạch chưa gắn Nhu cầu mẹ)</span>';
    }
    const reworkPct = k.ti_le_tai_che;
    const barW = reworkPct == null ? 0 : Math.max(0, Math.min(100, reworkPct));
    const pending = k.chua_tai_che;
    const reTone = k.sp_loi ? (pending > 0 ? 'fail' : 'pass') : 'neu';  // 100% = xanh, dưới 100% = đỏ
    const pendingFlag = pending != null && pending > 0
      ? '<span class="q-flag"><span class="q-ms">report</span>' + vnInt(pending) + ' SP chưa tái chế</span>'
      : '<span class="q-khint">Đã sửa đạt toàn bộ</span>';
    // SP đạt gồm cả SP đã sửa đạt lại → "SP đạt / SP đã kiểm" gần như luôn ~100% và không
    // nói lên chất lượng. Card SP đạt chỉ nêu FPY (đạt ngay lần đầu) + mẫu số.
    const cards = [
      { label: 'SP đạt', icon: 'verified', tone: 'pass', val: vnInt(k.dat),
        hint: k.kiem ? 'FPY ' + vnPct(k.fpy, 1) + ' · trên ' + vnInt(k.kiem) + ' SP đã kiểm' : 'Sản phẩm qua trạm chốt' },
      { label: 'SP lỗi', icon: 'report', tone: 'fail', val: vnInt(k.sp_loi),
        hint: 'SP bị QC loại ≥ 1 lần trong kỳ' },
      { label: 'Tỉ lệ lỗi', icon: rateTone === 'fail' ? 'trending_up' : 'speed', tone: rateTone, hero: true,
        val: vnPctN(k.sp_loi, k.kiem, 2), extra: badge + gauge, skipHint: true },
      { label: 'Tỉ lệ tái chế', icon: 'build_circle', tone: reTone, val: vnPctN(k.tai_che, k.sp_loi, 1),
        extra: '<div class="q-prog"><i style="width:' + barW + '%"></i></div>'
          + '<span class="q-khint">' + esc(vnInt(k.tai_che) + '/' + vnInt(k.sp_loi) + ' SP đã sửa đạt') + '</span>'
          + pendingFlag, skipHint: true },
      { label: 'Thời gian sửa TB', icon: 'timer', tone: 'neu',
        val: k.gio_sua_tb == null ? '—' : vnDec(k.gio_sua_tb, 1) + '<span class="q-kunit">giờ</span>',
        hint: k.so_sp_sua ? 'Bình quân ' + vnInt(k.so_sp_sua) + ' SP · lâu nhất ' + vnHours(k.gio_sua_max) : 'Bình quân theo SP' }
    ];
    // Cấu trúc cố định 3 hàng (nhãn / số / phần phụ) → CSS căn thẳng hàng giữa các card.
    $('[data-q-kpis]').innerHTML = cards.map(function (c) {
      return '<div class="q-kpi q-t-' + c.tone + (c.hero ? ' q-kpi-hero' : '') + '">'
        + '<div class="q-ktop"><span class="q-klabel">' + esc(c.label) + '</span>'
        + '<span class="q-kic"><span class="q-ms">' + c.icon + '</span></span></div>'
        + '<span class="q-kval">' + c.val + '</span>'
        + '<div class="q-kmeta">'
        + (c.extra || '')
        + (c.skipHint ? '' : '<span class="q-khint">' + esc(c.hint) + '</span>')
        + '</div></div>';
    }).join('');
  }

  function renderTrend(d) {
    destroy('trend');
    const cv = canvas('trend'); if (!cv || typeof Chart === 'undefined') return;
    const labels = d.trend.map(function (r) { return dmy(r.date); });
    const vals = d.trend.map(function (r) { return r.ti_le_loi; });
    const dates = d.trend.map(function (r) { return r.date; });
    const t = d.target;
    const maxV = Math.max.apply(null, vals.concat(t != null ? [t] : [0]));
    charts.trend = new Chart(cv.getContext('2d'), {
      type: 'line',
      data: {
        labels: labels,
        datasets: [{
          // tension 0: đường cong Bézier vọt quá điểm thật (dưới 0% / trên đỉnh) giữa 2 ngày.
          data: vals, borderColor: C.blue, borderWidth: 2, tension: 0,
          pointRadius: function (ctx) { return t != null && vals[ctx.dataIndex] > t ? 4.5 : 3; },
          pointHoverRadius: 6,
          pointBackgroundColor: function (ctx) { return t == null ? '#fff' : vals[ctx.dataIndex] > t ? C.err : C.ok; },
          pointBorderColor: function (ctx) { return t == null ? C.blue : vals[ctx.dataIndex] > t ? C.err : C.ok; },
          pointBorderWidth: 2, fill: false
        }]
      },
      options: Object.assign(baseOptions(function (i) { onDrillDay(dates[i]); }), {
        scales: {
          x: BASE_SCALE_X,
          y: Object.assign({}, BASE_SCALE_Y, { suggestedMax: Math.ceil(maxV * 1.2 * 10) / 10, ticks: Object.assign({}, BASE_SCALE_Y.ticks, { callback: function (v) { return vnDec(v, 0) + '%'; } }) })
        },
        plugins: { legend: { display: false }, tooltip: trendTooltip(d) }
      }),
      plugins: [targetPlugin('y', function () { return t; })]
    });
  }

  function trendTooltip(d) {
    return {
      backgroundColor: '#fff', titleColor: C.navy, bodyColor: C.ink2, borderColor: C.lower, borderWidth: 1,
      padding: 10, displayColors: false,
      callbacks: {
        title: function (items) { return 'Ngày ' + items[0].label; },
        label: function (ctx) {
          const r = d.trend[ctx.dataIndex];
          return ['Tỉ lệ lỗi: ' + vnPct(r.ti_le_loi), 'SP lỗi: ' + vnInt(r.sp_loi), 'SP đạt: ' + vnInt(r.dat)];
        }
      }
    };
  }

  function renderBars(d) {
    destroy('bars');
    const cv = canvas('bars'); if (!cv || typeof Chart === 'undefined') return;
    const labels = d.trend.map(function (r) { return dmy(r.date); });
    const vals = d.trend.map(function (r) { return r.sp_loi; });
    const dates = d.trend.map(function (r) { return r.date; });
    charts.bars = new Chart(cv.getContext('2d'), {
      type: 'bar',
      data: { labels: labels, datasets: [{ data: vals, backgroundColor: C.errSoft, hoverBackgroundColor: C.err, borderRadius: 4, borderSkipped: false, maxBarThickness: 16 }] },
      options: Object.assign(baseOptions(function (i) { onDrillDay(dates[i]); }), {
        scales: { x: BASE_SCALE_X, y: Object.assign({}, BASE_SCALE_Y, { ticks: Object.assign({}, BASE_SCALE_Y.ticks, { precision: 0 }) }) },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#fff', titleColor: C.navy, bodyColor: C.ink2, borderColor: C.lower, borderWidth: 1, padding: 10, displayColors: false,
            callbacks: {
              title: function (items) { return 'Ngày ' + items[0].label; },
              label: function (ctx) { return vnInt(d.trend[ctx.dataIndex].sp_loi) + ' SP lỗi'; }
            }
          }
        }
      })
    });
  }

  function renderQc(d) {
    const maxRate = Math.max.apply(null, d.qc_points.map(function (q) { return q.ti_le || 0; }).concat([0.01]));
    $('[data-q-qc]').innerHTML = d.qc_points.map(function (q) {
      const role = q.StRole === 13 ? 'Trạm chốt (StRole 13)' : 'KCS giữa chuyền (StRole ' + esc(q.StRole) + ')';
      const w = q.ti_le == null ? 0 : (q.ti_le / maxRate * 100);
      return '<tr>'
        + '<td class="q-first q-mono">St ' + esc(q.StNo) + '</td>'
        + '<td>' + esc(role) + '</td>'
        + '<td>' + esc(q.ten) + '</td>'
        + '<td class="q-num">' + vnInt(q.sp_loi) + '</td>'
        + '<td class="q-num">' + vnInt(q.sp_qua) + '</td>'
        + '<td class="q-last"><div class="q-ratecell"><div class="q-inbar"><i style="width:' + w.toFixed(0) + '%"></i></div><span class="q-mono">' + vnPct(q.ti_le) + '</span></div></td>'
        + '</tr>';
    }).join('');
  }

  function planTarget(d, p) { return p.NhuCauMe ? (d.target_default != null ? d.target_default : d.target) : null; }

  function sortedPlans(d) { return d.by_mo.slice().sort(function (a, b) { return (b.ti_le_loi || 0) - (a.ti_le_loi || 0); }); }

  function renderRank(d) {
    destroy('rank');
    const cv = canvas('rank'); if (!cv || typeof Chart === 'undefined') return;
    const plans = sortedPlans(d);
    const labels = plans.map(function (p) { return p.MONo; });
    const vals = plans.map(function (p) { return p.ti_le_loi; });
    const t = plans.some(function (p) { return p.NhuCauMe; }) ? planTarget(d, { NhuCauMe: 1 }) : null;
    const maxV = Math.max.apply(null, vals.concat(t != null ? [t] : [0]));
    cv.parentNode.style.height = Math.max(120, plans.length * 34 + 50) + 'px';
    charts.rank = new Chart(cv.getContext('2d'), {
      type: 'bar',
      data: {
        labels: labels,
        datasets: [{
          data: vals, borderRadius: 4, borderSkipped: false, maxBarThickness: 22,
          backgroundColor: plans.map(function (p) {
            const pt = planTarget(d, p);
            return pt == null || p.ti_le_loi == null ? C.sec : p.ti_le_loi > pt ? C.err : C.ok;
          })
        }]
      },
      options: Object.assign(baseOptions(function (i) { onDrillPlan(plans[i].MONo); }), {
        indexAxis: 'y',
        scales: {
          x: Object.assign({}, BASE_SCALE_Y, { suggestedMax: Math.ceil(maxV * 1.2 * 10) / 10, ticks: Object.assign({}, BASE_SCALE_Y.ticks, { callback: function (v) { return vnDec(v, 0) + '%'; } }) }),
          y: { grid: { display: false }, border: { display: false }, ticks: { color: C.ink2, font: { size: 12, family: 'Inter, system-ui, sans-serif' } } }
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#fff', titleColor: C.navy, bodyColor: C.ink2, borderColor: C.lower, borderWidth: 1, padding: 10, displayColors: false,
            callbacks: {
              title: function (items) { return items[0].label; },
              label: function (ctx) { const p = plans[ctx.dataIndex]; return ['Tỉ lệ lỗi: ' + vnPct(p.ti_le_loi), 'SP lỗi: ' + vnInt(p.sp_loi), 'SP đạt: ' + vnInt(p.dat)]; }
            }
          }
        }
      }),
      plugins: [targetPlugin('x', function () { return t; })]
    });
  }

  function renderPlanTable(d) {
    $('[data-q-plan]').innerHTML = sortedPlans(d).map(function (p) {
      const t = planTarget(d, p);
      const over = t != null && p.ti_le_loi != null && p.ti_le_loi > t;
      const pass = t != null && p.ti_le_loi != null && !over;
      const loai = p.LoaiHang === 'Mới' ? 'q-pill q-pill-new' : 'q-pill q-pill-rep';
      const styleTxt = p.NhuCauMe ? 'Mã ' + p.StyleNo : 'Mã ' + p.StyleNo + ' · chưa gắn NC mẹ';
      const rateTxt = vnPctN(p.sp_loi, p.kiem, 2);
      const tileCell = over ? '<span class="q-pill q-pill-warn">' + rateTxt + '</span>'
        : pass ? '<span class="q-pill q-pill-ok">' + rateTxt + '</span>' : rateTxt;
      const chua = p.chua_tai_che != null && p.chua_tai_che > 0 ? vnInt(p.chua_tai_che) : '—';
      let top = '—';
      if (p.top_cd) top = '<b class="q-mono">#' + esc(p.top_cd.SeqNo) + '</b> ' + esc(trunc(p.top_cd.SeqName, 42)) + '<span class="q-cellsub">' + esc(vnInt(p.top_cd.sp_loi) + ' SP lỗi') + '</span>';
      return '<tr class="q-click' + (over ? ' q-hot' : '') + '" data-q-mono="' + esc(p.MONo) + '">'
        + '<td class="q-first q-mono">' + esc(p.LineNo) + '</td>'
        + '<td><b>' + esc(p.MONo) + '</b><span class="q-cellsub">' + esc(styleTxt) + '</span></td>'
        + '<td><span class="' + loai + '">' + esc(p.LoaiHang) + '</span></td>'
        + '<td class="q-num">' + vnInt(p.dat) + '</td>'
        + '<td class="q-num">' + vnInt(p.sp_loi) + '</td>'
        + '<td class="q-num">' + tileCell + '</td>'
        + '<td class="q-num">' + vnPctN(p.tai_che, p.sp_loi, 1) + '</td>'
        + '<td class="q-num">' + chua + '</td>'
        + '<td class="q-last">' + top + '</td>'
        + '</tr>';
    }).join('');
  }

  function renderPareto(d) {
    const split = curPMode === 'split';
    const rows = (split ? d.pareto_cd : d.pareto_name).slice().sort(function (a, b) { return (b.sp_loi || 0) - (a.sp_loi || 0); });
    const tot = rows.reduce(function (s, r) { return s + (r.sp_loi || 0); }, 0) || 1;

    // Bảng + cộng dồn + nhóm 80%
    let acc = 0;
    const tbodyRows = rows.map(function (r) {
      const before = acc; acc += (r.sp_loi || 0);
      const cum = acc / tot * 100;
      const inTop = before / tot * 100 < 80;
      const planCell = split ? '<td class="q-mono">' + esc(r.MONo) + '</td>' : '<td class="q-mono">' + vnInt(r.so_mo) + ' kế hoạch</td>';
      const clickAttr = split ? ' class="q-click" data-q-mono="' + esc(r.MONo) + '"' : '';
      return '<tr' + (inTop ? ' class="q-band' + (split ? ' q-click' : '') + '"' : clickAttr) + (inTop && split ? ' data-q-mono="' + esc(r.MONo) + '"' : '') + '>'
        + '<td class="q-first">' + (split ? '<b class="q-mono">#' + esc(r.SeqNo) + '</b> ' : '') + esc(trunc(r.SeqName, 46)) + '</td>'
        + planCell
        + '<td class="q-num">' + vnInt(r.sp_loi) + '</td>'
        + '<td class="q-num">' + vnInt(r.sp_lam) + '</td>'
        + '<td class="q-num">' + vnPct(r.ti_le) + '</td>'
        + '<td class="q-last q-num" title="Cộng SP lỗi từ dòng đầu đến dòng này, chia tổng">' + vnPct(cum, 1) + '</td>'
        + '</tr>';
    });
    $('[data-q-cd]').innerHTML = tbodyRows.join('');

    // Biểu đồ
    destroy('cd');
    const cv = canvas('cd'); if (!cv || typeof Chart === 'undefined') return;
    const top = rows.slice(0, 15);
    cv.parentNode.style.height = Math.max(160, top.length * 30 + 40) + 'px';
    const labels = top.map(function (r) { return split ? r.MONo + ' · #' + r.SeqNo : trunc(r.SeqName, 28); });
    const vals = top.map(function (r) { return r.sp_loi; });
    charts.cd = new Chart(cv.getContext('2d'), {
      type: 'bar',
      data: { labels: labels, datasets: [{ data: vals, backgroundColor: C.sec, borderRadius: 4, borderSkipped: false, maxBarThickness: 18 }] },
      options: Object.assign(baseOptions(function (i) { if (split) onDrillPlan(top[i].MONo); }), {
        indexAxis: 'y',
        scales: {
          x: Object.assign({}, BASE_SCALE_Y, { ticks: Object.assign({}, BASE_SCALE_Y.ticks, { precision: 0 }) }),
          y: { grid: { display: false }, border: { display: false }, ticks: { color: C.ink2, font: { size: 11, family: 'Inter, system-ui, sans-serif' } } }
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#fff', titleColor: C.navy, bodyColor: C.ink2, borderColor: C.lower, borderWidth: 1, padding: 10, displayColors: false,
            callbacks: {
              title: function (items) { const r = top[items[0].dataIndex]; return (split ? '#' + r.SeqNo + ' ' : '') + r.SeqName; },
              label: function (ctx) { const r = top[ctx.dataIndex]; return ['SP lỗi: ' + vnInt(r.sp_loi), 'SP làm: ' + vnInt(r.sp_lam), 'Tỉ lệ: ' + vnPct(r.ti_le)]; }
            }
          }
        }
      })
    });
  }

  function renderTram(d) {
    const groups = {};
    const order = [];
    d.tram_cd.forEach(function (t) {
      const key = t.MONo + '§' + t.SeqNo;
      if (!groups[key]) { groups[key] = { MONo: t.MONo, SeqNo: t.SeqNo, SeqName: t.SeqName, rows: [] }; order.push(key); }
      groups[key].rows.push(t);
    });
    const gMax = Math.max.apply(null, d.tram_cd.map(function (t) { return t.ti_le || 0; }).concat([0.01]));
    const html = order.map(function (key) {
      const g = groups[key];
      const rws = g.rows.slice().sort(function (a, b) { return (b.ti_le || 0) - (a.ti_le || 0); });
      const localMax = Math.max.apply(null, rws.map(function (r) { return r.ti_le || 0; }));
      const rowsHtml = rws.map(function (r) {
        const w = r.ti_le == null ? 0 : (r.ti_le / gMax * 100);
        const hi = rws.length > 1 && r.ti_le === localMax ? ' q-hi' : '';
        return '<div class="q-prow"><span class="q-st">Trạm ' + esc(r.StNo) + '</span>'
          + '<div class="q-pbar"><i class="' + hi.trim() + '" style="width:' + w.toFixed(0) + '%"></i></div>'
          + '<span class="q-pv">' + vnPctN(r.sp_loi, r.sp_lam, 2)
          + '<small>' + esc(vnInt(r.sp_loi) + '/' + vnInt(r.sp_lam) + ' SP') + '</small></span></div>';
      }).join('');
      return '<div class="q-pgroup"><h3><span class="q-mono">#' + esc(g.SeqNo) + '</span> ' + esc(trunc(g.SeqName, 48))
        + ' <small>' + esc(g.MONo + ' · ' + (rws.length > 1 ? rws.length + ' trạm song song' : '1 trạm')) + '</small></h3>' + rowsHtml + '</div>';
    }).join('');
    $('[data-q-tram]').innerHTML = html || emptyInline('precision_manufacturing', 'Không có dữ liệu trạm', 'Chưa có bản ghi trạm × công đoạn trong phạm vi này.');
  }

  function renderInsights(d) {
    const el = $('[data-q-insights]');
    const list = (d.insights || []).slice(0, 3);
    if (!list.length) { el.innerHTML = ''; return; }
    el.innerHTML = list.map(function (it) {
      const cmp = it.he_so != null
        ? ' — cao gấp <b>' + esc(vnDec(it.he_so, 1)) + ' lần</b> trạm <b>' + esc(it.thap.StNo) + '</b> (<b>' + vnPct(it.thap.ti_le) + '</b>)'
        : ' trong khi trạm <b>' + esc(it.thap.StNo) + '</b> không có SP lỗi';
      return '<div class="q-insight"><span class="q-ms">lightbulb</span><span>'
        + esc(it.MONo) + ' · công đoạn <b class="q-mono">#' + esc(it.SeqNo) + '</b> chạy ở ' + esc(it.so_tram) + ' trạm: '
        + 'trạm <b>' + esc(it.cao.StNo) + '</b> có tỉ lệ lỗi <b>' + vnPct(it.cao.ti_le) + '</b>' + cmp
        + '. Cần kiểm tra máy/thao tác tại trạm ' + esc(it.cao.StNo) + '.'
        + '</span></div>';
    }).join('');
  }

  function renderRepeat(d) {
    const el = $('[data-q-repeat]');
    const rows = d.repeat || [];
    if (!rows.length) {
      el.innerHTML = '<div class="q-empty q-empty-inline"><div class="q-circ"><span class="q-ms">check_circle</span></div>'
        + '<h3>Không có lỗi lặp</h3><p>Không công đoạn nào có sản phẩm bị loại từ 2 lần trở lên trong phạm vi đang xem. Tốt!</p></div>';
      return;
    }
    el.innerHTML = '<table class="q-tbl"><thead><tr><th>Công đoạn</th><th>Kế hoạch</th>'
      + '<th class="q-num">SP bị lặp</th><th class="q-num">Số lần loại</th><th class="q-num">Lặp nhiều nhất</th></tr></thead><tbody>'
      + rows.map(function (r) {
        return '<tr><td class="q-first"><b class="q-mono">#' + esc(r.SeqNo) + '</b> ' + esc(trunc(r.SeqName, 46)) + '</td>'
          + '<td class="q-mono">' + esc(r.MONo) + '</td>'
          + '<td class="q-num">' + vnInt(r.sp_lap) + '</td>'
          + '<td class="q-num">' + vnInt(r.so_lan) + '</td>'
          + '<td class="q-last q-num">' + vnInt(r.max_lan) + '</td></tr>';
      }).join('') + '</tbody></table>';
  }

  /* ---------- Tab Công nhân & QC ---------- */
  function person(id, name) {
    return '<span class="q-person"><b>' + esc(name || '—') + '</b><span class="q-cellsub q-mono">' + esc(id) + '</span></span>';
  }
  function rateCell(v, max) {
    const w = v == null || !max ? 0 : Math.min(100, v / max * 100);
    return '<div class="q-ratecell"><div class="q-inbar"><i style="width:' + w.toFixed(0) + '%"></i></div><span class="q-mono">' + vnPct(v) + '</span></div>';
  }

  function renderWorkers(d) {
    const rows = (d.workers || []).slice(0, 20);
    const el = $('[data-q-workers]');
    if (!rows.length) { el.innerHTML = '<tr><td colspan="6">' + emptyInline('person_off', 'Không có dữ liệu', 'Chưa có lỗi nào được quy cho công nhân trong phạm vi này.') + '</td></tr>'; return; }
    const max = Math.max.apply(null, rows.map(function (r) { return r.ti_le || 0; }).concat([0.01]));
    el.innerHTML = rows.map(function (r) {
      const cds = r.cong_doan.map(function (c) {
        return '<span><b class="q-mono">#' + esc(c.SeqNo) + '</b> ' + esc(trunc(c.SeqName, 34)) + ' <span class="q-cellsub" style="display:inline">· ' + vnInt(c.sp_loi) + ' SP</span></span>';
      }).join('');
      const where = (r.LineNo.length ? 'Tổ ' + r.LineNo.join(', ') : '') + (r.tram.length ? ' · Trạm ' + r.tram.join(', ') : '');
      return '<tr>'
        + '<td class="q-first">' + person(r.EmpID, r.EmpName) + '</td>'
        + '<td class="q-mono">' + esc(where) + '</td>'
        + '<td><div class="q-cdlist">' + cds + '</div></td>'
        + '<td class="q-num">' + vnInt(r.sp_loi) + '</td>'
        + '<td class="q-num">' + vnInt(r.sp_lam) + '</td>'
        + '<td class="q-last">' + rateCell(r.ti_le, max) + '</td></tr>';
    }).join('');
  }

  function renderQcStaff(d) {
    const rows = d.qc_staff || [];
    const el = $('[data-q-qcstaff]');
    if (!rows.length) { el.innerHTML = '<tr><td colspan="5">' + emptyInline('person_off', 'Không có dữ liệu', 'Chưa có QC nào bấm loại trong phạm vi này.') + '</td></tr>'; return; }
    const max = Math.max.apply(null, rows.map(function (r) { return r.ti_le || 0; }).concat([0.01]));
    el.innerHTML = rows.map(function (r) {
      const tram = r.tram.map(function (t) {
        return 'St ' + t.StNo + (t.StRole === 13 ? ' · trạm chốt' : ' · giữa chuyền');
      }).join('<br>');
      return '<tr>'
        + '<td class="q-first">' + person(r.EmpID, r.EmpName) + '</td>'
        + '<td class="q-mono">' + tram + '</td>'
        + '<td class="q-num">' + vnInt(r.sp_loi) + '</td>'
        + '<td class="q-num">' + vnInt(r.sp_kiem) + '</td>'
        + '<td class="q-last">' + rateCell(r.ti_le, max) + '</td></tr>';
    }).join('');
  }

  /* ---------- Tab Thời gian & tồn ---------- */
  function simpleBar(name, labels, vals, color, tipFn) {
    destroy(name);
    const cv = canvas(name); if (!cv || typeof Chart === 'undefined') return;
    charts[name] = new Chart(cv.getContext('2d'), {
      type: 'bar',
      data: { labels: labels, datasets: [{ data: vals, backgroundColor: color, borderRadius: 4, borderSkipped: false, maxBarThickness: 46 }] },
      options: Object.assign(baseOptions(function () {}), {
        onHover: null,
        scales: { x: BASE_SCALE_X, y: Object.assign({}, BASE_SCALE_Y, { ticks: Object.assign({}, BASE_SCALE_Y.ticks, { precision: 0 }) }) },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: '#fff', titleColor: C.navy, bodyColor: C.ink2, borderColor: C.lower, borderWidth: 1, padding: 10, displayColors: false,
            callbacks: { label: function (ctx) { return tipFn(ctx.dataIndex); } }
          }
        }
      })
    });
  }

  function renderSlots(d) {
    const sl = d.slots || [];
    simpleBar('slots', sl.map(function (s) { return s.label; }), sl.map(function (s) { return s.sp_loi; }), C.errSoft,
      function (i) { const s = sl[i]; return ['SP lỗi: ' + vnInt(s.sp_loi), 'SP đạt: ' + vnInt(s.dat), 'Tỉ lệ: ' + vnPct(s.ti_le)]; });
    const maxRate = Math.max.apply(null, sl.map(function (s) { return s.ti_le || 0; }));
    $('[data-q-slotrates]').innerHTML = sl.map(function (s) {
      const hi = maxRate > 0 && s.ti_le === maxRate ? ' class="q-max"' : '';
      return '<div' + hi + '><span>' + esc(s.label) + '</span><b>' + vnPct(s.ti_le) + '</b></div>';
    }).join('');
  }

  function renderRepair(d) {
    const h = d.repair_hist || [];
    simpleBar('repair', h.map(function (b) { return b.label; }), h.map(function (b) { return b.sp; }), C.sec,
      function (i) { return vnInt(h[i].sp) + ' SP'; });
  }

  function ageTxt(hours) {
    if (hours == null) return '—';
    if (hours < 48) return vnDec(hours, 1) + ' giờ';
    return vnDec(hours / 24, 0) + ' ngày';
  }
  function dtTxt(iso) {
    if (!iso) return '—';
    const p = String(iso).split('T');
    return dmy(p[0]) + ' ' + (p[1] || '').slice(0, 5);
  }

  function renderPending(d) {
    const rows = d.pending || [];
    const total = d.pending_total != null ? d.pending_total : rows.length;
    $('[data-q-pending-count]').textContent = vnInt(total) + ' SP' + (total > rows.length ? ' · hiện ' + vnInt(rows.length) : '');
    const el = $('[data-q-pending]');
    if (!rows.length) {
      el.innerHTML = emptyInline('task_alt', 'Không còn SP chưa tái chế', 'Mọi SP bị loại trong kỳ đã được sửa và quét đạt lại.');
      return;
    }
    el.innerHTML = '<table class="q-tbl"><thead><tr>'
      + '<th>Kế hoạch</th><th>Màu · Cỡ</th><th>Công đoạn lỗi</th><th>Trạm · Công nhân</th><th>QC phát hiện</th>'
      + '<th>Phát hiện lúc</th><th class="q-num">Lần loại</th><th class="q-num">Đang chờ</th></tr></thead><tbody>'
      + rows.map(function (r) {
        const old = r.gio_ket != null && r.gio_ket >= 24;
        return '<tr' + (old ? ' class="q-hot"' : '') + '>'
          + '<td class="q-first"><b class="q-mono">' + esc(r.MONo) + '</b><span class="q-cellsub">Tổ ' + esc(r.LineNo) + '</span></td>'
          + '<td>' + esc((r.ColorNo || '—') + ' · ' + (r.SizeNo || '—')) + '</td>'
          + '<td><b class="q-mono">#' + esc(r.SeqNo) + '</b> ' + esc(trunc(r.SeqName, 34)) + '</td>'
          + '<td><span class="q-mono">Trạm ' + esc(r.StNo) + '</span><span class="q-cellsub">' + esc((r.EmpName || '—') + ' · ' + (r.EmpID || '')) + '</span></td>'
          + '<td><span class="q-mono">St ' + esc(r.StNo_QC) + '</span><span class="q-cellsub">' + esc(r.EmpName_QC || '—') + '</span></td>'
          + '<td class="q-mono">' + esc(dtTxt(r.phat_hien)) + '</td>'
          + '<td class="q-num">' + vnInt(r.so_lan) + '</td>'
          + '<td class="q-last q-num"><span class="q-age' + (old ? ' q-old' : '') + '">' + esc(ageTxt(r.gio_ket)) + '</span></td></tr>';
      }).join('') + '</tbody></table>';
  }

  function emptyInline(icon, title, msg) {
    return '<div class="q-empty q-empty-inline"><div class="q-circ"><span class="q-ms">' + icon + '</span></div>'
      + '<h3>' + esc(title) + '</h3><p>' + esc(msg) + '</p></div>';
  }

  function baseOptions(onClickIndex) {
    return {
      responsive: true, maintainAspectRatio: false,
      animation: { duration: 350 },
      onHover: function (e, els) { e.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
      onClick: function (e, els) { if (els && els.length) onClickIndex(els[0].index); }
    };
  }

  /* =======================================================
     ĐIỀU KHIỂN BỘ LỌC / TAB
     ======================================================= */
  function buildFilterUI(f) {
    curFilters = f;
    // Tổ
    const sel = $('[data-q-line]');
    sel.innerHTML = '<option value="all">Tất cả tổ</option>'
      + f.lines.map(function (l) { return '<option value="' + esc(l) + '">Tổ ' + esc(l) + '</option>'; }).join('');
    sel.value = selLine;
    sel.addEventListener('change', function () { selLine = sel.value; selPlan = 'all'; buildPlanCombo(); });
    // Ngày
    const from = $('[data-q-from]'), to = $('[data-q-to]');
    if (f.min_date) { from.min = f.min_date; to.min = f.min_date; }
    const url = new URLSearchParams(location.search);
    // Mặc định chỉ hôm nay → tải nhanh; muốn xem dài hơn thì chọn nhanh / đổi ngày.
    const toDef = url.get('to') || todayISO();
    to.value = toDef;
    from.value = url.get('from') || toDef;
    if (url.get('line_no')) { selLine = url.get('line_no'); sel.value = selLine; }
    if (url.get('mono')) selPlan = url.get('mono');
    // Kế hoạch (combo)
    buildPlanCombo();
    wireCombo();
    // Chọn nhanh khoảng ngày (mốc = hôm nay)
    const anchor = todayISO();
    $all('[data-q-preset]').forEach(function (b) {
      b.addEventListener('click', function () {
        const r = presetRange(b.getAttribute('data-q-preset'), anchor);
        from.value = r[0]; to.value = r[1];
        markPreset(); apply();
      });
    });
    from.addEventListener('change', markPreset);
    to.addEventListener('change', markPreset);
    markPreset();
    // Nút Xem / Thử lại
    $all('[data-q-apply]').forEach(function (b) { b.addEventListener('click', apply); });
    // Tab
    $all('.q-seg [data-q-tab]').forEach(function (b) { b.addEventListener('click', function () { showTab(b.getAttribute('data-q-tab')); }); });
    // Toggle Pareto
    $all('[data-q-pmode]').forEach(function (b) {
      b.addEventListener('click', function () {
        curPMode = b.getAttribute('data-q-pmode');
        $all('[data-q-pmode]').forEach(function (x) { x.classList.toggle('q-on', x === b); });
        if (curData) renderPareto(curData);
      });
    });
    // Drill-down qua click dòng bảng
    root.addEventListener('click', function (e) {
      const tr = e.target.closest ? e.target.closest('[data-q-mono]') : null;
      if (tr && root.contains(tr)) onDrillPlan(tr.getAttribute('data-q-mono'));
    });
  }

  function presetRange(kind, anchor) {
    if (kind === 'today') return [anchor, anchor];
    if (kind === 'yesterday') { const y = isoAdd(anchor, -1); return [y, y]; }
    if (kind === 'month') return [anchor.slice(0, 8) + '01', anchor];
    if (kind === 'prev') {
      const first = anchor.slice(0, 8) + '01';
      const lastPrev = isoAdd(first, -1);
      return [lastPrev.slice(0, 8) + '01', lastPrev];
    }
    return [isoAdd(anchor, -(parseInt(kind, 10) - 1)), anchor];
  }

  function markPreset() {
    const anchor = todayISO();
    const f = $('[data-q-from]').value, t = $('[data-q-to]').value;
    $all('[data-q-preset]').forEach(function (b) {
      const r = presetRange(b.getAttribute('data-q-preset'), anchor);
      b.classList.toggle('q-on', r[0] === f && r[1] === t);
    });
  }

  function planList() {
    const all = (curFilters && curFilters.plans) || [];
    return selLine === 'all' ? all : all.filter(function (p) { return String(p.LineNo) === String(selLine); });
  }

  function buildPlanCombo(filterText) {
    const ul = $('[data-q-combo-list]');
    const items = planList();
    const ft = (filterText || '').toLowerCase();
    const matched = items.filter(function (p) {
      return !ft || (p.MONo + ' ' + p.StyleNo + ' ' + p.SoDonHang).toLowerCase().indexOf(ft) >= 0;
    });
    let html = '<li data-q-plan-val="all"' + (selPlan === 'all' ? ' class="q-on"' : '') + ' role="option">Tất cả kế hoạch</li>';
    html += matched.map(function (p) {
      return '<li data-q-plan-val="' + esc(p.MONo) + '"' + (selPlan === p.MONo ? ' class="q-on"' : '') + ' role="option">'
        + esc(p.MONo) + '<span class="q-sub">' + esc('Mã ' + p.StyleNo + ' · Tổ ' + p.LineNo) + '</span></li>';
    }).join('');
    if (!matched.length && ft) html += '<li class="q-combo-empty">Không tìm thấy kế hoạch</li>';
    ul.innerHTML = html;
    updateComboLabel();
  }

  function updateComboLabel() {
    const lbl = $('[data-q-combo-label]');
    if (selPlan === 'all') { lbl.textContent = 'Tất cả kế hoạch'; return; }
    lbl.textContent = selPlan;
  }

  function wireCombo() {
    const combo = $('[data-q-combo]');
    const btn = $('[data-q-combo-btn]');
    const pop = $('[data-q-combo-pop]');
    const search = $('[data-q-combo-search]');
    const list = $('[data-q-combo-list]');
    function open() { pop.hidden = false; btn.setAttribute('aria-expanded', 'true'); search.value = ''; buildPlanCombo(); search.focus(); }
    function close() { pop.hidden = true; btn.setAttribute('aria-expanded', 'false'); }
    btn.addEventListener('click', function () { pop.hidden ? open() : close(); });
    search.addEventListener('input', function () { buildPlanCombo(search.value); });
    list.addEventListener('click', function (e) {
      const li = e.target.closest('[data-q-plan-val]'); if (!li) return;
      selPlan = li.getAttribute('data-q-plan-val');
      updateComboLabel(); close();
    });
    document.addEventListener('click', function (e) { if (!combo.contains(e.target)) close(); });
  }

  function currentParams() {
    return {
      from: ($('[data-q-from]') || {}).value || null,
      to: ($('[data-q-to]') || {}).value || null,
      line_no: selLine === 'all' ? null : selLine,
      mono: selPlan === 'all' ? null : selPlan
    };
  }

  function showError(err) {
    const p = $('[data-q-state="error"] p');
    if (p && err && err.message) p.textContent = err.message;
    setState('error');
  }

  async function apply() {
    try {
      setState('loading');
      const data = await loadData(currentParams());
      if (!data || !data.kpi || (data.trend && data.trend.length === 0 && data.by_mo && data.by_mo.length === 0)) {
        curData = data;
        if (data && data.range) renderChips(data);
        setState('empty'); return;
      }
      render(data);
      setState('data');
      showTab(curTab);
    } catch (err) {
      showError(err);
    }
  }

  /* =======================================================
     KHỞI TẠO
     ======================================================= */
  async function init() {
    root = document.querySelector('.quality-page');
    // Một font cho mọi chữ trong biểu đồ (legend, trục, tooltip) — Inter có đủ dấu tiếng Việt.
    if (typeof Chart !== 'undefined') Chart.defaults.font.family = 'Inter, system-ui, sans-serif';
    if (!root) return;
    // Filter bar sticky ngay dưới header admin (header cao ~69px, không cố định 64px).
    const hdr = document.querySelector('.admin-header');
    if (hdr && hdr.offsetHeight) root.style.setProperty('--q-sticky-top', hdr.offsetHeight + 'px');
    try {
      setState('loading');
      buildFilterUI(await loadFilters());
    } catch (err) {
      showError(err);
      return;
    }
    await apply();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
