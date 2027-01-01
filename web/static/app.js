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
    }, isError ? Math.max(3600, toast.textContent.length * 60) : 2500);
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

  // 1. Theme: the choice lives in window.rcTheme (head script in base.html); here only the controls
  function syncThemeControls() {
    const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
    document.querySelectorAll('[data-theme-label]').forEach((el) => {
      el.textContent = isDark ? 'Licht' : 'Donker';
    });
    document.querySelectorAll('input[name="rc_theme"]').forEach((radio) => {
      radio.checked = radio.value === window.rcTheme.get();
    });
  }
  document.querySelectorAll('[data-toggle-theme]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
      window.rcTheme.set(isDark ? 'light' : 'dark');
    });
  });
  document.querySelectorAll('input[name="rc_theme"]').forEach((radio) => {
    radio.addEventListener('change', () => window.rcTheme.set(radio.value));
  });
  document.addEventListener('rc-theme', syncThemeControls);
  syncThemeControls();

  // 2. Navigation (Desktop Top Nav + Mobile Bottom Nav)
  const navTriggers = document.querySelectorAll('[data-view-target]');
  const views = document.querySelectorAll('.view');
  const titleEl = document.getElementById('page-title');

  const VIEW_TITLES = {
    plan: 'Dashboard',
    schedule: 'Kalender & Planning',
    analytics: 'Grafieken & Analyse',
    recovery: 'Geschiedenis',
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

  // Settings: a menu with one page per subject; the open page is part of the URL
  function openSettings(section, remember) {
    const wrap = document.querySelector('.set-wrap');
    if (!wrap) return;
    wrap.dataset.section = section;
    const shown = section || 'training';
    wrap.querySelectorAll('.set-page').forEach((x) => x.classList.toggle('active', x.dataset.setPage === shown));
    wrap.querySelectorAll('.set-link').forEach((x) => x.classList.toggle('active', x.dataset.setSection === shown));
    if (remember) {
      const url = new URL(location.href);
      url.hash = '';
      url.searchParams.delete('msg');
      url.searchParams.set('tab', 'settings');
      if (section) url.searchParams.set('section', section);
      else url.searchParams.delete('section');
      try { history.replaceState(null, '', url); } catch (e) {}
    }
  }
  document.addEventListener('click', (ev) => {
    const link = ev.target.closest('[data-set-section]');
    if (!link || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
    ev.preventDefault();
    openSettings(link.dataset.setSection, true);
    window.scrollTo({ top: 0, behavior: 'instant' });
  });

  navTriggers.forEach((btn) => {
    btn.addEventListener('click', () => {
      activateView(btn.dataset.viewTarget, true);
      if (btn.dataset.viewTarget === 'settings') openSettings('', false);
    });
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
    // Say it before uploading for minutes: the server refuses files over this size
    const upload = form.querySelector('input[type="file"][data-max-mb]');
    if (upload && [...upload.files].reduce((sum, f) => sum + f.size, 0) > upload.dataset.maxMb * 1024 * 1024) {
      ev.preventDefault();
      showToast(`Te groot: kies een bestand tot ${upload.dataset.maxMb} MB. Bij de uitleg staat hoe.`, true);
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

  // 5b. Races on Settings > Training: add or remove a block; saving happens with the form
  const raceList = document.getElementById('race-list');
  if (raceList) {
    const raceNote = document.getElementById('race-unsaved');
    document.getElementById('race-add').addEventListener('click', () => {
      raceList.append(document.getElementById('race-template').content.cloneNode(true));
      raceList.lastElementChild.querySelector('input').focus();
      raceNote.hidden = false;
    });
    raceList.addEventListener('click', (ev) => {
      const btn = ev.target.closest('[data-race-remove]');
      if (!btn) return;
      btn.closest('[data-race]').remove();
      raceNote.hidden = false;
    });
    raceList.addEventListener('input', () => { raceNote.hidden = false; });
  }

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
      crCtl.textContent = String(Math.round(ctl));
      crAtl.textContent = String(Math.round(atl));
      crTsb.textContent = (Math.round(tsb) >= 0 ? '+' : '') + Math.round(tsb).toFixed(0);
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
      '12': 'Koel (12°C)',
      '20': '+1,8% warmte (20°C)',
      '26': '+5,5% hitte (26°C)',
    };

    const finishOut = document.getElementById('rc-calc-finish');
    const paceOut = document.getElementById('rc-calc-pace');
    const noteOut = document.getElementById('rc-calc-note');
    const splitsBody = document.getElementById('rc-calc-splits');
    const goalTypeInp = document.getElementById('rc-calc-goal-type');
    const goalBtn = document.getElementById('rc-calc-goal-btn');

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
      // An estimate: whole minutes, and the splits follow from that rounded time
      const totalSec = Math.round((baseSec * heatMult) / 60) * 60;
      const avgPace = totalSec / distKm;

      if (finishOut) finishOut.textContent = '±' + (totalSec >= 3600
        ? Math.floor(totalSec / 3600) + ':' + String((totalSec % 3600) / 60).padStart(2, '0') + ' u'
        : (totalSec / 60) + ' min');
      if (paceOut) paceOut.textContent = '±' + fmtPace(avgPace);
      if (noteOut) {
        noteOut.textContent = (TEMP_LABEL[tempKey] || 'Koel') + (stratKey === 'negative' ? ' · Neg. split' : ' · Even');
      }
      if (goalTypeInp) goalTypeInp.value = distKey;
      if (goalBtn) goalBtn.textContent = goalBtn.getAttribute('data-label-' + distKey);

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

/* --- Coach Chat --- */
(function initNotificationsAndCoachChat() {
  const root = document.querySelector('.notif-layout');
  if (!root) return;
  const aid = root.dataset.athleteId || '';

  const chatBox = document.getElementById('chat-messages');
  const chatForm = document.getElementById('chat-form');
  const chatInput = document.getElementById('chat-input');
  const chatSendBtn = document.getElementById('chat-send-btn');
  const chatClearBtn = document.getElementById('btn-chat-clear');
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

})();

/* --- Web Push (Instellingen → Meldingen; Android, desktop, iOS 16.4+ home-screen app) --- */
(function initPushSettings() {
  const root = document.getElementById('push-card');
  if (!root) return;
  const aid = root.dataset.athleteId || '';
  const vapidKey = root.dataset.vapidKey || '';
  const subHashes = (root.dataset.subs || '').split(' ');

  const enablePushBtn = document.getElementById('btn-enable-push');
  const testPushBtn = document.getElementById('btn-test-push');
  const pushFeedback = document.getElementById('push-feedback');
  const pushStatusPill = document.getElementById('push-status-pill');

  function setDeviceState(on) {
    if (!pushStatusPill) return;
    pushStatusPill.className = on ? 'pill pill-green' : 'pill pill-amber';
    pushStatusPill.textContent = on ? 'Aan op dit apparaat' : 'Uit op dit apparaat';
  }

  // The server only knows how many devices are on; whether this is one of them is asked here.
  async function showDeviceState() {
    let on = false;
    try {
      if (Notification.permission === 'granted') {
        const reg = await navigator.serviceWorker.getRegistration('/');
        const sub = reg && await reg.pushManager.getSubscription();
        if (sub) {
          const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(sub.endpoint));
          const hex = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
          on = subHashes.includes(hex);
        }
      }
    } catch (e) {
      // No push support in this browser: it is off here
    }
    setDeviceState(on);
  }
  showDeviceState();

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
          setDeviceState(true);
          const menuState = document.querySelector('.set-link[data-set-section="notifications"] small');
          if (menuState && menuState.textContent !== 'Gepauzeerd') {
            menuState.textContent = `Aan op ${data.subscriptions} ${data.subscriptions === 1 ? 'apparaat' : 'apparaten'}`;
          }
          const banner = document.getElementById('push-once-banner');
          if (banner) banner.remove();
          // From the dashboard banner the test button is not on screen: say where it is
          const next = testPushBtn && testPushBtn.offsetParent
            ? 'Tik op "Test-melding sturen" om het te proberen.'
            : 'Testen kan bij Instellingen → Meldingen.';
          notify('✅ Pushmeldingen staan aan voor dit apparaat! ' + next, false);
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

/* One-time Push Opt-in Banner (athlete has 0 subscriptions; "Niet meer vragen" holds for this device) */
(function initOneTimePushBanner() {
  const banner = document.getElementById('push-once-banner');
  if (!banner) return;
  const storageKey = 'rc_push_prompt_seen';
  // Storage can be blocked: the banner then still closes, it just is not remembered
  function seen() {
    try {
      // The suffixed key is what earlier versions saved, per runner
      return localStorage.getItem(storageKey) === '1' || localStorage.getItem(`${storageKey}_${banner.dataset.athleteId || ''}`) === '1';
    } catch (e) {
      return false;
    }
  }
  function remember() {
    try { localStorage.setItem(storageKey, '1'); } catch (e) {}
  }
  if (seen()) return;
  // Already answered in the browser: allowed, or blocked (asking again cannot work then)
  if (typeof Notification !== 'undefined' && Notification.permission !== 'default') return;
  banner.style.display = 'flex';

  const dismissBtn = document.getElementById('btn-banner-dismiss-push');
  const enableBtn = document.getElementById('btn-banner-enable-push');
  if (dismissBtn) {
    dismissBtn.addEventListener('click', () => {
      remember();
      banner.remove();
    });
  }
  if (enableBtn) {
    enableBtn.addEventListener('click', async () => {
      remember();
      if (window.showToast) window.showToast('Pushmeldingen worden geactiveerd...');
      const mainBtn = document.getElementById('btn-enable-push');
      if (mainBtn) {
        mainBtn.click();
        banner.remove();
      } else {
        if (window.showToast) window.showToast('Ga naar Instellingen → Meldingen om push aan te zetten.', true);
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


/* === Automated Running Routes & RunGo Map Widget === */
(function initRunCoachRoutes() {
  const mapStore = new WeakMap();

  const SVG = {
    dist: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 6H3"/><path d="M21 18H3"/><path d="M7 6v4"/><path d="M12 6v6"/><path d="M17 6v4"/></svg>',
    rural: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.48 19 2c1 2 2 4.18 2 8 0 5.5-4.78 10-10 10Z"/><path d="M2 21c0-3 1.85-5.36 5.08-6C9.5 14.52 12 13 13 12"/></svg>',
    shield: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    road: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19 8 5"/><path d="M16 5l4 14"/><path d="M12 6v2"/><path d="M12 11v2"/><path d="M12 16v2"/></svg>',
    turn: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 10 20 15 15 20"/><path d="M4 4v7a4 4 0 0 0 4 4h12"/></svg>',
    elev: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m8 3 4 8 5-5 5 15H2L8 3z"/></svg>',
    ext: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
    cloud: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 13v8"/><path d="m8 17 4-4 4 4"/><path d="M20.39 18.39A5 5 0 0 0 18 9h-1.26A8 8 0 1 0 3 16.3"/></svg>',
    dl: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
    star: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>',
    starFill: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>',
    joint: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
  };

  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function fmtCueDist(m) {
    if (m >= 1000) return (m / 1000).toFixed(2).replace('.', ',') + ' km';
    return Math.round(m) + ' m';
  }

  function bearingDeg(p1, p2) {
    const la1 = (p1[0] * Math.PI) / 180;
    const la2 = (p2[0] * Math.PI) / 180;
    const dlo = ((p2[1] - p1[1]) * Math.PI) / 180;
    const y = Math.sin(dlo) * Math.cos(la2);
    const x = Math.cos(la1) * Math.sin(la2) - Math.sin(la1) * Math.cos(la2) * Math.cos(dlo);
    return ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
  }

  function renderBox(box, routes) {
    box._rcRoutes = routes || [];
    const body = box.querySelector('.rc-route-body');
    const pillsEl = box.querySelector('.rc-route-pills');
    const mapEl = box.querySelector('.rc-route-map');
    const legendEl = box.querySelector('.rc-joint-legend');
    const badgesEl = box.querySelector('.rc-route-badges');
    const actionsEl = box.querySelector('.rc-route-actions');
    const cueDrawer = box.querySelector('.rc-cue-drawer');
    const cueSummary = box.querySelector('.rc-cue-summary');
    const cueList = box.querySelector('.rc-cue-list');
    const genSpan = box.querySelector('.rc-btn-gen span');

    if (!routes || !routes.length) {
      if (body) body.style.display = 'none';
      if (genSpan) genSpan.textContent = 'Maak route';
      return;
    }

    if (body) body.style.display = 'flex';
    if (genSpan) genSpan.textContent = 'Nieuwe routes';

    const active = routes.find((r) => r.is_selected) || routes[0];
    const aid = box.dataset.athleteId || '';
    const dateIso = box.dataset.date || '';
    const rungoEnabled = box.dataset.rungo === '1';
    const garminEnabled = box.dataset.garmin === '1';

    // 1. Option pills
    if (pillsEl) {
      pillsEl.innerHTML = routes
        .map((r) => {
          const isAct = r.route_id === active.route_id;
          const pushTags = [
            r.rungo_url ? 'RunGo' : '',
            r.garmin_course_url ? 'Garmin' : '',
          ].filter(Boolean);
          const pushDot = pushTags.length ? ' · ' + pushTags.join(' + ') : '';
          const favMark = r.is_favorite ? ' ★' : '';
          return (
            `<button type="button" class="rc-route-pill tnum ${isAct ? 'is-active' : ''}" data-rc-select="${escHtml(r.route_id)}">` +
            `<span>${escHtml(r.label)}${favMark}${pushDot}</span>` +
            `<span class="rc-score-tag">${Math.round(r.quality_score)}</span>` +
            `</button>`
          );
        })
        .join('');
    }

    // 2. Quality badges (crisp inline SVGs, zero broken emojis)
    const jt = active.joint || null;
    if (badgesEl) {
      const m = active.metrics || {};
      const km = (active.distance_m / 1000).toFixed(2).replace('.', ',');
      const diff = Number(m.diff_pct || 0);
      const diffTxt = (diff >= 0 ? '+' : '') + diff.toFixed(1).replace('.', ',') + '%';
      const distCls = diff >= 0 && diff <= 7 ? 'is-good' : (diff < 0 ? 'is-warn' : '');
      const busy = Number(m.busy_road_pct || 0);
      const busyCls = busy <= 1.0 ? 'is-good' : 'is-warn';
      const rural = Math.round(Number(m.rural_pct || 0));
      const green = Math.round(Number(m.green_pct || 0));
      const wood = Math.round(Number(m.wood_pct || 0));
      const nature = Math.round(Number(m.nature_pct || 0));
      const ruralCls = rural >= 55 ? 'is-good' : '';
      const lit = m.lit_pct != null ? Math.round(Number(m.lit_pct)) : null;
      const paved = Math.round(Number(m.paved_pct || 100));
      const turns = Number(m.n_turns || 0);
      const tpk = Number(m.turns_per_km || 0).toFixed(1).replace('.', ',');
      const gain = Math.round(Number(active.elevation_gain_m || 0));

      let jointBadge = '';
      if (jt && jt.role === 'shared_plus_solo') {
        const shKm = (Number(jt.shared_distance_m || 0) / 1000).toFixed(1).replace('.', ',');
        const soKm = (Number(jt.solo_distance_m || 0) / 1000).toFixed(1).replace('.', ',');
        jointBadge = `<span class="rc-route-badge is-joint">${SVG.joint} ${shKm} km samen met ${escHtml(jt.partner_name || 'partner')} + ${soKm} km solo</span>`;
      } else if (jt && jt.role === 'shared_only') {
        const shKm = (Number(jt.shared_distance_m || active.distance_m) / 1000).toFixed(1).replace('.', ',');
        jointBadge = `<span class="rc-route-badge is-joint">${SVG.joint} Samen met ${escHtml(jt.partner_name || 'partner')} (${shKm} km)</span>`;
      }

      badgesEl.innerHTML = [
        jointBadge,
        `<span class="rc-route-badge ${distCls}">${SVG.dist} ${km} km (${diffTxt})</span>`,
        green > 0 ? `<span class="rc-route-badge ${green >= 30 ? 'is-good' : ''}">${SVG.rural} ${green}% groen${nature >= 5 ? ` (natuurgebied ${nature}%)` : wood >= 5 ? ` (bos ${wood}%)` : ''}</span>` : '',
        rural > 0 ? `<span class="rc-route-badge ${ruralCls}">${SVG.rural} ${rural}% buitengebied</span>` : '',
        nature >= 20 && !green ? `<span class="rc-route-badge ${nature >= 60 ? 'is-good' : ''}">${SVG.rural} ${nature}% natuur</span>` : '',
        `<span class="rc-route-badge ${busyCls}">${SVG.shield} ${busy.toFixed(1).replace('.', ',')}% drukke weg</span>`,
        `<span class="rc-route-badge">${SVG.road} ${paved}% verhard</span>`,
        lit != null && lit >= 25 ? `<span class="rc-route-badge">${lit}% verlicht</span>` : '',
        `<span class="rc-route-badge">${SVG.turn} ${turns} cues (${tpk}/km)</span>`,
        gain > 0 ? `<span class="rc-route-badge">${SVG.elev} +${gain}m</span>` : '',
      ].join('');
    }

    // 3. Action buttons (optional Garmin Connect & RunGo Push + GPX + TCX Course + Favorite star)
    if (actionsEl) {
      const baseExp = `/api/athletes/${encodeURIComponent(aid)}/routes/${encodeURIComponent(dateIso)}`;
      const q = `?route_id=${encodeURIComponent(active.route_id)}`;
      const gpxHref = `${baseExp}/route.gpx${q}`;
      const tcxHref = `${baseExp}/route.tcx${q}`;
      let pushBtns = '';
      if (garminEnabled && active.garmin_course_url) {
        pushBtns += `<a class="btn btn-primary btn-sm" href="${escHtml(active.garmin_course_url)}" target="_blank" rel="noopener noreferrer">${SVG.ext} <span>Open in Garmin</span></a>`;
      } else if (garminEnabled) {
        pushBtns += `<button type="button" class="btn btn-primary btn-sm rc-btn-push-exporter" data-exporter="garmin" data-route-id="${escHtml(active.route_id)}">${SVG.cloud} <span>Zet op Garmin</span></button>`;
      }
      const rgCls = pushBtns ? 'btn btn-secondary btn-sm' : 'btn btn-primary btn-sm';
      if (rungoEnabled && active.rungo_url) {
        pushBtns += `<a class="${rgCls}" href="${escHtml(active.rungo_url)}" target="_blank" rel="noopener noreferrer">${SVG.ext} <span>Open in RunGo</span></a>`;
      } else if (rungoEnabled) {
        pushBtns += `<button type="button" class="${rgCls} rc-btn-push-exporter" data-exporter="rungo" data-route-id="${escHtml(active.route_id)}">${SVG.cloud} <span>Zet in RunGo</span></button>`;
      }
      const favCls = active.is_favorite ? 'is-fav' : '';
      const favIco = active.is_favorite ? SVG.starFill : SVG.star;
      const favTitle = active.is_favorite ? 'Verwijder uit favorieten' : 'Bewaar als favoriet';
      const gpxCls = pushBtns ? 'btn btn-subtle btn-sm' : 'btn btn-primary btn-sm';
      actionsEl.innerHTML =
        pushBtns +
        `<a class="${gpxCls}" href="${escHtml(gpxHref)}" download>${SVG.dl} <span>GPX</span></a>` +
        `<a class="btn btn-subtle btn-sm" href="${escHtml(tcxHref)}" download title="Garmin Course / WorkOutDoors met ingebedde afslagen">${SVG.dl} <span>TCX</span></a>` +
        `<button type="button" class="btn btn-subtle btn-sm rc-btn-fav ${favCls}" data-route-id="${escHtml(active.route_id)}" title="${favTitle}" aria-label="${favTitle}">${favIco}</button>`;
    }

    // 4. Collapsible turn-by-turn cue list
    if (cueDrawer && cueSummary && cueList) {
      const cues = active.cues || [];
      if (cues.length) {
        cueDrawer.style.display = 'block';
        cueSummary.textContent = `Bekijk ${cues.length} afslagen & spraakinstructies`;
        const partnerLbl = jt && jt.partner_name ? escHtml(jt.partner_name) : 'partner';
        cueList.innerHTML = cues
          .map((c) => {
            const st = c.street ? `<span>${escHtml(c.street)}</span>` : '<span style="opacity:.65">fietspad / pad</span>';
            if (c.joint_split) {
              return `<li class="rc-cue-split"><span class="rc-cue-split-tag">Einde samen met ${partnerLbl} &rarr; Solo</span><span class="rc-cue-dist">${escHtml(fmtCueDist(c.dist_m))}</span><span class="rc-cue-turn">${escHtml(c.turn)}</span>${st}</li>`;
            }
            return `<li><span class="rc-cue-dist">${escHtml(fmtCueDist(c.dist_m))}</span><span class="rc-cue-turn">${escHtml(c.turn)}</span>${st}</li>`;
          })
          .join('');
      } else {
        cueDrawer.style.display = 'none';
      }
    }

    // 5. Leaflet map with zoom, start pin & loop direction arrows (two-color on figure-8 joint runs)
    if (mapEl && typeof window.L !== 'undefined' && active.coords && active.coords.length >= 2) {
      let entry = mapStore.get(mapEl);
      if (!entry) {
        const map = window.L.map(mapEl, {
          zoomControl: true,
          dragging: true,
          scrollWheelZoom: false,
        });
        addOsmTiles(map);
        const layerGroup = window.L.layerGroup().addTo(map);
        entry = { map, layerGroup };
        mapStore.set(mapEl, entry);
      }
      entry.layerGroup.clearLayers();
      // Subtle white halo behind route line for razor-sharp contrast on OSM maps
      const haloPoly = window.L.polyline(active.coords, {
        color: '#ffffff',
        weight: 6.5,
        opacity: 0.78,
      }).addTo(entry.layerGroup);

      const addArrow = (segCoords, frac, color) => {
        if (!segCoords || segCoords.length < 3) return;
        const i = Math.min(segCoords.length - 2, Math.max(1, Math.floor(segCoords.length * frac)));
        const brg = bearingDeg(segCoords[i], segCoords[i + 1]);
        const arrowIcon = window.L.divIcon({
          className: 'rc-dir-arrow',
          html: `<div style="transform:rotate(${Math.round(brg)}deg);width:16px;height:16px;display:flex;align-items:center;justify-content:center;"><svg width="14" height="14" viewBox="0 0 24 24" fill="${color}" stroke="#ffffff" stroke-width="2.5"><polygon points="12 2 20 20 12 15 4 20 12 2"/></svg></div>`,
          iconSize: [16, 16],
          iconAnchor: [8, 8],
        });
        window.L.marker(segCoords[i], { icon: arrowIcon, interactive: false }).addTo(entry.layerGroup);
      };

      const isTwoLoop = Boolean(
        jt &&
        jt.role === 'shared_plus_solo' &&
        Number.isInteger(jt.split_coord_index) &&
        jt.split_coord_index > 1 &&
        jt.split_coord_index < active.coords.length - 1
      );
      let poly = haloPoly;
      if (isTwoLoop) {
        const sharedCoords = active.coords.slice(0, jt.split_coord_index + 1);
        const soloCoords = active.coords.slice(jt.split_coord_index);
        window.L.polyline(soloCoords, {
          color: '#e55317',
          weight: 4,
          opacity: 0.96,
        }).addTo(entry.layerGroup);
        window.L.polyline(sharedCoords, {
          color: '#7c3aed',
          weight: 4.4,
          opacity: 0.96,
        }).addTo(entry.layerGroup);
        addArrow(sharedCoords, 0.42, '#7c3aed');
        addArrow(soloCoords, 0.50, '#e55317');
        // Mark branch split point on the map when it's away from Start/Finish
        const splitPt = active.coords[jt.split_coord_index];
        const stPt = active.coords[0];
        if (splitPt && stPt && (Math.abs(splitPt[0] - stPt[0]) > 0.0004 || Math.abs(splitPt[1] - stPt[1]) > 0.0004)) {
          window.L.circleMarker(splitPt, {
            radius: 6,
            color: '#ffffff',
            weight: 2.5,
            fillColor: '#7c3aed',
            fillOpacity: 1,
          }).bindTooltip(`Splitsing: ${escHtml(jt.partner_name || 'partner')} uitlopen · Solo vervolg`, { direction: 'top' }).addTo(entry.layerGroup);
        }
        if (legendEl) {
          const shKm = (Number(jt.shared_distance_m || 0) / 1000).toFixed(1).replace('.', ',');
          const soKm = (Number(jt.solo_distance_m || 0) / 1000).toFixed(1).replace('.', ',');
          legendEl.innerHTML =
            `<span class="rc-leg-item"><i class="rc-leg-dot is-shared"></i>1. Samen met ${escHtml(jt.partner_name || 'partner')} (${shKm} km)</span>` +
            `<span class="rc-leg-item"><i class="rc-leg-dot is-solo"></i>2. Solo vervolg (${soKm} km)</span>`;
          legendEl.style.display = 'flex';
        }
      } else {
        const lineColor = (jt && jt.role === 'shared_only') ? '#7c3aed' : '#e55317';
        poly = window.L.polyline(active.coords, {
          color: lineColor,
          weight: 4,
          opacity: 0.96,
        }).addTo(entry.layerGroup);
        addArrow(active.coords, 0.25, lineColor);
        addArrow(active.coords, 0.65, lineColor);
        if (legendEl) {
          if (jt && jt.role === 'shared_only') {
            const shKm = (Number(jt.shared_distance_m || active.distance_m) / 1000).toFixed(1).replace('.', ',');
            legendEl.innerHTML = `<span class="rc-leg-item"><i class="rc-leg-dot is-shared"></i>Gezamenlijke ronde met ${escHtml(jt.partner_name || 'partner')} (${shKm} km)</span>`;
            legendEl.style.display = 'flex';
          } else {
            legendEl.style.display = 'none';
          }
        }
      }

      // Start / Finish green pin
      const startPt = active.coords[0];
      window.L.circleMarker(startPt, {
        radius: 6.5,
        color: '#ffffff',
        weight: 2.5,
        fillColor: '#16a34a',
        fillOpacity: 1,
      }).bindTooltip(isTwoLoop ? 'Start / Wissel / Finish' : 'Start / Finish', { direction: 'top' }).addTo(entry.layerGroup);

      const fit = () => {
        try {
          entry.map.invalidateSize();
          // A map in a hidden day has no size yet; fitted again once the day is opened (hydrateAll)
          entry.needsFit = !mapEl.clientWidth;
          if (!entry.needsFit) entry.map.fitBounds(haloPoly.getBounds(), { padding: [20, 20] });
        } catch (_e) {}
      };
      entry.fit = fit;
      fit();
      setTimeout(fit, 180);
    }
  }

  function hydrateAll(root) {
    const scope = root || document;
    scope.querySelectorAll('.rc-route-box').forEach((box) => {
      if (box.dataset.rcHydrated === '1') {
        const mapEl = box.querySelector('.rc-route-map');
        const entry = mapEl ? mapStore.get(mapEl) : null;
        if (entry) {
          setTimeout(() => {
            try {
              if (entry.needsFit && entry.fit) entry.fit();
              else entry.map.invalidateSize();
            } catch (_e) {}
          }, 120);
        }
        return;
      }
      box.dataset.rcHydrated = '1';
      let initial = [];
      try {
        initial = JSON.parse(box.dataset.routes || '[]');
      } catch (_e) {
        initial = [];
      }
      renderBox(box, initial);
    });
  }

  function addOsmTiles(map) {
    map.attributionControl.setPrefix(false);
    // Through our own server (routing/map_tiles.py): privacy browsers send no Referer, which OSM refuses
    window.L.tileLayer('/tiles/{z}/{x}/{y}.png', {
      maxZoom: 18,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors',
    }).addTo(map);
  }

  // --- Start picker: "Andere plek kiezen…" (search or tap on the map) ---
  function setPickedStart(box, lat, lon, name, zoomTo) {
    box._rcStart = { lat, lon, name };
    box.querySelector('.rc-start-chosen').textContent = `Gekozen: ${name}. Klik nu op Nieuwe routes / Maak route.`;
    const st = box._rcStartMap;
    if (!st) return;
    if (st.pin) st.pin.setLatLng([lat, lon]);
    else st.pin = window.L.circleMarker([lat, lon], { radius: 9, color: '#ffffff', weight: 3, fillColor: '#16a34a', fillOpacity: 1 }).addTo(st.map);
    if (zoomTo) st.map.setView([lat, lon], 15);
  }

  function openStartPicker(box) {
    box.querySelector('.rc-start-picker').style.display = '';
    if (!box._rcStartMap && typeof window.L !== 'undefined') {
      const center = (box.dataset.center || '52.1,5.1').split(',').map(Number);
      const map = window.L.map(box.querySelector('.rc-start-map'), { scrollWheelZoom: false }).setView(center, 13);
      addOsmTiles(map);
      map.on('click', async (e) => {
        const { lat, lng } = e.latlng.wrap();
        setPickedStart(box, lat, lng, 'Gekozen plek', false);
        const picked = box._rcStart;
        const name = await reverseGeocodeLabel(lat, lng);
        if (box._rcStart === picked) setPickedStart(box, lat, lng, name === 'Huidige locatie' ? 'Gekozen plek' : name, false);
      });
      box._rcStartMap = { map, pin: null };
    }
    if (box._rcStartMap) setTimeout(() => box._rcStartMap.map.invalidateSize(), 50);
  }

  async function searchStart(box) {
    const btn = box.querySelector('.rc-start-find');
    const out = box.querySelector('.rc-start-results');
    if (btn.disabled) return;
    btn.disabled = true;
    out.textContent = 'Zoeken...';
    try {
      const resp = await fetch(`/api/routes/geocode?q=${encodeURIComponent(box.querySelector('.rc-start-q').value.trim())}`);
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || 'Zoeken mislukt');
      out.textContent = data.results.length ? '' : 'Niets gevonden. Voeg een plaatsnaam toe of tik op de kaart.';
      data.results.forEach((r) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'rc-start-result';
        const strong = document.createElement('strong');
        strong.textContent = r.name;
        b.append(strong, r.detail ? ` ${r.detail}` : '');
        b.addEventListener('click', () => {
          out.textContent = '';
          setPickedStart(box, r.lat, r.lon, r.name, true);
        });
        out.appendChild(b);
      });
    } catch (err) {
      out.textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  }

  document.addEventListener('change', (ev) => {
    if (!ev.target.matches('.rc-route-preset')) return;
    const box = ev.target.closest('.rc-route-box');
    if (ev.target.value === '__other__') openStartPicker(box);
    else box.querySelector('.rc-start-picker').style.display = 'none';
  });
  document.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.rc-start-find');
    if (btn) searchStart(btn.closest('.rc-route-box'));
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' || !ev.target.matches('.rc-start-q')) return;
    ev.preventDefault();
    searchStart(ev.target.closest('.rc-route-box'));
  });

  function getCurrentGpsPosition() {
    return new Promise((resolve, reject) => {
      if (!navigator.geolocation) {
        reject(new Error('GPS-locatie wordt niet ondersteund door deze browser.'));
        return;
      }
      navigator.geolocation.getCurrentPosition(
        (pos) => resolve({ lat: pos.coords.latitude, lon: pos.coords.longitude }),
        (err) => {
          const msg = err && err.code === 1
            ? 'Locatietoegang geweigerd — sta locatie toe voor RunCoach in je browser/iPhone.'
            : 'Kon huidige GPS-locatie niet bepalen. Probeer buiten of opnieuw.';
          reject(new Error(msg));
        },
        { enableHighAccuracy: true, timeout: 12000, maximumAge: 60000 }
      );
    });
  }

  async function reverseGeocodeLabel(lat, lon) {
    try {
      const resp = await fetch(`/api/routes/reverse-geocode?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
      if (resp.ok) {
        const d = await resp.json();
        if (d && d.name) return d.name;
      }
    } catch (_e) {}
    return 'Huidige locatie';
  }

  // Event delegation for Generate / Select / Push / Favorite / Settings GPS fill
  document.addEventListener('click', async (ev) => {
    const gpsFillBtn = ev.target.closest('[data-rc-gps-fill]');
    if (gpsFillBtn) {
      const formSel = gpsFillBtn.getAttribute('data-rc-gps-fill');
      const form = formSel ? document.querySelector(formSel) : gpsFillBtn.closest('form');
      if (!form) return;
      const origHtml = gpsFillBtn.innerHTML;
      gpsFillBtn.disabled = true;
      gpsFillBtn.innerHTML = '<span class="rc-spinner" aria-hidden="true"></span> Locatie...';
      try {
        const pos = await getCurrentGpsPosition();
        const label = await reverseGeocodeLabel(pos.lat, pos.lon);
        const latIn = form.querySelector('input[name="route_start_lat"]');
        const lonIn = form.querySelector('input[name="route_start_lon"]');
        const nameIn = form.querySelector('input[name="route_start_name"]');
        const qIn = form.querySelector('input[name="route_start_query"]');
        if (latIn) latIn.value = pos.lat.toFixed(5);
        if (lonIn) lonIn.value = pos.lon.toFixed(5);
        if (nameIn) nameIn.value = label;
        if (qIn) qIn.value = '';
        if (window.showToast) window.showToast(`Huidige locatie ingevuld: ${label}. Klik op Startlocatie opslaan.`);
      } catch (err) {
        if (window.showToast) window.showToast(err.message, true);
      } finally {
        gpsFillBtn.disabled = false;
        gpsFillBtn.innerHTML = origHtml;
      }
      return;
    }

    const genBtn = ev.target.closest('.rc-btn-gen');
    if (genBtn) {
      const box = genBtn.closest('.rc-route-box');
      if (!box) return;
      const statusEl = box.querySelector('.rc-route-status');
      const presetSel = box.querySelector('.rc-route-preset');
      if (presetSel && presetSel.value === '__other__' && !box._rcStart) {
        if (window.showToast) window.showToast('Zoek eerst een startplek of tik op de kaart.', true);
        return;
      }
      const dirSel = box.querySelector('.rc-route-dir');
      const origHtml = genBtn.innerHTML;
      genBtn.disabled = true;
      genBtn.innerHTML = '<span class="rc-spinner" aria-hidden="true"></span> Zoeken...';
      const isJoint = box.dataset.joint === '1';
      if (statusEl) {
        statusEl.style.display = 'block';
        statusEl.textContent = isJoint
          ? 'Samenlooproutes + solo-vervolg berekenen (~35-50 sec)...'
          : 'Hardlooproutes zoeken (~20-30 sec)...';
      }
      try {
        const selPreset = presetSel ? presetSel.value : '';
        const payload = {
          athlete_id: box.dataset.athleteId,
          date: box.dataset.date,
          preset: selPreset.startsWith('__') ? '' : selPreset,
        };
        if (selPreset === '__other__') {
          payload.start_lat = box._rcStart.lat;
          payload.start_lon = box._rcStart.lon;
          payload.start_name = box._rcStart.name;
          payload.save_start = box.querySelector('.rc-start-keep').checked;
        } else if (selPreset === '__chosen__') {
          const o = presetSel.selectedOptions[0];
          payload.start_lat = Number(o.dataset.lat);
          payload.start_lon = Number(o.dataset.lon);
          payload.start_name = o.dataset.name;
        }
        if (selPreset === '__current__') {
          if (statusEl) statusEl.textContent = 'Huidige GPS-locatie opvragen...';
          const pos = await getCurrentGpsPosition();
          const gpsLabel = await reverseGeocodeLabel(pos.lat, pos.lon);
          payload.start_lat = pos.lat;
          payload.start_lon = pos.lon;
          payload.start_name = gpsLabel;
          if (statusEl) statusEl.textContent = `Hardlooproutes zoeken vanaf ${gpsLabel} (~20-30 sec)...`;
        }
        const lightSel = box.querySelector('.rc-route-light');
        if (lightSel) payload.dark = lightSel.value === '1';
        if (dirSel && dirSel.value !== '') {
          payload.preferred_bearing = Number(dirSel.value);
        }
        const resp = await fetch('/api/routes/generate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) throw new Error(data.error || 'Genereren mislukt');
        box.dataset.rungo = data.rungo_enabled ? '1' : '0';
        box.dataset.garmin = data.garmin_enabled ? '1' : '0';
        renderBox(box, data.routes || []);
        if (payload.start_lat !== undefined && presetSel) {
          // Keep this start selected for the next search
          let opt = presetSel.querySelector('option[value="__chosen__"]');
          if (!opt) {
            opt = document.createElement('option');
            opt.value = '__chosen__';
            presetSel.insertBefore(opt, presetSel.options[1] || null);
          }
          opt.textContent = payload.start_name;
          opt.dataset.lat = payload.start_lat;
          opt.dataset.lon = payload.start_lon;
          opt.dataset.name = payload.start_name;
          presetSel.value = '__chosen__';
          box.querySelector('.rc-start-picker').style.display = 'none';
        }
        if (statusEl) statusEl.style.display = 'none';
        if (window.showToast) {
          window.showToast(
            isJoint
              ? '3 gekoppelde samenlooproutes voor jullie beiden klaar!'
              : ((data.routes || []).length === 1 ? 'Nieuwe hardlooproute klaar!' : `${(data.routes || []).length} nieuwe hardlooproutes klaar!`)
          );
        }
      } catch (err) {
        if (statusEl) {
          statusEl.style.display = 'block';
          statusEl.textContent = 'Fout: ' + err.message;
        }
        if (window.showToast) window.showToast('Route fout: ' + err.message, true);
      } finally {
        genBtn.disabled = false;
        genBtn.innerHTML = origHtml;
        const sp = genBtn.querySelector('span');
        if (sp && box._rcRoutes && box._rcRoutes.length) sp.textContent = 'Nieuwe routes';
      }
      return;
    }

    const selPill = ev.target.closest('[data-rc-select]');
    if (selPill) {
      const box = selPill.closest('.rc-route-box');
      if (!box) return;
      const routeId = selPill.dataset.rcSelect;
      if (box._rcRoutes) {
        const updated = box._rcRoutes.map((r) => ({ ...r, is_selected: r.route_id === routeId }));
        renderBox(box, updated);
      }
      try {
        const resp = await fetch('/api/routes/select', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            athlete_id: box.dataset.athleteId,
            date: box.dataset.date,
            route_id: routeId,
          }),
        });
        const data = await resp.json();
        if (resp.ok && data.ok) renderBox(box, data.routes || []);
      } catch (_e) {}
      return;
    }

    const pushBtn = ev.target.closest('.rc-btn-push-exporter, .rc-btn-push-rungo');
    if (pushBtn) {
      const box = pushBtn.closest('.rc-route-box');
      if (!box) return;
      const routeId = pushBtn.dataset.routeId || '';
      const exporter = pushBtn.dataset.exporter || 'rungo';
      const origHtml = pushBtn.innerHTML;
      pushBtn.disabled = true;
      pushBtn.innerHTML = '<span class="rc-spinner" aria-hidden="true"></span> Uploaden...';
      try {
        const resp = await fetch('/api/routes/push', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            athlete_id: box.dataset.athleteId,
            date: box.dataset.date,
            route_id: routeId,
            exporter: exporter,
          }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) throw new Error(data.error || 'Route upload mislukt');
        box.dataset.rungo = data.rungo_enabled ? '1' : '0';
        box.dataset.garmin = data.garmin_enabled ? '1' : '0';
        renderBox(box, data.routes || []);
        const okMsg = exporter === 'garmin'
          ? 'Koers staat in Garmin Connect en is naar je horloge gestuurd. Synchroniseer je horloge.'
          : 'Route staat in RunGo! Tik op Open in RunGo -> Send to Watch.';
        if (window.showToast) window.showToast(data.warning || okMsg, Boolean(data.warning));
      } catch (err) {
        pushBtn.disabled = false;
        pushBtn.innerHTML = origHtml;
        if (window.showToast) window.showToast('Upload mislukt: ' + err.message, true);
      }
      return;
    }

    const favBtn = ev.target.closest('.rc-btn-fav');
    if (favBtn) {
      const box = favBtn.closest('.rc-route-box');
      if (!box) return;
      const routeId = favBtn.dataset.routeId || '';
      try {
        const resp = await fetch('/api/routes/favorite', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            athlete_id: box.dataset.athleteId,
            date: box.dataset.date,
            route_id: routeId,
          }),
        });
        const data = await resp.json();
        if (resp.ok && data.ok) {
          renderBox(box, data.routes || []);
          if (window.showToast) window.showToast(data.is_favorite ? 'Opgeslagen als favoriet!' : 'Favoriet verwijderd.');
        }
      } catch (_e) {}
    }
  });

  hydrateAll(document);
  document.addEventListener('click', (ev) => {
    if (ev.target.closest('[data-view-target], [data-open-sheet], [data-tcal-date]')) {
      setTimeout(() => hydrateAll(document), 120);
    }
  });
  const obs = new MutationObserver(() => hydrateAll(document));
  const watchTargets = [document.getElementById('sheet-body'), document.getElementById('tao-day-stage')].filter(Boolean);
  watchTargets.forEach((el) => obs.observe(el, { childList: true, subtree: true }));
})();

/* With many runners the switcher scrolls: keep the one on screen in view */
(function () {
  const sw = document.querySelector('.ath-switch'), on = sw && sw.querySelector('.ath-sw-link.active');
  if (on) sw.scrollLeft = on.offsetLeft - sw.offsetLeft - 2;
})();
