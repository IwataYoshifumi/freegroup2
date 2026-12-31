/* 予定の月・週・日の画面の操作（詳しくは HIG 7.9・7.10）。
   登録・編集の画面と詳細画面では、日時の欄・添付のメモ・#delete の扱いだけが働く。 */
(function () {
  'use strict';

  /* ---- 予定の日時の欄（登録画面と登録ダイアログで共通） ----
     終日なら時刻を隠す。開始を変えると、終了も同じ長さのまま動く。終了を直したあとは動かさない。 */
  function setUpPeriodFields(form) {
    if (!form) return;
    var allDay = form.querySelector('[name="is_all_day"]');
    var startDate = form.querySelector('[name="start_date"]');
    var startTime = form.querySelector('[name="start_time"]');
    var endDate = form.querySelector('[name="end_date"]');
    var endTime = form.querySelector('[name="end_time"]');

    function toggleTimes() {
      form.querySelectorAll('.js-time-field').forEach(function (field) {
        field.style.display = allDay.checked ? 'none' : '';
      });
      startTime.required = !allDay.checked;
      endTime.required = !allDay.checked;
    }

    function toValue(dateInput, timeInput) {
      if (!dateInput.value) return null;
      var d = dateInput.value.split('-').map(Number);
      if (d[0] < 1900) return null;  // 年を打っている途中では、終了を動かさない
      var t = (timeInput.value || '00:00').split(':').map(Number);
      return Date.UTC(d[0], d[1] - 1, d[2], t[0], t[1]);
    }

    var endEdited = false;
    var lastStart = toValue(startDate, startTime);

    function moveEnd() {
      var start = toValue(startDate, startTime);
      var end = toValue(endDate, endTime);
      if (!endEdited && start !== null && lastStart !== null && end !== null) {
        var moved = new Date(end + (start - lastStart)).toISOString();
        endDate.value = moved.slice(0, 10);
        if (endTime.value) endTime.value = moved.slice(11, 16);
      }
      if (start !== null) lastStart = start;
    }

    allDay.addEventListener('change', toggleTimes);
    startDate.addEventListener('change', moveEnd);
    startTime.addEventListener('change', moveEnd);
    endDate.addEventListener('change', function () { endEdited = true; });
    endTime.addEventListener('change', function () { endEdited = true; });
    toggleTimes();
  }
  setUpPeriodFields(document.querySelector('.js-event-form'));

  /* ---- 添付のメモ：画面を移らずに保存する（詳細画面とウインドウで共通） ---- */
  document.addEventListener('submit', function (e) {
    var form = e.target.closest && e.target.closest('.js-attachment-memo');
    if (!form) return;
    e.preventDefault();
    var status = form.querySelector('.js-attachment-memo-status');
    status.textContent = '';
    fetch(form.getAttribute('action'), {
      method: 'POST',
      body: new FormData(form),
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
      credentials: 'same-origin'
    })
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function () {
        status.textContent = '保存しました';
        if (window.appModal) window.appModal.markFormClean(form);
      })
      .catch(function () { status.textContent = '保存に失敗しました'; });
  });

  /* ---- 詳細画面：右クリックの「削除」から来たら、確認のダイアログを開く ---- */
  if (window.location.hash === '#delete') {
    var deleteButton = document.querySelector('[data-target="eventDeleteModal"]');
    if (deleteButton) {
      deleteButton.click();
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
    }
  }

  var config = document.getElementById('calendarActions');
  if (!config) return;

  var quickUrl = config.getAttribute('data-quick-url');
  var quickModal = document.getElementById('quickEventModal');
  var quickBody = quickModal.querySelector('.app-modal__body');
  var quickOpener = document.getElementById('quickEventOpener');
  var menu = document.getElementById('calendarMenu');
  var SCROLL_KEY = 'fg2CalendarScroll';

  /* 保存のあとの再読み込みで、表の中のスクロール位置を保つ。 */
  var scroller = document.querySelector('.app-calendar-scroll');
  (function () {
    var saved = null;
    try {
      saved = JSON.parse(window.sessionStorage.getItem(SCROLL_KEY));
      window.sessionStorage.removeItem(SCROLL_KEY);
    } catch (e) { saved = null; }
    if (!saved || !scroller || saved.page !== window.location.pathname + window.location.search) return;
    scroller.scrollTop = saved.top;
    scroller.scrollLeft = saved.left;
  })();

  function reloadKeepingScroll() {
    if (window.appModal) window.appModal.allowUnload();  // 保存できたあとは、確認を出さない
    if (scroller) {
      try {
        window.sessionStorage.setItem(SCROLL_KEY, JSON.stringify({
          page: window.location.pathname + window.location.search,
          top: scroller.scrollTop,
          left: scroller.scrollLeft
        }));
      } catch (e) { /* 保存できなくても、再読み込みはする */ }
    }
    window.location.reload();
  }

  /* ---- サイドバーのカレンダー：押したらすぐ反映する ----
     サイドバーはスマホのドロワーにも同じものがあるので、押した側の状態をフォームに写して送る。 */
  (function () {
    var form = document.querySelector('.js-calendar-filter');
    var values = form && form.querySelector('.js-calendar-values');
    if (!values) return;
    document.addEventListener('change', function (e) {
      if (!e.target.classList.contains('js-calendar-toggle')) return;
      var list = e.target.closest('.js-calendar-sidebar');
      values.textContent = '';
      list.querySelectorAll('.js-calendar-toggle:checked').forEach(function (box) {
        var input = document.createElement('input');
        input.type = 'hidden';
        input.name = 'calendar';
        input.value = box.value;
        values.appendChild(input);
      });
      form.requestSubmit();
    });
    /* ブラウザの「戻る」で戻ったときは、チェックを画面の内容に合わせ直す。 */
    window.addEventListener('pageshow', function (e) {
      if (!e.persisted) return;
      document.querySelectorAll('.js-calendar-toggle').forEach(function (box) {
        box.checked = box.defaultChecked;
      });
    });
  })();

  /* ---- ダイアログ：開いたら中へ、閉じたら元の所へ戻る（Tab を中で回すのは app.js） ---- */
  var paletteModal = document.getElementById('colorPalette-calendarPrefBg');
  var prefModal = document.getElementById('calendarPrefModal');
  var moveModal = document.getElementById('moveEventModal');
  var dialogs = [paletteModal, quickModal, prefModal, moveModal].filter(Boolean);
  var returnFocus = {};
  document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-action="open-modal"]');
    if (button && (button.classList.contains('js-calendar-setting') || paletteModal &&
        button.getAttribute('data-target') === paletteModal.id)) {
      returnFocus[button.getAttribute('data-target')] = button;
    }
  }, true);
  dialogs.forEach(function (modal) {
    new MutationObserver(function () {
      if (!modal.hidden) {
        var first = modal === prefModal ? modal.querySelector('[name="display_name"]') : null;
        (first || modal.querySelector('[data-action="close-modal"]')).focus();
      } else if (returnFocus[modal.id]) {
        returnFocus[modal.id].focus();
        delete returnFocus[modal.id];
      }
    }).observe(modal, { attributes: true, attributeFilter: ['hidden'] });
  });
  /* ---- 予定のウインドウ（詳細・登録・編集・複製） ----
     中身は、それぞれの画面と同じビューが返す部品。保存・検証・権限は、画面と同じ処理を通る。 */
  var windowCount = 0;
  var stale = false;  // 帯にまだ反映していない変更があるか

  function windowBody(modal) {
    return modal.querySelector(':scope > .app-modal__panel > .app-modal__body');
  }

  /* 中に重ねて開いているダイアログ（削除の確認・検索など）を閉じる。 */
  function closeNested(modal) {
    windowBody(modal).querySelectorAll('.app-modal').forEach(function (nested) {
      if (!nested.hidden) window.appModal.dismiss(nested);
    });
  }

  function showWindowError(modal, text) {
    closeNested(modal);
    var body = windowBody(modal);
    var box = body.querySelector('.js-window-error');
    if (!box) {
      box = document.createElement('div');
      box.className = 'app-alert app-alert--danger js-window-error';
      box.setAttribute('role', 'alert');
      body.insertBefore(box, body.firstChild);
    }
    box.textContent = text;
    body.scrollTop = 0;
  }

  function errorText(status) {
    if (status === '403') return 'この操作をする権限がありません。画面を更新してください。';
    if (status === '404') return '予定が見つかりません。画面を更新してください。';
    return '処理できませんでした。通信の状態を確かめて、もう一度お試しください。';
  }

  /* 返り値は {html} か {data}（JSON）。ログインが切れたときなどは、その画面へ移る。 */
  function requestWindow(url, init) {
    init.credentials = 'same-origin';
    init.headers = { 'X-App-Window': '1', 'X-Requested-With': 'XMLHttpRequest' };
    return fetch(url, init).then(function (resp) {
      var type = resp.headers.get('Content-Type') || '';
      if (type.indexOf('application/json') === 0) {
        return resp.json().then(function (data) { return { data: data }; });
      }
      if (resp.ok && resp.headers.get('X-App-Window') === '1') {
        return resp.text().then(function (html) { return { html: html }; });
      }
      if (resp.ok && resp.redirected) {
        window.appModal.allowUnload();
        window.location.assign(resp.url);
        return {};
      }
      throw new Error(String(resp.status));
    });
  }

  function fillWindow(modal, html, dirty) {
    closeNested(modal);
    var body = windowBody(modal);
    body.innerHTML = html;
    var content = body.firstElementChild;
    if (content && content.getAttribute('data-window-title')) {
      modal.querySelector('.app-modal__header h2').textContent = content.getAttribute('data-window-title');
    }
    if (window.initEventPickers) window.initEventPickers(body);
    setUpPeriodFields(body.querySelector('.js-event-form'));
    window.appModal.markClean(modal);
    if (dirty) modal.dataset.dirty = '1';
    body.scrollTop = 0;
    (body.querySelector('input[name="title"]') || modal.querySelector('[data-action="close-modal"]')).focus();
  }

  /* options: opener（閉じたら戻る所）、body（POST で開くときの内容）、dirty、then（'delete'） */
  function openWindow(url, options) {
    options = options || {};
    windowCount += 1;
    var titleId = 'eventWindowTitle' + windowCount;
    var modal = document.createElement('div');
    modal.className = 'app-modal app-modal--window app-modal--sheet js-event-window';
    modal.hidden = true;
    modal.setAttribute('data-confirm-unsaved', '');
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-labelledby', titleId);
    modal.innerHTML =
      '<div class="app-modal__panel">' +
      '<div class="app-modal__header"><h2 id="' + titleId + '" style="font-size:16px; margin:0;">予定</h2>' +
      '<button type="button" class="app-btn app-btn--sm app-btn--secondary" data-action="close-modal">閉じる</button></div>' +
      '<div class="app-modal__body"><p>読み込み中…</p></div></div>';
    document.body.appendChild(modal);
    modal.addEventListener('app:modal-closed', function () {
      modal.remove();
      if (stale && !document.querySelector('.js-event-window')) {
        reloadKeepingScroll();
        return;
      }
      if (options.opener && document.contains(options.opener)) options.opener.focus();
    });
    window.appModal.open(modal);

    requestWindow(url, options.body ? { method: 'POST', body: options.body } : {})
      .then(function (result) {
        if (!document.contains(modal)) return;  // 読み込みの間に閉じた
        if (result.html === undefined) {
          if (result.data) showWindowError(modal, result.data.message || result.data.error);
          return;
        }
        fillWindow(modal, result.html, options.dirty);
        if (options.then === 'delete') {
          var button = windowBody(modal).querySelector('[data-target="eventDeleteModal"]');
          if (button) button.click();
        }
      })
      .catch(function (error) {
        if (!document.contains(modal)) return;
        windowBody(modal).textContent = '';
        showWindowError(modal, errorText(error.message));
      });
  }

  /* ウインドウの中の送信（保存・削除・担当者の変更・添付）は、すべて画面を移らずに送る。 */
  document.addEventListener('submit', function (e) {
    var form = e.target;
    var modal = form.closest && form.closest('.js-event-window');
    if (!modal || e.defaultPrevented) return;
    e.preventDefault();
    if (modal.fg2Busy) return;
    var data = new FormData(form);
    if (e.submitter && e.submitter.name) data.append(e.submitter.name, e.submitter.value);
    var action = form.getAttribute('action');
    var forAttachments = !!form.querySelector('[name="next"]');
    var forOwner = !!form.querySelector('[name="new_owner"]');
    var wasDirty = window.appModal.isDirty(modal);
    modal.fg2Busy = true;
    requestWindow(action, { method: 'POST', body: data })
      .then(function (result) {
        modal.fg2Busy = false;
        if (result.data) {
          if (result.data.ok) reloadKeepingScroll();
          else showWindowError(modal, result.data.message || result.data.error);
          return;
        }
        if (result.html === undefined) return;
        if (forOwner) stale = true;
        // 入力の画面が返ってきた（エラー・確認）ときは、保存していない扱いを引き継ぐ
        var isInput = result.html.indexOf('js-event-form') !== -1 ||
          result.html.indexOf('confirm_calendar_change') !== -1;
        fillWindow(modal, result.html, isInput && wasDirty);
        if (forAttachments) {
          var section = windowBody(modal).querySelector('#attachments');
          var notices = windowBody(modal).querySelector('.app-messages');
          if (section && notices) section.insertBefore(notices, section.firstChild);
          if (section) section.scrollIntoView();
        }
      })
      .catch(function (error) {
        modal.fg2Busy = false;
        showWindowError(modal, errorText(error.message));
      });
  });

  /* 帯・「新規予定」・ウインドウの中の「編集」「複製」は、ウインドウで開く。 */
  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var bar = e.target.closest('[data-action="open-event-window"]');
    if (bar) {
      openWindow(bar.getAttribute('data-window-url'), { opener: bar });
      return;
    }
    var link = e.target.closest('.js-event-window .js-event-window-link, a.js-open-window');
    if (link) {
      e.preventDefault();
      openWindow(link.getAttribute('href'), { opener: link });
    }
  });

  /* ---- 登録ダイアログ ---- */
  function showMessage(text) {
    quickBody.textContent = '';
    var p = document.createElement('p');
    p.textContent = text;
    quickBody.appendChild(p);
  }

  function fillQuick(html, dirty) {
    quickBody.innerHTML = html;
    setUpPeriodFields(quickBody.querySelector('.js-quick-form'));
    window.appModal.markClean(quickModal);
    if (dirty) quickModal.dataset.dirty = '1';
    var title = quickBody.querySelector('[name="title"]');
    if (title) title.focus();
  }

  function openQuick(target) {
    if (!quickUrl) return;
    var url = new URL(quickUrl, window.location.origin);
    url.searchParams.set('date', target.getAttribute('data-date'));
    if (target.hasAttribute('data-user')) url.searchParams.set('user', target.getAttribute('data-user'));
    showMessage('読み込み中…');
    quickOpener.click();
    fetch(url.toString(), { credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.text();
      })
      .then(function (html) {
        fillQuick(html, false);
      })
      .catch(function () { showMessage('読み込みに失敗しました。'); });
  }

  /* 登録：予定の登録と同じ検証と保存を通る。エラーは、ダイアログの中に出す。 */
  quickBody.addEventListener('submit', function (e) {
    var form = e.target.closest('.js-quick-form');
    if (!form) return;
    e.preventDefault();
    var button = form.querySelector('[type="submit"]');
    if (button.disabled) return;
    button.disabled = true;
    var wasDirty = window.appModal.isDirty(quickModal);
    fetch(form.getAttribute('action'), { method: 'POST', body: new FormData(form), credentials: 'same-origin' })
      .then(function (resp) {
        if (resp.redirected) { reloadKeepingScroll(); return null; }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        if ((resp.headers.get('Content-Type') || '').indexOf('application/json') === 0) {
          reloadKeepingScroll();
          return null;
        }
        return resp.text();
      })
      .then(function (html) {
        if (html === null) return;
        fillQuick(html, wasDirty);
      })
      .catch(function () {
        button.disabled = false;
        window.alert('登録できませんでした。通信の状態を確かめて、もう一度お試しください。');
      });
  });

  /* 詳しく入力：入力した内容を持って、登録のウインドウに切り替える（保存はしない）。 */
  quickBody.addEventListener('click', function (e) {
    var button = e.target.closest('.js-quick-full');
    if (!button) return;
    var form = button.closest('.js-quick-form');
    var data = new FormData(form);
    data.append('from_quick', '1');
    var dirty = window.appModal.isDirty(quickModal);
    window.appModal.dismiss(quickModal);
    openWindow(form.getAttribute('data-full-url'), { body: data, dirty: dirty });
  });

  /* ---- カレンダーの色・表示名の設定 ----
     保存はリスト表示設定と同じ所へ送る。保存したら、サイドバーと帯の色をその場で変える。 */
  (function () {
    if (!prefModal) return;
    var form = prefModal.querySelector('form');
    var nameInput = form.querySelector('[name="display_name"]');
    var bgInput = form.querySelector('[name="background_color"]');
    var fgInput = form.querySelector('[name="text_color"]');
    var sample = form.querySelector('.js-pref-sample');
    var defaultSample = form.querySelector('.js-pref-default-sample');
    var originalName = form.querySelector('.js-pref-original');
    var error = form.querySelector('.js-pref-error');
    var submit = form.querySelector('[type="submit"]');
    var HEX = /^#[0-9a-fA-F]{6}$/;
    var current = null;  // 開いている間の、対象のカレンダー

    function paint(element, bg, fg) {
      element.style.backgroundColor = HEX.test(bg) ? bg : '';
      element.style.color = HEX.test(fg) ? fg : '';
    }

    /* 両方とも空なら既定の色。片方だけなら、もう片方は今の色。 */
    function shownColors() {
      var bg = bgInput.value.trim();
      var fg = fgInput.value.trim();
      if (!bg && !fg) return { bg: current.defaultBg, fg: current.defaultFg };
      return { bg: bg || current.effectiveBg, fg: fg || current.effectiveFg };
    }

    function updateSample() {
      var colors = shownColors();
      paint(sample, colors.bg, colors.fg);
      sample.textContent = nameInput.value.trim() || current.name;
      bgInput.placeholder = current.defaultBg;
      fgInput.placeholder = current.defaultFg;
    }

    function showError(text) {
      error.textContent = text;
      error.hidden = !text;
    }

    document.addEventListener('click', function (e) {
      var button = e.target.closest('.js-calendar-setting');
      if (!button) return;
      var ownBg = button.getAttribute('data-bg');
      var ownFg = button.getAttribute('data-fg');
      current = {
        id: button.getAttribute('data-calendar-id'),
        name: button.getAttribute('data-name'),
        saveUrl: button.getAttribute('data-save-url'),
        defaultBg: button.getAttribute('data-default-bg'),
        defaultFg: button.getAttribute('data-default-fg')
      };
      current.effectiveBg = ownBg || current.defaultBg;
      current.effectiveFg = ownFg || current.defaultFg;
      nameInput.value = button.getAttribute('data-display-name');
      bgInput.value = ownBg;
      fgInput.value = ownFg;
      originalName.textContent = current.name;
      paint(defaultSample, current.defaultBg, current.defaultFg);
      submit.disabled = false;
      showError('');
      updateSample();
    }, true);

    form.addEventListener('input', updateSample);
    form.querySelector('.js-pref-reset').addEventListener('click', function () {
      bgInput.value = '';
      fgInput.value = '';
      current.effectiveBg = current.defaultBg;
      current.effectiveFg = current.defaultFg;
      updateSample();
    });

    function apply(calendarId, defaults, data) {
      var bg = data.background_color || defaults.bg;
      var fg = data.text_color || defaults.fg;
      document.querySelectorAll('[data-calendar="' + calendarId + '"]').forEach(function (bar) {
        paint(bar, bg, fg);
      });
      document.querySelectorAll('[data-calendar-label="' + calendarId + '"]').forEach(function (label) {
        paint(label, bg, fg);
        label.textContent = data.label;
      });
      document.querySelectorAll('.js-calendar-setting[data-calendar-id="' + calendarId + '"]').forEach(function (button) {
        button.setAttribute('data-bg', data.background_color);
        button.setAttribute('data-fg', data.text_color);
        button.setAttribute('data-display-name', data.display_name);
        button.setAttribute('aria-label', '「' + data.label + '」の色・表示名の設定');
      });
    }

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (!current || submit.disabled) return;
      var target = current;
      if (bgInput.value.trim() || fgInput.value.trim()) {
        var colors = shownColors();
        bgInput.value = colors.bg;
        fgInput.value = colors.fg;
      }
      submit.disabled = true;
      showError('');
      fetch(target.saveUrl, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' },
        body: new FormData(form)
      })
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
          submit.disabled = false;
          if (!data.ok) {
            showError(data.message || data.error || '入力内容を確認してください。');
            return;
          }
          apply(target.id, { bg: target.defaultBg, fg: target.defaultFg }, data);
          if (!prefModal.hidden && current === target) {
            window.appModal.markClean(prefModal);
            prefModal.querySelector('[data-action="close-modal"]').click();
          }
        })
        .catch(function () {
          submit.disabled = false;
          showError('保存できませんでした。通信の状態を確かめて、もう一度お試しください。');
        });
    });
  })();

  /* ---- ダブルクリック・右クリック・ドラッグは、マウスで操作する画面だけ ----
     指で操作する画面では、「新規予定」ボタンと、帯を押す詳細・編集画面を使う。 */
  if (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return;

  /* 空いている所（日のマス、日の画面の行）。帯・リンク・入力欄の上は含めない。 */
  function emptyTarget(e) {
    if (e.target.closest('a, button, input, select, textarea, label')) return null;
    return e.target.closest('[data-date]');
  }

  document.addEventListener('mousedown', function (e) {
    if (e.detail > 1 && emptyTarget(e)) e.preventDefault();  // 文字が選ばれないようにする
  });
  document.addEventListener('dblclick', function (e) {
    var target = emptyTarget(e);
    if (!target || !quickUrl) return;
    delete returnFocus.quickEventModal;
    openQuick(target);
  });

  /* ---- 右クリックのメニュー ---- */
  var menuOrigin = null;
  var menuRequest = 0;

  function closeMenu(restoreFocus) {
    menuRequest += 1;
    if (menu.hidden) return;
    menu.hidden = true;
    menu.textContent = '';
    if (restoreFocus && menuOrigin && menuOrigin.focus) menuOrigin.focus();
  }

  function showMenu(items, x, y) {
    menu.textContent = '';
    items.forEach(function (item) {
      /* window のある項目はウインドウで開く。url だけの項目は、画面を移る。 */
      if (item.window) {
        item.action = function () {
          openWindow(item.window, { opener: menuOrigin, then: item.then });
        };
      }
      var el = document.createElement(item.action ? 'button' : 'a');
      if (!item.action) {
        el.href = item.url;
      } else {
        el.type = 'button';
        el.addEventListener('click', function () {
          closeMenu(false);
          item.action();
        });
      }
      el.className = 'app-context-menu__item';
      el.setAttribute('role', 'menuitem');
      el.textContent = item.label;
      menu.appendChild(el);
    });
    menu.hidden = false;
    var box = menu.getBoundingClientRect();
    menu.style.left = Math.max(4, Math.min(x, document.documentElement.clientWidth - box.width - 4)) + 'px';
    menu.style.top = Math.max(4, Math.min(y, document.documentElement.clientHeight - box.height - 4)) + 'px';
    menu.firstChild.focus();
  }

  document.addEventListener('contextmenu', function (e) {
    if (e.target.closest('#calendarMenu')) { e.preventDefault(); return; }
    closeMenu(false);

    var x = e.clientX;
    var y = e.clientY;
    var bar = e.target.closest('[data-menu-url]');
    if (bar) {
      e.preventDefault();
      if (!x && !y) {  // キーボード（Shift+F10・メニューキー）で開いたとき
        var rect = bar.getBoundingClientRect();
        x = rect.left;
        y = rect.bottom;
      }
      menuOrigin = bar;
      var request = menuRequest;
      fetch(bar.getAttribute('data-menu-url'), { credentials: 'same-origin' })
        .then(function (resp) {
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          return resp.json();
        })
        .then(function (data) {
          if (request === menuRequest) showMenu(data.items, x, y);
        })
        .catch(function () { window.alert('メニューを出せませんでした。'); });
      return;
    }

    var target = emptyTarget(e);
    if (!target) return;
    var items = [];
    if (quickUrl) {
      items.push({
        label: '新規予定',
        action: function () { delete returnFocus.quickEventModal; openQuick(target); }
      });
    }
    var dayUrl = target.getAttribute('data-day-url');
    if (dayUrl) items.push({ label: 'この日を開く', url: dayUrl });
    if (!items.length) return;
    e.preventDefault();
    menuOrigin = null;
    showMenu(items, x, y);
  });

  menu.addEventListener('keydown', function (e) {
    var items = Array.prototype.slice.call(menu.children);
    var index = items.indexOf(document.activeElement);
    var next = null;
    if (e.key === 'ArrowDown') next = items[(index + 1) % items.length];
    else if (e.key === 'ArrowUp') next = items[(index - 1 + items.length) % items.length];
    else if (e.key === 'Home') next = items[0];
    else if (e.key === 'End') next = items[items.length - 1];
    else if (e.key === 'Escape' || e.key === 'Tab') {
      e.preventDefault();
      e.stopPropagation();
      closeMenu(true);
      return;
    }
    if (next) {
      e.preventDefault();
      next.focus();
    }
  });
  document.addEventListener('pointerdown', function (e) {
    if (!e.target.closest('#calendarMenu')) closeMenu(false);
  });
  document.addEventListener('scroll', function () { closeMenu(false); }, true);
  window.addEventListener('resize', function () { closeMenu(false); });

  /* ---- 帯をドラッグして、別の日へ動かす（月・週の画面。日付だけ変わる） ---- */
  (function () {
    if (!moveModal) return;
    var form = moveModal.querySelector('form');
    var message = form.querySelector('.js-move-message');
    var error = form.querySelector('.js-move-error');
    var submit = form.querySelector('[type="submit"]');
    var reload = form.querySelector('.js-move-reload');
    var moveOpener = document.getElementById('moveEventOpener');
    var WEEKDAYS = '日月火水木金土';
    var pointer = null;  // 帯を押した位置（つかんだマスを決める）
    var drag = null;
    var pending = null;
    var target = null;

    document.querySelectorAll('.app-calendar__bar[data-move-url]').forEach(function (bar) {
      bar.draggable = true;
    });

    /* 画面のその位置にある日のマス。固定の見出しの下に隠れたマスは、対象にしない。 */
    function cellAt(x, y) {
      var stack = document.elementsFromPoint(x, y);
      if (!stack.length || stack[0].closest('.app-calendar__head, .app-calendar-week__rowhead')) return null;
      for (var i = 0; i < stack.length; i += 1) {
        if (stack[i].classList.contains('app-calendar__cell')) return stack[i];
      }
      return null;
    }

    function highlight(cell) {
      if (target === cell) return;
      if (target) target.classList.remove('is-drop-target');
      target = cell;
      if (target) target.classList.add('is-drop-target');
    }

    function toDate(text) {
      var parts = text.split('-').map(Number);
      return new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    }

    function shifted(text, days) {
      return new Date(toDate(text).getTime() + days * 86400000);
    }

    function dayText(date) {
      return (date.getUTCMonth() + 1) + '/' + date.getUTCDate() + '（' + WEEKDAYS[date.getUTCDay()] + '）';
    }

    function periodText(first, last, days) {
      var text = dayText(shifted(first, days));
      return first === last ? text : text + '〜' + dayText(shifted(last, days));
    }

    function ask(bar, days) {
      var first = bar.getAttribute('data-first-day');
      var last = bar.getAttribute('data-last-day');
      pending = {
        url: bar.getAttribute('data-move-url'),
        updatedAt: bar.getAttribute('data-updated-at'),
        days: days
      };
      message.textContent = '『' + bar.getAttribute('data-event-title') + '』を ' +
        periodText(first, last, 0) + 'から ' + periodText(first, last, days) + 'へ移します';
      error.hidden = true;
      reload.hidden = true;
      submit.hidden = false;
      submit.disabled = false;
      returnFocus.moveEventModal = bar;
      moveOpener.click();
    }

    document.addEventListener('mousedown', function (e) {
      pointer = { x: e.clientX, y: e.clientY };
    }, true);

    document.addEventListener('dragstart', function (e) {
      var bar = e.target.closest && e.target.closest('.app-calendar__bar[data-move-url]');
      if (!bar || !pointer) return;
      var from = cellAt(pointer.x, pointer.y);
      drag = { bar: bar, from: from ? from.getAttribute('data-date') : bar.getAttribute('data-first-day') };
      e.dataTransfer.effectAllowed = 'move';
      // 件名の文字を入力欄へ落とせないように、専用の種類で持たせる
      e.dataTransfer.setData('application/x-fg2-event', '1');
      closeMenu(false);
      window.setTimeout(function () { if (drag) bar.classList.add('is-dragging'); }, 0);
    });

    document.addEventListener('dragover', function (e) {
      if (!drag) return;
      var cell = cellAt(e.clientX, e.clientY);
      highlight(cell);
      if (!cell) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
    });

    function finish() {
      highlight(null);
      if (drag) drag.bar.classList.remove('is-dragging');
      drag = null;
    }

    document.addEventListener('drop', function (e) {
      if (!drag) return;
      e.preventDefault();
      var bar = drag.bar;
      var cell = cellAt(e.clientX, e.clientY);
      var days = cell
        ? Math.round((toDate(cell.getAttribute('data-date')) - toDate(drag.from)) / 86400000)
        : 0;
      finish();
      if (days) ask(bar, days);
    });
    document.addEventListener('dragend', finish);

    function refused(text) {
      error.textContent = text;
      error.hidden = false;
      submit.hidden = true;
      reload.hidden = false;
      reload.focus();
    }

    reload.addEventListener('click', reloadKeepingScroll);

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (!pending || submit.disabled) return;
      submit.disabled = true;
      error.hidden = true;
      var body = new FormData(form);
      body.append('days', pending.days);
      body.append('updated_at', pending.updatedAt);
      fetch(pending.url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' },
        body: body
      })
        .then(function (resp) {
          if (resp.redirected) { reloadKeepingScroll(); return; }
          return resp.json().then(
            function (data) {
              if (data.ok) reloadKeepingScroll();
              else refused(data.message || data.error);
            },
            function () { refused('移せませんでした。画面を更新してください。'); }
          );
        })
        .catch(function () {
          submit.disabled = false;
          error.textContent = '移せませんでした。通信の状態を確かめて、もう一度お試しください。';
          error.hidden = false;
        });
    });
  })();
})();
