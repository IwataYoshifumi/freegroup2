/* 予定の月・週・日の画面の操作（詳しくは HIG 7.9）。詳細画面では、#delete の扱いだけが働く。 */
(function () {
  'use strict';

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
  var FOCUSABLE = 'button:not([disabled]), [href], input:not([type="hidden"]):not([disabled]), select, textarea';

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

  /* ---- ダイアログ：閉じたら元の所へ戻る。Tab はダイアログの中を回る ---- */
  var dialogs = [document.getElementById('previewModal'), quickModal];
  var opener = null;
  document.addEventListener('click', function (e) {
    var bar = e.target.closest('[data-action="open-preview-modal"]');
    if (bar) opener = bar;
  }, true);
  dialogs.forEach(function (modal) {
    new MutationObserver(function () {
      if (!modal.hidden) {
        modal.querySelector('[data-action="close-modal"]').focus();
      } else if (opener) {
        opener.focus();
        opener = null;
      }
    }).observe(modal, { attributes: true, attributeFilter: ['hidden'] });
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Tab') return;
    var modal = dialogs.filter(function (m) { return !m.hidden; })[0];
    if (!modal) return;
    var items = Array.prototype.filter.call(modal.querySelectorAll(FOCUSABLE), function (el) {
      return el.offsetParent !== null || el.type === 'checkbox';
    });
    if (!items.length) return;
    var first = items[0];
    var last = items[items.length - 1];
    if (!modal.contains(document.activeElement)) {
      e.preventDefault();
      first.focus();
    } else if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  });

  /* ---- 登録ダイアログ ---- */
  function showMessage(text) {
    quickBody.textContent = '';
    var p = document.createElement('p');
    p.textContent = text;
    quickBody.appendChild(p);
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
        quickBody.innerHTML = html;
        setUpQuickForm();
        var title = quickBody.querySelector('[name="title"]');
        if (title) title.focus();
      })
      .catch(function () { showMessage('読み込みに失敗しました。'); });
  }

  /* 終日なら時刻を隠す。開始を変えると、終了も同じ長さのまま動く（登録画面と同じ）。 */
  function setUpQuickForm() {
    var form = quickBody.querySelector('.js-quick-form');
    if (!form) return;
    var allDay = form.querySelector('[name="is_all_day"]');
    var start = form.querySelector('[name="start_time"]');
    var end = form.querySelector('[name="end_time"]');
    var endEdited = false;

    function minutes(value) {
      if (!value) return null;
      var parts = value.split(':').map(Number);
      return parts[0] * 60 + parts[1];
    }
    var lastStart = minutes(start.value);

    function toggleTimes() {
      form.querySelectorAll('.js-quick-time').forEach(function (el) {
        el.style.display = allDay.checked ? 'none' : '';
      });
      start.required = !allDay.checked;
      end.required = !allDay.checked;
    }
    allDay.addEventListener('change', toggleTimes);
    start.addEventListener('change', function () {
      var now = minutes(start.value);
      var current = minutes(end.value);
      if (!endEdited && now !== null && lastStart !== null && current !== null) {
        var moved = Math.min(current + now - lastStart, 23 * 60 + 59);
        end.value = ('0' + Math.floor(moved / 60)).slice(-2) + ':' + ('0' + (moved % 60)).slice(-2);
      }
      if (now !== null) lastStart = now;
    });
    end.addEventListener('change', function () { endEdited = true; });
    toggleTimes();
  }

  /* 登録：予定の登録と同じ検証と保存を通る。エラーは、ダイアログの中に出す。 */
  quickBody.addEventListener('submit', function (e) {
    var form = e.target.closest('.js-quick-form');
    if (!form) return;
    e.preventDefault();
    var button = form.querySelector('[type="submit"]');
    if (button.disabled) return;
    button.disabled = true;
    fetch(form.getAttribute('action'), { method: 'POST', body: new FormData(form), credentials: 'same-origin' })
      .then(function (resp) {
        if (resp.redirected) { window.location.reload(); return null; }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        if ((resp.headers.get('Content-Type') || '').indexOf('application/json') === 0) {
          window.location.reload();
          return null;
        }
        return resp.text();
      })
      .then(function (html) {
        if (html === null) return;
        quickBody.innerHTML = html;
        setUpQuickForm();
        var title = quickBody.querySelector('[name="title"]');
        if (title) title.focus();
      })
      .catch(function () {
        button.disabled = false;
        window.alert('登録できませんでした。通信の状態を確かめて、もう一度お試しください。');
      });
  });

  /* 詳しく入力：入力した内容を持って、登録画面へ移る（保存はしない）。 */
  quickBody.addEventListener('click', function (e) {
    var button = e.target.closest('.js-quick-full');
    if (!button) return;
    var form = button.closest('.js-quick-form');
    var flag = document.createElement('input');
    flag.type = 'hidden';
    flag.name = 'from_quick';
    flag.value = '1';
    form.appendChild(flag);
    form.action = form.getAttribute('data-full-url');
    form.submit();
  });

  /* ---- ダブルクリックと右クリックは、マウスで操作する画面だけ ----
     指で操作する画面では、「新規予定」ボタンと、帯を押す詳細を使う。 */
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
    opener = null;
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
      var el = document.createElement(item.url ? 'a' : 'button');
      if (item.url) {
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
      items.push({ label: '新規予定', action: function () { opener = null; openQuick(target); } });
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
})();
