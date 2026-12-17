/* RunCoach v5 Frontend Interactions — TrainAsONE-Style Interactive Calendar & Zero-Reload Day View */
(function () {
  // 0. Shared Toast Helper
  let toastTimer = null;
  function showToast(msg, isError) {
    const toast = document.getElementById('toast');
    if (!toast) return;
    toast.textContent = String(msg || '');
    toast.classList.toggle('is-error', Boolean(isError));
    toast.classList.add('show');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toast.classList.remove('show');
    }, isError ? 3600 : 2500);
  }
  window.showToast = showToast;

  function getCurrentAthleteId() {
    const el =
      document.querySelector('[data-athlete-id]') ||
      document.querySelector('input[name="athlete_id"]');
    if (!el) return '';
    return (el.dataset && el.dataset.athleteId) || el.value || '';
  }

  let notifMarkedRead = false;
  async function markNotificationsRead() {
    if (notifMarkedRead) return;
    const aid = getCurrentAthleteId();
    if (!aid) return;
    notifMarkedRead = true;
    try {
      const resp = await fetch('/api/notifications/read', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ athlete_id: aid }),
      });
      if (!resp.ok) {
        notifMarkedRead = false;
        return;
      }
      const badge = document.getElementById('notif-badge');
      if (badge) badge.style.display = 'none';
      document.querySelectorAll('.notif-badge-dot, .notif-dot').forEach((b) => {
        b.style.display = 'none';
      });
      document.querySelectorAll('.notif-item.unread').forEach((item) => {
        item.classList.remove('unread');
      });
    } catch (e) {
      notifMarkedRead = false;
    }
  }

  // 1. Theme (Light default, authentic TAO Charcoal Dark mode)
  const root = document.documentElement;
  const savedTheme = localStorage.getItem('rc_theme');
  if (savedTheme === 'dark' || savedTheme === 'light') {
    root.setAttribute('data-theme', savedTheme);
  }
  function syncThemeBtns() {
    const isDark = root.getAttribute('data-theme') === 'dark';
    document.querySelectorAll('[data-theme-label]').forEach((el) => {
      el.textContent = isDark ? 'Licht' : 'Donker';
    });
  }
  document.querySelectorAll('[data-toggle-theme]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      root.setAttribute('data-theme', next);
      localStorage.setItem('rc_theme', next);
      syncThemeBtns();
    });
  });
  syncThemeBtns();

  // 2. Navigation (Desktop Top Nav + Mobile Bottom Nav)
  const navTriggers = document.querySelectorAll('[data-view-target]');
  const views = document.querySelectorAll('.view');
  const titleEl = document.getElementById('page-title');

  const VIEW_TITLES = {
    plan: 'Dashboard',
    schedule: 'Kalender & Planning',
    analytics: 'Grafieken & Analyse',
    recovery: 'Geschiedenis & Check-in',
    notifications: 'Coach & Meldingen',
    settings: 'Instellingen',
  };

  function activateView(name, pushHash) {
    if (!document.getElementById('view-' + name)) return;
    navTriggers.forEach((el) => {
      el.classList.toggle('active', el.dataset.viewTarget === name);
    });
    views.forEach((v) => {
      v.classList.toggle('active', v.id === 'view-' + name);
    });
    if (VIEW_TITLES[name] && titleEl) {
      titleEl.textContent = VIEW_TITLES[name];
    }
    if (pushHash) {
      try { history.replaceState(null, '', '#view-' + name); } catch (e) {}
    }
    if (name === 'notifications') {
      markNotificationsRead();
    }
    window.scrollTo({ top: 0, behavior: 'instant' });
  }

  navTriggers.forEach((btn) => {
    btn.addEventListener('click', () => activateView(btn.dataset.viewTarget, true));
  });
  if (location.hash && location.hash.startsWith('#view-')) {
    activateView(location.hash.replace('#view-', ''), false);
  } else {
    const activeNotifView = document.getElementById('view-notifications');
    if (activeNotifView && activeNotifView.classList.contains('active')) {
      markNotificationsRead();
    }
  }

  // 2b. Global Loading State on Mutating POST Forms (prevents mobile double-clicks)
  document.addEventListener('submit', (ev) => {
    const form = ev.target;
    if (!form || form.tagName !== 'FORM') return;
    if ((form.getAttribute('method') || '').toLowerCase() !== 'post') return;
    if (form.id === 'chat-form' || form.dataset.noLoading === '1') return;
    if (form.dataset.submitting === '1') {
      ev.preventDefault();
      return;
    }
    form.dataset.submitting = '1';
    const btn = ev.submitter || form.querySelector('button[type="submit"], button:not([type])');
    if (btn && btn.tagName === 'BUTTON') {
      setTimeout(() => {
        btn.disabled = true;
        btn.classList.add('is-loading');
        const isIconOnly =
          btn.classList.contains('sq') ||
          btn.classList.contains('m-center-fab') ||
          btn.classList.contains('btn-icon');
        if (!isIconOnly) {
          if (!btn.dataset.origHtml) btn.dataset.origHtml = btn.innerHTML;
          btn.innerHTML = '<span class="rc-spinner" aria-hidden="true"></span> Bezig...';
        }
      }, 0);
    }
  });

  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-submitting="1"]').forEach((form) => {
      delete form.dataset.submitting;
      form.querySelectorAll('button.is-loading').forEach((btn) => {
        btn.disabled = false;
        btn.classList.remove('is-loading');
        if (btn.dataset.origHtml) {
          btn.innerHTML = btn.dataset.origHtml;
          delete btn.dataset.origHtml;
        }
      });
    });
  });

  // 3. Slide-Over Workout Detail Sheet (from Overview 3-week calendar, keyboard-accessible)
  const backdrop = document.getElementById('sheet-backdrop');
  const sheet = document.getElementById('workout-sheet');
  const sheetTitle = document.getElementById('sheet-title');
  const sheetBody = document.getElementById('sheet-body');

  function closeSheet() {
    if (backdrop) backdrop.classList.remove('open');
    if (sheet) sheet.classList.remove('open');
    document.body.style.overflow = '';
  }

  window.openWorkoutSheet = function (tplId, title) {
    const tpl = document.getElementById(tplId);
    if (!tpl || !sheet || !sheetBody) return;
    if (sheetTitle) sheetTitle.textContent = title || 'Dag-instellingen';
    sheetBody.innerHTML = tpl.innerHTML;
    const activeView = document.querySelector('.view.active');
    const curTab = activeView ? activeView.id.replace('view-', '') : 'plan';
    sheetBody.querySelectorAll('input[data-sync-tab]').forEach((inp) => {
      inp.value = curTab;
    });
    if (backdrop) backdrop.classList.add('open');
    sheet.classList.add('open');
    document.body.style.overflow = 'hidden';
  };

  if (backdrop) backdrop.addEventListener('click', closeSheet);
  document.querySelectorAll('[data-close-sheet]').forEach((b) => {
    b.addEventListener('click', closeSheet);
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeSheet();
  });

  document.querySelectorAll('[data-open-sheet]').forEach((el) => {
    const openIt = () => {
      window.openWorkoutSheet(el.dataset.openSheet, el.dataset.sheetTitle || 'Dag-instellingen');
    };
    el.addEventListener('click', openIt);
    el.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        openIt();
      }
    });
  });

  // 4. Authentic TrainAsONE Calendar Strip with Unlimited Backward History + Live Inline Day View
  const calWidget = document.getElementById('tao-calendar-widget');
  if (calWidget) {
    const aid = calWidget.dataset.athleteId || '';
    const todayIso = calWidget.dataset.today || '';
    const currentWeekIso = calWidget.dataset.currentWeek || '';
    const minWeekIso = calWidget.dataset.minWeek || '2013-01-07';
    const maxEndIso = calWidget.dataset.maxEnd || '';

    const weeksWrap = document.getElementById('tcal-weeks-wrap');
    const stageWrap = document.getElementById('tao-day-stage');
    const titleNode = document.getElementById('tcal-month-title');
    const prevBtn = document.getElementById('tcal-prev');
    const nextBtn = document.getElementById('tcal-next');
    const todayBtn = document.getElementById('tcal-today-btn');
    const modeBtn = document.getElementById('tcal-mode-toggle');

    const MODES = ['2weeks', 'all', 'week'];
    const MODE_SPANS = { '2weeks': 2, 'all': 3, 'week': 1 };
    const MODE_LABELS = { '2weeks': '2 Weken', 'all': '3 Weken', 'week': '1 Week' };

    let mode = calWidget.getAttribute('data-mode') || '2weeks';
    let windowStartIso = calWidget.dataset.windowStart || currentWeekIso;
    let selectedIso = todayIso;
    let fetchSeq = 0;
    const windowCache = new Map();

    function parseIso(s) {
      const p = s.split('-').map(Number);
      return new Date(Date.UTC(p[0], p[1] - 1, p[2]));
    }
    function formatIso(dt) {
      const y = dt.getUTCFullYear();
      const m = String(dt.getUTCMonth() + 1).padStart(2, '0');
      const d = String(dt.getUTCDate()).padStart(2, '0');
      return y + '-' + m + '-' + d;
    }
    function addDays(iso, delta) {
      const dt = parseIso(iso);
      dt.setUTCDate(dt.getUTCDate() + delta);
      return formatIso(dt);
    }
    function mondayOf(iso) {
      const dt = parseIso(iso);
      const dow = (dt.getUTCDay() + 6) % 7; // Mon=0..Sun=6
      dt.setUTCDate(dt.getUTCDate() - dow);
      return formatIso(dt);
    }
    function maxStartFor(span) {
      if (!maxEndIso) return currentWeekIso;
      const start = addDays(maxEndIso, -(span * 7 - 1));
      return mondayOf(start);
    }

    function updateNavUI() {
      const span = MODE_SPANS[mode] || 2;
      const maxStart = maxStartFor(span);
      const winEnd = addDays(windowStartIso, span * 7 - 1);
      const containsToday = todayIso >= windowStartIso && todayIso <= winEnd;

      if (prevBtn) prevBtn.disabled = windowStartIso <= minWeekIso;
      if (nextBtn) nextBtn.disabled = windowStartIso >= maxStart;
      if (modeBtn) modeBtn.textContent = MODE_LABELS[mode] || '2 Weken';
      if (todayBtn) {
        todayBtn.style.display = (!containsToday || selectedIso !== todayIso) ? 'inline-flex' : 'none';
      }
      calWidget.setAttribute('data-mode', mode);
      calWidget.dataset.windowStart = windowStartIso;
    }

    function selectDateInDom(iso) {
      if (!weeksWrap || !stageWrap) return false;
      const hitTile = weeksWrap.querySelector('[data-tcal-date="' + iso + '"]');
      if (!hitTile) return false;
      selectedIso = iso;
      weeksWrap.querySelectorAll('[data-tcal-date]').forEach((t) => {
        t.classList.toggle('selected', t.dataset.tcalDate === iso);
      });
      stageWrap.querySelectorAll('[data-day-panel]').forEach((p) => {
        p.classList.toggle('active', p.dataset.dayPanel === iso);
      });
      updateNavUI();
      return true;
    }

    function bindCalendarDom() {
      if (!weeksWrap || !stageWrap) return;
      weeksWrap.querySelectorAll('[data-tcal-date]').forEach((t) => {
        t.addEventListener('click', () => selectDateInDom(t.dataset.tcalDate));
      });
      // Remember edited date ONLY right before submitting a per-day override form
      stageWrap.querySelectorAll('form[action="/actions/day_quick_edit"]').forEach((frm) => {
        frm.addEventListener('submit', () => {
          const inp = frm.querySelector('input[name="target_date"]');
          if (inp && inp.value) {
            try { sessionStorage.setItem('rc_edited_date', inp.value); } catch (e) {}
          }
        });
      });
    }

    // Seed initial SSR window into cache so snapping back to today is 0ms instant
    if (weeksWrap && stageWrap && titleNode) {
      windowCache.set(windowStartIso + '|' + (MODE_SPANS[mode] || 2), {
        title: titleNode.textContent || '',
        window_start: windowStartIso,
        num_weeks: MODE_SPANS[mode] || 2,
        selected_date: todayIso,
        weeks_html: weeksWrap.innerHTML,
        panels_html: stageWrap.innerHTML,
      });
    }

    function applyPayload(data, desiredSel) {
      windowStartIso = data.window_start;
      if (titleNode) titleNode.textContent = data.title || '';
      if (weeksWrap) weeksWrap.innerHTML = data.weeks_html || '';
      if (stageWrap) stageWrap.innerHTML = data.panels_html || '';
      bindCalendarDom();
      const targetSel = (desiredSel && weeksWrap.querySelector('[data-tcal-date="' + desiredSel + '"]'))
        ? desiredSel
        : (data.selected_date || windowStartIso);
      selectDateInDom(targetSel);
      updateNavUI();
    }

    async function loadWindow(targetStartIso, span, desiredSel) {
      const maxStart = maxStartFor(span);
      let clamped = mondayOf(targetStartIso);
      if (clamped < minWeekIso) clamped = minWeekIso;
      if (clamped > maxStart) clamped = maxStart;

      const cacheKey = clamped + '|' + span;
      if (windowCache.has(cacheKey)) {
        applyPayload(windowCache.get(cacheKey), desiredSel);
        return;
      }

      const seq = ++fetchSeq;
      if (weeksWrap) weeksWrap.classList.add('is-loading');
      try {
        const qs = new URLSearchParams({
          start: clamped,
          weeks: String(span),
        });
        if (desiredSel) qs.set('selected', desiredSel);
        const resp = await fetch('/api/athletes/' + encodeURIComponent(aid) + '/calendar?' + qs.toString(), {
          credentials: 'same-origin',
          headers: { 'Accept': 'application/json' },
        });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        if (seq !== fetchSeq) return;
        windowCache.set(cacheKey, data);
        applyPayload(data, desiredSel);
      } catch (err) {
        console.error('Calendar load error:', err);
        showToast('Kon kalender niet laden. Probeer het opnieuw.', true);
      } finally {
        if (seq === fetchSeq && weeksWrap) weeksWrap.classList.remove('is-loading');
      }
    }

    if (prevBtn) {
      prevBtn.addEventListener('click', () => {
        const span = MODE_SPANS[mode] || 2;
        let nextStart = addDays(windowStartIso, -(span * 7));
        // If stepping back crosses today's week (e.g. from clamped future window), snap cleanly to current week first
        if (windowStartIso > currentWeekIso && nextStart < currentWeekIso) {
          nextStart = currentWeekIso;
        }
        loadWindow(nextStart, span, null);
      });
    }

    if (nextBtn) {
      nextBtn.addEventListener('click', () => {
        const span = MODE_SPANS[mode] || 2;
        let nextStart = addDays(windowStartIso, span * 7);
        // If stepping forward from past crosses today's week, land cleanly on current week
        if (windowStartIso < currentWeekIso && nextStart > currentWeekIso) {
          nextStart = currentWeekIso;
        }
        loadWindow(nextStart, span, null);
      });
    }

    if (todayBtn) {
      todayBtn.addEventListener('click', () => {
        const span = MODE_SPANS[mode] || 2;
        loadWindow(currentWeekIso, span, todayIso);
      });
    }

    if (modeBtn) {
      modeBtn.addEventListener('click', () => {
        mode = MODES[(MODES.indexOf(mode) + 1) % MODES.length];
        const span = MODE_SPANS[mode] || 2;
        // Anchor around currently selected date's week if possible, else current windowStart
        const anchor = (selectedIso && selectedIso >= windowStartIso) ? mondayOf(selectedIso) : windowStartIso;
        const targetStart = (anchor === currentWeekIso || (todayIso >= windowStartIso && todayIso <= addDays(windowStartIso, 20)))
          ? currentWeekIso
          : windowStartIso;
        loadWindow(targetStart, span, selectedIso);
      });
    }

    bindCalendarDom();
    updateNavUI();

    // Only restore a non-today date if the user JUST submitted a per-day edit form
    try {
      const editedDate = sessionStorage.getItem('rc_edited_date');
      if (editedDate) {
        sessionStorage.removeItem('rc_edited_date');
        if (!selectDateInDom(editedDate)) {
          loadWindow(mondayOf(editedDate), MODE_SPANS[mode] || 2, editedDate);
        }
      }
    } catch (e) {}
  }

  // 4b. External sport panel toggle
  const extToggle = document.getElementById('ext-sport-enabled');
  const extFields = document.getElementById('ext-sport-fields');
  if (extToggle && extFields) {
    const syncExt = () => { extFields.style.display = extToggle.checked ? 'block' : 'none'; };
    extToggle.addEventListener('change', syncExt);
    syncExt();
  }

  // 5. Mon-Sun Availability Counter
  function updateAvailCounter() {
    const pref = document.querySelectorAll('.day-matrix input[value="preferred"]:checked').length;
    const open = document.querySelectorAll('.day-matrix input[value="available"]:checked').length;
    const el = document.getElementById('avail-counter');
    if (el) el.textContent = (pref + open) + ' open · ' + pref + ' voorkeur';
  }
  document.querySelectorAll('.day-matrix input[type="radio"]').forEach((r) => {
    r.addEventListener('change', updateAvailCounter);
  });

  // 6. Interactive Fitness Chart (Docked Readout + Smooth Touch/Mouse/Keyboard Scrub)
  const chartWrap = document.getElementById('fitness-chart-wrap');
  const chartPlot = document.getElementById('chart-plot');
  const readout = document.getElementById('chart-readout');
  const crDate = document.getElementById('cr-date');
  const crTags = document.getElementById('cr-tags');
  const crReset = document.getElementById('cr-reset');
  const crCtl = document.getElementById('cr-ctl');
  const crAtl = document.getElementById('cr-atl');
  const crTsb = document.getElementById('cr-tsb');
  const crosshair = document.getElementById('chart-crosshair');
  const dotCtl = document.getElementById('chart-dot-ctl');
  const dotAtl = document.getElementById('chart-dot-atl');
  if (chartWrap && chartPlot && readout && crDate && crCtl && crAtl && crTsb) {
    let pts = [];
    try {
      pts = JSON.parse(chartWrap.dataset.series || '[]');
    } catch (e) {
      pts = [];
    }
    const todayIdx = Math.max(0, Math.min(pts.length - 1, parseInt(chartWrap.dataset.todayIdx || '0', 10) || 0));
    let curIdx = todayIdx;

    function tsbClass(tsb) {
      if (tsb >= 5.0) return 'cr-tsb-pos';
      if (tsb < -20.0) return 'cr-tsb-neg';
      if (tsb < -10.0) return 'cr-tsb-warn';
      return '';
    }

    function addPill(text, cls) {
      const sp = document.createElement('span');
      sp.className = cls ? ('cr-pill ' + cls) : 'cr-pill';
      sp.textContent = text;
      crTags.appendChild(sp);
    }

    function renderIdx(idx, isScrubbing) {
      if (!pts.length) return;
      const clamped = Math.max(0, Math.min(pts.length - 1, idx));
      curIdx = clamped;
      const p = pts[clamped];
      const ctl = Number(p.ctl || 0);
      const atl = Number(p.atl || 0);
      const tsb = Number(p.tsb || 0);
      const load = Number(p.load || 0);
      const mm = Number(p.mm || 0);

      crDate.textContent = p.lbl || p.d || '';
      crCtl.textContent = ctl.toFixed(1);
      crAtl.textContent = atl.toFixed(1);
      crTsb.textContent = (tsb >= 0 ? '+' : '') + tsb.toFixed(1);
      crTsb.className = 'cr-val tnum' + (tsbClass(tsb) ? ' ' + tsbClass(tsb) : '');

      if (crTags) {
        crTags.textContent = '';
        if (p.fut) addPill('Prognose', 'cr-pill-brand');
        if (mm > 0) addPill('Voetbal ' + mm + 'm', 'cr-pill-teal');
        if (load > 0) addPill((p.fut ? 'Gepland ' : 'Belasting ') + load.toFixed(0), 'tnum');
      }

      const isToday = clamped === todayIdx;
      if (crReset) crReset.hidden = isToday;
      readout.classList.toggle('is-inspecting', !isToday);

      if (crosshair) {
        crosshair.style.left = p.x + '%';
        crosshair.classList.toggle('is-visible', !isToday);
      }
      if (dotCtl) {
        dotCtl.style.left = p.x + '%';
        dotCtl.style.top = p.cy + '%';
      }
      if (dotAtl) {
        dotAtl.style.left = p.x + '%';
        dotAtl.style.top = p.ay + '%';
      }

      chartPlot.setAttribute('aria-valuenow', String(clamped));
      chartPlot.setAttribute('aria-valuetext', p.lbl || p.d || '');
      chartPlot.classList.toggle('is-scrubbing', Boolean(isScrubbing));
    }

    function idxFromClientX(clientX) {
      if (pts.length <= 1) return 0;
      const r = chartPlot.getBoundingClientRect();
      if (!r.width) return todayIdx;
      const ratio = Math.max(0, Math.min(1, (clientX - r.left) / r.width));
      return Math.round(ratio * (pts.length - 1));
    }

    let touchStartX = 0;
    let touchStartY = 0;
    let touchMode = null;
    let preTouchIdx = todayIdx;

    chartPlot.addEventListener('touchstart', (ev) => {
      if (!ev.touches || !ev.touches.length) return;
      const t = ev.touches[0];
      touchStartX = t.clientX;
      touchStartY = t.clientY;
      touchMode = null;
      preTouchIdx = curIdx;
      renderIdx(idxFromClientX(t.clientX), true);
    }, { passive: true });

    chartPlot.addEventListener('touchmove', (ev) => {
      if (!ev.touches || !ev.touches.length) return;
      const t = ev.touches[0];
      const dx = Math.abs(t.clientX - touchStartX);
      const dy = Math.abs(t.clientY - touchStartY);
      if (!touchMode && (dx > 5 || dy > 5)) {
        touchMode = dx >= dy ? 'scrub' : 'scroll';
        if (touchMode === 'scroll') {
          renderIdx(preTouchIdx, false);
        }
      }
      if (touchMode === 'scrub') {
        ev.preventDefault();
        renderIdx(idxFromClientX(t.clientX), true);
      }
    }, { passive: false });

    function endTouch() {
      touchMode = null;
      chartPlot.classList.remove('is-scrubbing');
    }
    chartPlot.addEventListener('touchend', endTouch, { passive: true });
    chartPlot.addEventListener('touchcancel', endTouch, { passive: true });

    chartPlot.addEventListener('pointermove', (ev) => {
      if (ev.pointerType === 'mouse') {
        renderIdx(idxFromClientX(ev.clientX), true);
      }
    });
    chartPlot.addEventListener('pointerleave', (ev) => {
      if (ev.pointerType === 'mouse') {
        renderIdx(todayIdx, false);
      }
    });

    if (crReset) {
      crReset.addEventListener('click', () => {
        renderIdx(todayIdx, false);
      });
    }

    chartPlot.addEventListener('keydown', (ev) => {
      if (!pts.length) return;
      if (ev.key === 'ArrowLeft') {
        ev.preventDefault();
        renderIdx(curIdx - 1, false);
      } else if (ev.key === 'ArrowRight') {
        ev.preventDefault();
        renderIdx(curIdx + 1, false);
      } else if (ev.key === 'Home') {
        ev.preventDefault();
        renderIdx(0, false);
      } else if (ev.key === 'End') {
        ev.preventDefault();
        renderIdx(pts.length - 1, false);
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        renderIdx(todayIdx, false);
      }
    });
  }

  // 7. Copy to Clipboard + Fallback + Toast
  window.copyById = function (id, label) {
    const el = document.getElementById(id);
    if (!el) return;
    const text = el.textContent.trim();
    const okMsg = label || 'Gekopieerd naar klembord';

    function fallbackCopy() {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        const ok = document.execCommand('copy');
        document.body.removeChild(ta);
        if (ok) {
          showToast(okMsg);
        } else {
          showToast('Kopiëren mislukt — selecteer de tekst handmatig.', true);
        }
      } catch (e) {
        showToast('Kopiëren mislukt — selecteer de tekst handmatig.', true);
      }
    }

    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        () => showToast(okMsg),
        () => fallbackCopy()
      );
    } else {
      fallbackCopy();
    }
  };

  // 8. Quick Dashboard Prompts: 1-Tap Post-Run RPE + Voetbal Check-in + Dismiss
  document.querySelectorAll('[data-dismiss-card]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const card = document.getElementById(btn.dataset.dismissCard);
      if (card) card.remove();
    });
  });

  const rpeCard = document.getElementById('rpe-prompt-card');
  if (rpeCard) {
    let selectedTag = '';
    const tagBtns = rpeCard.querySelectorAll('[data-rpe-tag]');
    const rpeBtns = rpeCard.querySelectorAll('[data-rpe-val]');

    tagBtns.forEach((tbtn) => {
      tbtn.addEventListener('click', () => {
        const val = tbtn.dataset.rpeTag || '';
        if (selectedTag === val) {
          selectedTag = '';
          tbtn.classList.remove('is-selected');
          tbtn.setAttribute('aria-pressed', 'false');
        } else {
          selectedTag = val;
          tagBtns.forEach((b) => {
            const match = b === tbtn;
            b.classList.toggle('is-selected', match);
            b.setAttribute('aria-pressed', match ? 'true' : 'false');
          });
        }
      });
    });

    rpeBtns.forEach((btn) => {
      btn.addEventListener('click', async () => {
        const aid = rpeCard.dataset.athleteId || '';
        const actId = rpeCard.dataset.activityId || '';
        const rpe = parseInt(btn.dataset.rpeVal || '5', 10);
        rpeBtns.forEach((b) => { b.disabled = true; });
        try {
          const resp = await fetch('/api/activities/rpe', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              athlete_id: aid,
              activity_id: actId,
              rpe: rpe,
              tag: selectedTag,
            }),
          });
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          const tagNote = selectedTag ? ' (' + selectedTag + ')' : '';
          showToast('RPE ' + rpe + '/10' + tagNote + ' opgeslagen!');
          rpeCard.innerHTML = '<div class="qp-done">✅ Bedankt! RPE ' + rpe + '/10' + tagNote + ' is opgeslagen en meegenomen in je schema.</div>';
          setTimeout(() => { rpeCard.classList.add('is-fading'); }, 1400);
          setTimeout(() => { rpeCard.remove(); }, 1850);
        } catch (err) {
          rpeBtns.forEach((b) => { b.disabled = false; });
          showToast('Opslaan van RPE mislukt. Probeer opnieuw.', true);
        }
      });
    });
  }

  const matchCard = document.getElementById('match-checkin-card');
  if (matchCard) {
    const mBtns = matchCard.querySelectorAll('[data-match-min]');
    mBtns.forEach((btn) => {
      btn.addEventListener('click', async () => {
        const aid = matchCard.dataset.athleteId || '';
        const matchDate = matchCard.dataset.matchDate || '';
        const minutes = parseInt(btn.dataset.matchMin || '90', 10);
        const scale = parseFloat(btn.dataset.matchScale || '1.0');
        mBtns.forEach((b) => { b.disabled = true; });
        try {
          const resp = await fetch('/api/external-sport/checkin', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              athlete_id: aid,
              match_date: matchDate,
              minutes: minutes,
              intensity_scale: scale,
            }),
          });
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          const lbl = minutes === 0 ? 'Niet gespeeld (0m)' : minutes + 'm (' + scale.toFixed(1) + '×)';
          showToast('Voetbal check-in opgeslagen: ' + lbl);
          matchCard.innerHTML = '<div class="qp-done">⚽ Wedstrijd-belasting bijgewerkt (' + lbl + ') — je herstelschema is aangepast.</div>';
          setTimeout(() => { matchCard.classList.add('is-fading'); }, 1400);
          setTimeout(() => { matchCard.remove(); }, 1850);
        } catch (err) {
          mBtns.forEach((b) => { b.disabled = false; });
          showToast('Opslaan van wedstrijd check-in mislukt.', true);
        }
      });
    });
  }

  // 9. Interactive Race-Pace & Split-Calculator (Analytics tab)
  const calcEl = document.getElementById('race-pace-calculator');
  if (calcEl) {
    const vdot = parseFloat(calcEl.dataset.vdot || '40') || 40;
    const durability = parseFloat(calcEl.dataset.durability || '0.80') || 0.80;
    const predMap = {
      '5k': parseInt(calcEl.dataset.pred5k || '0', 10) || 0,
      '10k': parseInt(calcEl.dataset.pred10k || '0', 10) || 0,
      'half_marathon': parseInt(calcEl.dataset.predHm || '0', 10) || 0,
    };
    const DIST_KM = { '5k': 5.0, '10k': 10.0, 'half_marathon': 21.0975 };
    const TEMP_FACTOR = { '12': 1.0, '20': 1.018, '26': 1.055 };
    const TEMP_LABEL = {
      '12': 'Optimaal (12°C)',
      '20': '+1,8% warmte (20°C)',
      '26': '+5,5% hitte (26°C)',
    };

    const finishOut = document.getElementById('rc-calc-finish');
    const paceOut = document.getElementById('rc-calc-pace');
    const noteOut = document.getElementById('rc-calc-note');
    const splitsBody = document.getElementById('rc-calc-splits');
    const goalTypeInp = document.getElementById('rc-calc-goal-type');

    function solveVdotSec(distM, vdotVal, durIdx) {
      let lo = distM / 450.0;
      let hi = distM / 60.0;
      for (let i = 0; i < 40; i++) {
        const mid = (lo + hi) / 2.0;
        const v = distM / mid;
        const vo2 = -4.60 + 0.182258 * v + 0.000104 * v * v;
        const pct = 0.8 + 0.1894393 * Math.exp(-0.012778 * mid) + 0.2989558 * Math.exp(-0.1932605 * mid);
        if ((vo2 / pct) > vdotVal) {
          lo = mid;
        } else {
          hi = mid;
        }
      }
      let sec = ((lo + hi) / 2.0) * 60.0;
      const distKm = distM / 1000.0;
      if (durIdx < 0.85) {
        const pen = (0.85 - durIdx) * (distKm >= 20 ? 0.22 : distKm >= 10 ? 0.08 : 0.0);
        sec *= (1.0 + pen);
      }
      return Math.round(sec);
    }

    function fmtRaceTime(totalSec) {
      const s = Math.max(0, Math.round(totalSec));
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      const r = s % 60;
      if (h > 0) {
        return h + ':' + String(m).padStart(2, '0') + ':' + String(r).padStart(2, '0');
      }
      return m + ':' + String(r).padStart(2, '0');
    }

    function fmtPace(secPerKm) {
      const s = Math.max(0, Math.round(secPerKm));
      const m = Math.floor(s / 60);
      const r = s % 60;
      return m + ':' + String(r).padStart(2, '0') + '/km';
    }

    function renderRaceCalc() {
      const distInput = calcEl.querySelector('input[name="rc_calc_dist"]:checked');
      const stratInput = calcEl.querySelector('input[name="rc_calc_strat"]:checked');
      const tempInput = calcEl.querySelector('input[name="rc_calc_temp"]:checked');
      const distKey = distInput ? distInput.value : '10k';
      const stratKey = stratInput ? stratInput.value : 'even';
      const tempKey = tempInput ? tempInput.value : '12';

      const distKm = DIST_KM[distKey] || 10.0;
      const baseSec = predMap[distKey] > 0 ? predMap[distKey] : solveVdotSec(distKm * 1000.0, vdot, durability);
      const heatMult = TEMP_FACTOR[tempKey] || 1.0;
      const totalSec = Math.round(baseSec * heatMult);
      const avgPace = totalSec / distKm;

      if (finishOut) finishOut.textContent = fmtRaceTime(totalSec);
      if (paceOut) paceOut.textContent = fmtPace(avgPace);
      if (noteOut) {
        noteOut.textContent = (TEMP_LABEL[tempKey] || 'Optimaal') + (stratKey === 'negative' ? ' · Neg. split' : ' · Even');
      }
      if (goalTypeInp) goalTypeInp.value = distKey;

      if (!splitsBody) return;
      const checkpoints = distKey === '5k'
        ? [1, 2, 3, 4, 5]
        : (distKey === '10k' ? [1, 2, 3, 4, 5, 6, 7, 8, 9, 10] : [5, 10, 15, 20, 21.0975]);

      const halfKm = distKm / 2.0;
      let prevKm = 0;
      let cumSec = 0;
      const rowsHtml = [];

      checkpoints.forEach((cpKm) => {
        const segLen = cpKm - prevKm;
        let segSec;
        if (stratKey === 'negative') {
          // First half +1% slower, second half -1% faster (-2% negative split)
          const firstPart = Math.max(0, Math.min(cpKm, halfKm) - prevKm);
          const secondPart = Math.max(0, segLen - firstPart);
          segSec = firstPart * avgPace * 1.01 + secondPart * avgPace * 0.99;
        } else {
          segSec = segLen * avgPace;
        }
        cumSec += segSec;
        const segPace = segSec / segLen;
        const cpLabel = cpKm === 21.0975 ? 'Finish (21,1 km)' : (cpKm + ' km');
        rowsHtml.push(
          '<tr>' +
            '<td><strong>' + cpLabel + '</strong></td>' +
            '<td>' + fmtRaceTime(segSec) + '</td>' +
            '<td>' + fmtPace(segPace) + '</td>' +
            '<td><strong>' + fmtRaceTime(cumSec) + '</strong></td>' +
          '</tr>'
        );
        prevKm = cpKm;
      });
      splitsBody.innerHTML = rowsHtml.join('');
    }

    calcEl.querySelectorAll('input[type="radio"]').forEach((r) => {
      r.addEventListener('change', renderRaceCalc);
    });
    renderRaceCalc();
  }
})();

/* --- Meldingen & Coach Chat + Web Push (Android, desktop, iOS 16.4+ home-screen app) --- */
(function initNotificationsAndCoachChat() {
  const root = document.querySelector('.notif-layout');
  if (!root) return;
  const aid = root.dataset.athleteId || '';
  const vapidKey = root.dataset.vapidKey || '';

  const chatBox = document.getElementById('chat-messages');
  const chatForm = document.getElementById('chat-form');
  const chatInput = document.getElementById('chat-input');
  const chatSendBtn = document.getElementById('chat-send-btn');
  const chatClearBtn = document.getElementById('btn-chat-clear');
  const enablePushBtn = document.getElementById('btn-enable-push');
  const testPushBtn = document.getElementById('btn-test-push');
  const pushFeedback = document.getElementById('push-feedback');
  const pushStatusPill = document.getElementById('push-status-pill');

  function escHtml(s) {
    return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  }
  function fmtMsg(s) {
    return escHtml(s).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>').replace(/\n/g, '<br>');
  }
  function scrollChat() {
    if (chatBox) chatBox.scrollTop = chatBox.scrollHeight;
  }
  scrollChat();

  function appendBubble(role, text) {
    if (!chatBox) return null;
    const empty = chatBox.querySelector('.chat-empty');
    if (empty) empty.remove();
    const wrap = document.createElement('div');
    wrap.className = 'chat-msg ' + (role === 'user' ? 'user' : 'coach');
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    wrap.innerHTML = `<div class="chat-bubble">${fmtMsg(text)}</div><div class="chat-meta">${role === 'user' ? 'Jij' : 'RunCoach'} · ${hh}:${mm}</div>`;
    chatBox.appendChild(wrap);
    scrollChat();
    return wrap;
  }

  async function sendCoachMessage(text) {
    const clean = (text || '').trim();
    if (!clean) return;
    appendBubble('user', clean);
    if (chatInput) chatInput.value = '';
    if (chatSendBtn) chatSendBtn.disabled = true;
    const thinking = appendBubble('coach', '⏳ Coach denkt na...');
    try {
      const resp = await fetch('/api/coach/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ athlete_id: aid, message: clean }),
      });
      const data = await resp.json();
      if (thinking) {
        const b = thinking.querySelector('.chat-bubble');
        if (b) b.innerHTML = fmtMsg(data.reply || data.error || 'Geen antwoord ontvangen.');
      }
      scrollChat();
    } catch (err) {
      if (thinking) {
        const b = thinking.querySelector('.chat-bubble');
        if (b) b.textContent = 'Verbindingsfout bij het bereiken van de coach.';
      }
    } finally {
      if (chatSendBtn) chatSendBtn.disabled = false;
    }
  }

  if (chatForm) {
    chatForm.addEventListener('submit', (e) => {
      e.preventDefault();
      sendCoachMessage(chatInput ? chatInput.value : '');
    });
  }

  document.querySelectorAll('[data-chat-prompt]').forEach((btn) => {
    btn.addEventListener('click', () => sendCoachMessage(btn.dataset.chatPrompt || ''));
  });

  if (chatClearBtn) {
    chatClearBtn.addEventListener('click', async () => {
      try {
        const resp = await fetch('/api/coach/clear', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ athlete_id: aid }),
        });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        if (chatBox) {
          chatBox.innerHTML = '<div class="chat-empty"><div class="chat-empty-ic">🏃‍♂️</div><div class="chat-empty-title">Nieuw gesprek gestart</div><div class="chat-empty-sub">Stel je vraag of kies een snelle knop hieronder.</div></div>';
        }
        if (window.showToast) window.showToast('Chatgeschiedenis gewist.');
      } catch (err) {
        if (window.showToast) window.showToast('Kon chat niet wissen: ' + err.message, true);
      }
    });
  }

  function urlBase64ToUint8Array(base64String) {
    const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const rawData = window.atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) outputArray[i] = rawData.charCodeAt(i);
    return outputArray;
  }

  // --- Platform detection: push works on Android (Chrome/Firefox/Samsung/Edge), desktop browsers,
  // and on iOS 16.4+ only when the app is opened from the home screen.
  const ua = navigator.userAgent || '';
  const isIOS = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const isAndroid = /Android/i.test(ua);
  const isStandalone = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  // Android in-app browsers / WebViews (Gmail, WhatsApp, Signal, Facebook, ...) have no Push API
  const isAndroidWebView = isAndroid && (/; wv\)/.test(ua) || /FBAN|FBAV|Instagram|Line\//.test(ua));
  const platform = isIOS ? 'ios' : (isAndroid ? 'android' : 'desktop');
  document.querySelectorAll('[data-push-platform]').forEach((el) => {
    el.hidden = el.dataset.pushPlatform !== platform;
  });

  function unsupportedHint() {
    if (isIOS && !isStandalone) {
      return 'Op iPhone werken meldingen alleen vanuit de app op je beginscherm: Safari → Deel → Zet op beginscherm, open RunCoach daar en tik opnieuw.';
    }
    if (isIOS) return 'Deze iOS-versie ondersteunt geen webpush (iOS 16.4 of nieuwer nodig).';
    if (isAndroidWebView) {
      return 'Deze ingebouwde browser ondersteunt geen meldingen. Open RunCoach in Chrome (⋮ → Openen in Chrome) en tik opnieuw.';
    }
    if (isAndroid) return 'Deze browser ondersteunt geen pushmeldingen. Gebruik Chrome, Firefox, Edge of Samsung Internet.';
    return 'Deze browser ondersteunt geen pushmeldingen (of de pagina is niet via HTTPS geopend).';
  }

  function deniedHint() {
    if (isAndroid) {
      return 'Meldingen zijn geblokkeerd. Chrome: tik op het slotje/⋮ naast het adres → Rechten (Site-instellingen) → Meldingen → Toestaan. ' +
        'Staan ze daar al aan? Controleer dan Android-instellingen → Apps → Chrome (of RunCoach) → Meldingen.';
    }
    if (isIOS) return 'Meldingen zijn geweigerd. Zet ze aan via Instellingen → Meldingen → RunCoach.';
    return 'Meldingen zijn geblokkeerd voor deze site. Sta ze toe via het slotje naast het adres en tik opnieuw.';
  }

  function withTimeout(promise, ms, label) {
    return Promise.race([
      promise,
      new Promise((_, reject) => setTimeout(() => reject(new Error(label)), ms)),
    ]);
  }

  function sameKey(sub, keyBytes) {
    try {
      const cur = sub.options && sub.options.applicationServerKey;
      if (!cur) return true;
      const a = new Uint8Array(cur);
      return a.length === keyBytes.length && a.every((v, i) => v === keyBytes[i]);
    } catch (e) {
      return true;
    }
  }

  if (enablePushBtn) {
    enablePushBtn.addEventListener('click', async () => {
      const notify = (msg, isErr) => {
        if (pushFeedback) pushFeedback.textContent = msg;
        if (window.showToast) window.showToast(msg, isErr);
      };
      if (!window.isSecureContext || !('serviceWorker' in navigator) || !('PushManager' in window) || typeof Notification === 'undefined') {
        notify(unsupportedHint(), true);
        return;
      }
      if (!vapidKey) {
        notify('Server mist de VAPID-sleutel; probeer het later opnieuw.', true);
        return;
      }
      if (Notification.permission === 'denied') {
        notify(deniedHint(), true);
        return;
      }
      if (pushFeedback) pushFeedback.textContent = 'Bezig met registreren...';
      enablePushBtn.disabled = true;
      try {
        const perm = await Notification.requestPermission();
        if (perm !== 'granted') {
          notify(perm === 'denied' ? deniedHint() : 'Geen toestemming gegeven. Tik opnieuw en kies "Toestaan".', true);
          return;
        }
        const reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
        await withTimeout(navigator.serviceWorker.ready, 15000, 'Service worker start niet (15s). Herlaad de pagina en probeer opnieuw.');
        const keyBytes = urlBase64ToUint8Array(vapidKey);
        let sub = await reg.pushManager.getSubscription();
        if (sub && !sameKey(sub, keyBytes)) {
          // Server VAPID key changed (e.g. reinstall) -> old subscription can never receive our pushes
          await sub.unsubscribe();
          sub = null;
        }
        if (!sub) {
          // First registration with the push service (FCM on Android) can take several seconds
          sub = await withTimeout(
            reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes }),
            45000,
            isAndroid
              ? 'Push-service reageert niet. Controleer of Google Play-services actief zijn en je online bent, en probeer opnieuw.'
              : 'Push-service reageert niet. Controleer je verbinding en probeer opnieuw.'
          );
        }
        const resp = await fetch('/api/push/subscribe', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ athlete_id: aid, subscription: sub.toJSON() }),
        });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        if (data.ok) {
          if (pushStatusPill) {
            pushStatusPill.className = 'pill pill-green';
            pushStatusPill.textContent = `Actief (${data.subscriptions} apparaat)`;
          }
          notify('✅ Pushmeldingen staan aan voor dit apparaat! Tik op "Test-melding sturen" om het te proberen.', false);
        } else {
          notify('Activeren mislukt: ' + (data.error || 'onbekende fout'), true);
        }
      } catch (err) {
        const msg = err && err.name === 'NotAllowedError' ? deniedHint() : 'Fout bij activeren: ' + (err && err.message ? err.message : err);
        notify(msg, true);
      } finally {
        enablePushBtn.disabled = false;
      }
    });
  }

  if (testPushBtn) {
    testPushBtn.addEventListener('click', async () => {
      if (pushFeedback) pushFeedback.textContent = 'Test-melding versturen...';
      try {
        const resp = await fetch('/api/push/test', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ athlete_id: aid }),
        });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        if (data.ok) {
          const msg = data.sent > 0
            ? `✅ Test-melding verstuurd naar ${data.sent} apparaat!`
            : 'ℹ️ Opgeslagen in je inbox (nog geen push-apparaat geactiveerd — klik eerst op "Pushmeldingen aanzetten").';
          if (pushFeedback) pushFeedback.textContent = msg;
          if (window.showToast) window.showToast(msg, false);
        } else {
          throw new Error(data.error || 'onbekende fout');
        }
      } catch (err) {
        if (pushFeedback) pushFeedback.textContent = 'Fout: ' + err.message;
        if (window.showToast) window.showToast('Test-melding mislukt: ' + err.message, true);
      }
    });
  }
})();

/* One-time Push Opt-in Banner (shown once per device when athlete has 0 subscriptions) */
(function initOneTimePushBanner() {
  const banner = document.getElementById('push-once-banner');
  if (!banner) return;
  const aid = banner.dataset.athleteId || '';
  const storageKey = `rc_push_prompt_seen_${aid}`;
  if (localStorage.getItem(storageKey) === '1') return;
  if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
    localStorage.setItem(storageKey, '1');
    return;
  }
  banner.style.display = 'flex';

  const dismissBtn = document.getElementById('btn-banner-dismiss-push');
  const enableBtn = document.getElementById('btn-banner-enable-push');
  if (dismissBtn) {
    dismissBtn.addEventListener('click', () => {
      localStorage.setItem(storageKey, '1');
      banner.remove();
    });
  }
  if (enableBtn) {
    enableBtn.addEventListener('click', async () => {
      localStorage.setItem(storageKey, '1');
      if (window.showToast) window.showToast('Pushmeldingen worden geactiveerd...');
      const mainBtn = document.getElementById('btn-enable-push');
      if (mainBtn) {
        mainBtn.click();
        banner.remove();
      } else {
        if (window.showToast) window.showToast('Open het tabblad Coach & Meldingen om push aan te zetten.', true);
        banner.remove();
      }
    });
  }
})();

/* Event delegation for quick-user login buttons & copy-target buttons (CSP-ready, no inline onclick) */
document.addEventListener('click', (e) => {
  const qBtn = e.target.closest('[data-quick-user]');
  if (qBtn) {
    const uIn = document.getElementById('username');
    const pIn = document.getElementById('password');
    if (uIn) uIn.value = qBtn.dataset.quickUser || '';
    if (pIn) pIn.focus();
    return;
  }
  const cBtn = e.target.closest('[data-copy-target]');
  if (cBtn && typeof window.copyById === 'function') {
    window.copyById(cBtn.dataset.copyTarget, cBtn.dataset.copyMsg || 'Gekopieerd');
  }
});
