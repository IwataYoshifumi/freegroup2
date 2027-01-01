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

  /* ---- 添付のメモ（詳細画面とウインドウで共通） ----
     ふだんは文字。押すと入力欄と「保存」になり、画面を移らずに保存する。Esc は取り消して文字に戻す。 */
  function setMemoEditing(form, editing) {
    form.querySelector('.js-memo-open').hidden = editing;
    form.querySelector('.js-memo-edit').hidden = !editing;
  }

  function showMemo(form, memo) {
    var open = form.querySelector('.js-memo-open');
    var name = form.getAttribute('data-name');
    form.querySelector('.js-memo-text').textContent = memo || 'メモを追加';
    form.querySelector('.js-memo-icon').hidden = !!memo;
    open.title = memo ? 'メモを編集' : 'メモを追加';
    open.setAttribute('aria-label', name + (memo ? ' のメモを編集：' + memo : ' のメモを追加'));
  }

  document.addEventListener('click', function (e) {
    var open = e.target.closest && e.target.closest('.js-memo-open');
    if (!open) return;
    var form = open.closest('.js-attachment-memo');
    form.querySelector('.js-attachment-memo-status').textContent = '';
    setMemoEditing(form, true);
    form.querySelector('[name="memo"]').focus();
  });

  /* ウインドウを閉じないよう、共通の Esc の処理より先に受ける。 */
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || e.isComposing) return;
    var edit = e.target.closest && e.target.closest('.js-memo-edit');
    if (!edit) return;
    e.preventDefault();
    var form = edit.closest('.js-attachment-memo');
    var input = form.querySelector('[name="memo"]');
    input.value = input.defaultValue;
    form.querySelector('.js-attachment-memo-status').textContent = '';
    setMemoEditing(form, false);
    form.querySelector('.js-memo-open').focus();
  }, true);

  document.addEventListener('submit', function (e) {
    var form = e.target.closest && e.target.closest('.js-attachment-memo');
    if (!form) return;
    e.preventDefault();
    var status = form.querySelector('.js-attachment-memo-status');
    var input = form.querySelector('[name="memo"]');
    var sent = input.value;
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
      .then(function (data) {
        input.defaultValue = data.memo;
        showMemo(form, data.memo);
        status.textContent = '保存しました';
        if (input.value !== sent) return;  // 保存の間に打ち足したときは、入力欄のまま
        var editing = !form.querySelector('.js-memo-edit').hidden;
        var here = form.contains(document.activeElement) || document.activeElement === document.body;
        input.value = data.memo;
        if (window.appModal) window.appModal.markFormClean(form);
        if (!editing) return;
        setMemoEditing(form, false);
        if (here) form.querySelector('.js-memo-open').focus();
      })
      .catch(function () { status.textContent = '保存に失敗しました'; });
  });

  /* ---- 削除の確認を閉じたら、開いた削除アイコンへ戻る（詳細画面とウインドウで共通） ----
     閉じた合図は上へ伝わらないので、下る途中（capture）で受ける。 */
  var deleteOpener = null;
  document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-target="eventDeleteModal"]');
    if (button) deleteOpener = button;
  }, true);
  document.addEventListener('app:modal-closed', function (e) {
    if (e.target.id !== 'eventDeleteModal' || !deleteOpener) return;
    if (document.contains(deleteOpener)) deleteOpener.focus();
    deleteOpener = null;
  }, true);

  /* ---- 詳細画面：右クリックの「削除」から来たら、確認のダイアログを開く ---- */
  if (window.location.hash === '#delete') {
    var deleteButton = document.querySelector('[data-target="eventDeleteModal"]');
    if (deleteButton) {
      deleteButton.click();
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
    }
  }

  /* ---- 並び順の一覧（カレンダーの並び替えダイアログと、部署・社員の画面で共通） ---- */
  function orderItems(list) {
    return Array.prototype.filter.call(list.children, function (el) {
      return el.classList.contains('js-order-item');
    });
  }

  function refreshOrderButtons(list) {
    var items = orderItems(list);
    items.forEach(function (item, index) {
      item.querySelectorAll('.js-order-move').forEach(function (button) {
        var up = button.getAttribute('data-move') === 'up' || button.getAttribute('data-move') === 'top';
        button.disabled = up ? index === 0 : index === items.length - 1;
      });
    });
  }

  /* 部署の順を変えたら、下の社員の見出しも同じ順にする（無効の部署と所属なしの位置は変えない）。 */
  function followDepartmentOrder(list) {
    var container = document.querySelector('.js-user-groups');
    if (!container) return;
    var ids = orderItems(list).map(function (item) { return item.getAttribute('data-department'); });
    var groups = Array.prototype.slice.call(container.children);
    var movable = groups.filter(function (g) { return ids.indexOf(g.getAttribute('data-department')) !== -1; });
    movable.sort(function (a, b) {
      return ids.indexOf(a.getAttribute('data-department')) - ids.indexOf(b.getAttribute('data-department'));
    });
    var next = 0;
    groups.map(function (g) {
      return ids.indexOf(g.getAttribute('data-department')) === -1 ? g : movable[next++];
    }).forEach(function (g) { container.appendChild(g); });
  }

  document.addEventListener('click', function (e) {
    var button = e.target.closest && e.target.closest('.js-order-move');
    if (!button || button.disabled) return;
    var item = button.closest('.js-order-item');
    var list = item.parentNode;
    var move = button.getAttribute('data-move');
    if (move === 'up') list.insertBefore(item, item.previousElementSibling);
    else if (move === 'down') list.insertBefore(item.nextElementSibling, item);
    else if (move === 'top') list.insertBefore(item, list.firstElementChild);
    else list.appendChild(item);
    refreshOrderButtons(list);
    if (list.classList.contains('js-department-list')) followDepartmentOrder(list);
    /* 端まで来てボタンが押せなくなったら、反対向きのボタンへ移る。 */
    var other = { up: 'down', down: 'up', top: 'bottom', bottom: 'top' }[move];
    var target = button.disabled ? item.querySelector('[data-move="' + other + '"]') : button;
    if (target) target.focus();
    var status = list.closest('form').querySelector('.js-order-status');
    if (status) {
      status.textContent = '「' + item.getAttribute('data-name') + '」を' +
        (orderItems(list).indexOf(item) + 1) + '番目にしました';
    }
  });

  /* 目のアイコン：キャプションと、部署を隠したときの社員の欄を合わせる。 */
  document.addEventListener('change', function (e) {
    var box = e.target;
    var label = box.closest && box.closest('.app-visibility-check');
    if (!label) return;
    label.title = box.checked ? '表示する' : '非表示にする';
    if (box.name !== 'department_hidden') return;
    var group = document.querySelector('.js-order-group[data-department="' + box.value + '"]');
    if (group) group.classList.toggle('is-department-hidden', box.checked);
  });

  /* ---- 部署・社員の順番と非表示の画面：保存せずに離れるときは確認する ---- */
  (function () {
    var form = document.querySelector('.js-display-form');
    if (!form) return;
    function state() {
      return Array.from(new FormData(form), function (pair) { return pair.join('='); }).join('&');
    }
    form.querySelectorAll('.js-order-list').forEach(refreshOrderButtons);
    var saved = state();
    var leaving = false;
    form.addEventListener('submit', function () { leaving = true; });
    document.querySelector('.js-display-reset').addEventListener('submit', function () { leaving = true; });
    window.addEventListener('beforeunload', function (e) {
      if (leaving || state() === saved) return;
      e.preventDefault();
      e.returnValue = '';
    });
  })();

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
  var orderModal = document.getElementById('calendarOrderModal');
  var orderResetModal = document.getElementById('calendarOrderResetModal');
  var dialogs = [paletteModal, quickModal, prefModal, moveModal, orderModal, orderResetModal].filter(Boolean);
  var returnFocus = {};
  document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-action="open-modal"]');
    if (button && (button.classList.contains('js-calendar-setting') ||
        button.classList.contains('js-calendar-order-open') || button.classList.contains('app-order-reset') || paletteModal &&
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

  var CLOSE_ICON = '<i class="bi bi-x-lg" aria-hidden="true"></i>';

  /* 詳細の中身が持つ操作のアイコンを、タイトルの行の「×」の左へ移す。入力の中身では「×」だけになる。 */
  function placeWindowActions(modal) {
    var box = modal.querySelector(':scope > .app-modal__panel > .app-modal__header > .app-event-actions');
    var close = box.querySelector('[data-action="close-modal"]');
    while (box.firstChild !== close) box.removeChild(box.firstChild);
    var source = windowBody(modal).querySelector('[data-window-actions]');
    if (!source) return;
    var actions = source.querySelector('.app-event-actions');
    while (actions && actions.firstChild) box.insertBefore(actions.firstChild, close);
    source.remove();
  }

  /* 中身を入れ替えても、ウインドウの左上と幅が動かないように固定する（高さは中身に合わせる）。
     画面いっぱいに開いているときは、何もしない。 */
  function pinWindow(modal) {
    if (window.matchMedia && window.matchMedia('(max-width: 640px)').matches) return;
    var panel = modal.querySelector(':scope > .app-modal__panel');
    var rect = panel.getBoundingClientRect();
    var top = rect.top - (parseFloat(panel.style.top) || 0);  // ドラッグで動かした分を除いた位置
    panel.style.width = rect.width + 'px';
    panel.style.marginTop = (top - parseFloat(window.getComputedStyle(modal).paddingTop)) + 'px';
    panel.style.maxHeight = Math.min(window.innerHeight * 0.9, window.innerHeight - rect.top - 8) + 'px';
    modal.style.alignItems = 'flex-start';
  }

  /* 画面の大きさが変わったら、固定をやめて中央に戻す。 */
  window.addEventListener('resize', function () {
    document.querySelectorAll('.js-event-window').forEach(function (modal) {
      var panel = modal.querySelector(':scope > .app-modal__panel');
      panel.style.width = panel.style.marginTop = panel.style.maxHeight = '';
      modal.style.alignItems = '';
    });
  });

  /* 詳細から開いた入力の中身を「キャンセル」でやめるときだけ、閉じずに詳細へ戻る。
     右上の「×」・Esc・背景は、ウインドウを閉じる。 */
  function returnsToDetail(modal) {
    return !!modal.fg2Cancel && !!modal.fg2DetailUrl &&
      !!windowBody(modal).querySelector(':scope > [data-window-input]');
  }

  /* 詳細へ戻るときは、破棄の確認の言い方も「戻る」にする。 */
  function setDiscardWords(modal) {
    if (returnsToDetail(modal)) {
      modal.setAttribute('data-discard-label', '破棄して戻る');
      modal.setAttribute('data-discard-message', '保存していない入力があります。戻ると、入力は失われます。');
    } else {
      modal.removeAttribute('data-discard-label');
      modal.removeAttribute('data-discard-message');
    }
  }

  function fillWindow(modal, html, dirty) {
    closeNested(modal);
    if (modal.fg2Filled) pinWindow(modal);
    modal.fg2Filled = true;
    var body = windowBody(modal);
    body.innerHTML = html;
    var content = body.firstElementChild;
    if (content && content.getAttribute('data-detail-url')) {
      modal.fg2DetailUrl = content.getAttribute('data-detail-url');  // 入力をやめたときに戻る先
    }
    if (content && content.getAttribute('data-window-title')) {
      modal.querySelector('.app-modal__header h2').textContent = content.getAttribute('data-window-title');
    }
    placeWindowActions(modal);
    setDiscardWords(modal);
    if (window.initEventPickers) window.initEventPickers(body);
    setUpPeriodFields(body.querySelector('.js-event-form'));
    window.appModal.markClean(modal);
    if (dirty) modal.dataset.dirty = '1';
    body.scrollTop = 0;
    (body.querySelector('input[name="title"]') || modal.querySelector('[data-action="close-modal"]')).focus();
  }

  /* 開いているウインドウの中身を入れ替える。読み込みの間は、今の内容を残す。 */
  function switchWindow(modal, url, onFail) {
    if (modal.fg2Busy) return;
    modal.fg2Busy = true;
    requestWindow(url, {})
      .then(function (result) {
        modal.fg2Busy = false;
        if (!document.contains(modal)) return;
        if (result.html !== undefined) fillWindow(modal, result.html);
        else if (result.data) showWindowError(modal, result.data.message || result.data.error);
      })
      .catch(function (error) {
        modal.fg2Busy = false;
        if (!document.contains(modal)) return;
        showWindowError(modal, errorText(error.message));
        if (onFail) onFail();
      });
  }

  /* 表の帯を、画面を移らずに取り直す（表の中のスクロール位置は変わらない）。 */
  var markDraggable = function () {};

  function refreshBoard() {
    return fetch(window.location.href, { credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok || resp.redirected) throw new Error('HTTP ' + resp.status);
        return resp.text();
      })
      .then(function (html) {
        var next = new DOMParser().parseFromString(html, 'text/html');
        var replaced = false;
        ['.app-calendar-scroll', '.app-calendar-day'].forEach(function (selector) {
          var now = document.querySelector(selector);
          var fresh = next.querySelector(selector);
          if (!now || !fresh) return;
          now.innerHTML = fresh.innerHTML;
          replaced = true;
        });
        if (!replaced) throw new Error('no board');
        markDraggable();
      });
  }

  /* 編集・複製を保存できた：同じウインドウに保存後の詳細を出し、帯にも反映する。
     出せないとき（見られなくなったなど）は、画面を読み直す。 */
  function showSaved(modal, url) {
    modal.fg2Busy = true;
    window.appModal.markClean(modal);
    requestWindow(url, {})
      .then(function (result) {
        if (result.html === undefined) throw new Error('no content');
        modal.fg2Busy = false;
        if (document.contains(modal)) fillWindow(modal, result.html);
        return refreshBoard().then(function () { stale = false; });
      })
      .catch(reloadKeepingScroll);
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
      '<div class="app-event-actions"><button type="button" class="app-icon-btn" data-action="close-modal"' +
      ' title="閉じる" aria-label="閉じる">' + CLOSE_ICON + '</button></div></div>' +
      '<div class="app-modal__body"><p>読み込み中…</p></div></div>';
    document.body.appendChild(modal);
    /* 何を押して閉じようとしたかを、app.js が閉じ始める前（下る途中）に覚える。
       破棄の確認のダイアログはウインドウの外にあるので、そこを押しても変わらない。 */
    modal.addEventListener('click', function (e) {
      modal.fg2Cancel = !!e.target.closest('.js-window-cancel');
      setDiscardWords(modal);
    }, true);
    /* 詳細から開いた編集・複製の「キャンセル」は、詳細へ戻る。
       右クリックの「編集」「複製」から直接開いたときは、戻る先がないので閉じる。 */
    modal.addEventListener('app:modal-closing', function (e) {
      if (!returnsToDetail(modal)) return;
      e.preventDefault();
      switchWindow(modal, modal.fg2DetailUrl, function () {
        modal.fg2DetailUrl = '';  // 戻れないときは、次の操作で閉じる
        setDiscardWords(modal);
      });
    });
    modal.addEventListener('app:modal-closed', function () {
      modal.remove();
      if (stale && !document.querySelector('.js-event-window')) {
        reloadKeepingScroll();
        return;
      }
      var opener = options.opener;
      if (opener && !document.contains(opener) && opener.getAttribute('data-window-url')) {
        // 帯を取り直したあとは、同じ予定の帯へ戻る
        opener = document.querySelector('[data-window-url="' + opener.getAttribute('data-window-url') + '"]');
      }
      if (opener && document.contains(opener)) opener.focus();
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
          var button = modal.querySelector('[data-target="eventDeleteModal"]');
          if (button) button.click();
        }
      })
      .catch(function (error) {
        if (!document.contains(modal)) return;
        windowBody(modal).textContent = '';
        showWindowError(modal, errorText(error.message));
      });
  }

  /* Esc は「キャンセル」ではないので、詳細へは戻らない（app.js より先に受ける）。 */
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    document.querySelectorAll('.js-event-window').forEach(function (modal) {
      modal.fg2Cancel = false;
      setDiscardWords(modal);
    });
  }, true);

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
    var input = windowBody(modal).querySelector(':scope > [data-window-input]');
    var kind = input ? input.getAttribute('data-window-input') : '';
    modal.fg2Busy = true;
    requestWindow(action, { method: 'POST', body: data })
      .then(function (result) {
        modal.fg2Busy = false;
        if (result.data) {
          if (!result.data.ok) showWindowError(modal, result.data.message || result.data.error);
          else if ((kind === 'edit' || kind === 'duplicate') && result.data.fragment_url) showSaved(modal, result.data.fragment_url);
          else reloadKeepingScroll();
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

  /* 帯と「新規予定」はウインドウで開く。ウインドウの中の「編集」「複製」は、中身を入れ替える。 */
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
      var current = link.closest('.js-event-window');
      if (current) switchWindow(current, link.getAttribute('href'));
      else openWindow(link.getAttribute('href'), { opener: link });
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

  /* ---- カレンダーの並び順と表示 ----
     保存したら画面を読み直し、サイドバー・帯・選択欄に反映する。 */
  (function () {
    if (!orderModal) return;
    var form = orderModal.querySelector('form');
    var list = form.querySelector('.js-order-list');
    var error = form.querySelector('.js-order-error');
    var submit = form.querySelector('[type="submit"]');
    var initial = orderItems(list);
    refreshOrderButtons(list);

    /* 保存せずに閉じたら、開く前の並びとチェックに戻す。 */
    new MutationObserver(function () {
      if (!orderModal.hidden) return;
      form.reset();
      initial.forEach(function (item) {
        list.appendChild(item);
        var box = item.querySelector('input[type="checkbox"]');
        item.querySelector('.app-visibility-check').title = box.checked ? '表示する' : '非表示にする';
      });
      refreshOrderButtons(list);
      error.hidden = true;
    }).observe(orderModal, { attributes: true, attributeFilter: ['hidden'] });

    function send(data) {
      submit.disabled = true;
      error.hidden = true;
      return fetch(form.getAttribute('action'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        body: data
      })
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (result) {
          /* 非表示をやめたカレンダーは、絞り込み中の画面でもチェックした状態で出す。 */
          var url = new URL(window.location.href);
          if (url.searchParams.get('f') === '1') {
            result.shown_again.forEach(function (id) { url.searchParams.append('calendar', id); });
            window.history.replaceState(window.history.state, '', url.pathname + url.search);
          }
          reloadKeepingScroll();
        })
        .catch(function () {
          submit.disabled = false;
          error.textContent = '保存できませんでした。通信の状態を確かめて、もう一度お試しください。';
          error.hidden = false;
        });
    }

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (!submit.disabled) send(new FormData(form));
    });
    orderResetModal.querySelector('.js-order-reset-run').addEventListener('click', function () {
      var data = new FormData();
      data.append('csrfmiddlewaretoken', form.querySelector('[name="csrfmiddlewaretoken"]').value);
      data.append('action', 'reset');
      window.appModal.dismiss(orderResetModal);
      send(data);
    });

    /* サイドバーのカレンダー名をドラッグして、順番を入れ替える（マウスで操作する画面だけ）。
       非表示も含む全体の並び（ダイアログの一覧）を直して、順番だけを保存する。 */
    if (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return;
    var ROW = '.app-calendar-sidebar__row';
    var NAME = ROW + ' .app-calendar-sidebar__name';
    var dragRow = null;
    var overRow = null;
    var dropAfter = false;
    var queue = Promise.resolve();
    var latest = 0;

    function listIds() {
      return orderItems(list).map(function (item) {
        return item.querySelector('input[name="order"]').value;
      });
    }

    function rowId(row) {
      return row.querySelector('.js-calendar-toggle').value;
    }

    var savedIds = listIds();

    /* ダイアログの一覧と、サイドバー（通常の列と引き出し）を、指定の順にする。 */
    function applyOrder(ids) {
      function position(id) { return ids.indexOf(id); }
      orderItems(list).sort(function (a, b) {
        return position(a.querySelector('input[name="order"]').value) -
          position(b.querySelector('input[name="order"]').value);
      }).forEach(function (item) { list.appendChild(item); });
      initial = orderItems(list);
      refreshOrderButtons(list);
      document.querySelectorAll('.js-calendar-sidebar').forEach(function (sidebar) {
        var rows = Array.prototype.slice.call(sidebar.querySelectorAll(ROW));
        if (!rows.length) return;
        var marker = rows[rows.length - 1].nextSibling;
        rows.sort(function (a, b) { return position(rowId(a)) - position(rowId(b)); })
          .forEach(function (row) { sidebar.insertBefore(row, marker); });
      });
    }

    function showDragError(text) {
      document.querySelectorAll('.js-calendar-sidebar').forEach(function (sidebar) {
        var box = sidebar.querySelector('.js-order-drag-error');
        if (!box) {
          box = document.createElement('div');
          box.className = 'app-alert app-alert--danger js-order-drag-error';
          box.setAttribute('role', 'alert');
          sidebar.insertBefore(box, sidebar.firstElementChild.nextSibling);
        }
        box.textContent = text;
        box.hidden = !text;
      });
    }

    function saveOrder(ids) {
      var number = ++latest;
      var data = new FormData();
      data.append('csrfmiddlewaretoken', form.querySelector('[name="csrfmiddlewaretoken"]').value);
      data.append('action', 'order');
      ids.forEach(function (id) { data.append('order', id); });
      showDragError('');
      /* 続けて動かしても、送った順に保存されるように、前の保存を待つ。 */
      queue = queue.then(function () {
        return fetch(form.getAttribute('action'), {
          method: 'POST',
          credentials: 'same-origin',
          keepalive: true,
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: data
        });
      })
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function () {
          savedIds = ids;
          if (number === latest) applyOrder(ids);
        })
        .catch(function () {
          applyOrder(savedIds);
          showDragError('並び順を保存できませんでした。画面を読み直してから、もう一度お試しください。');
        });
    }

    function mark(row, after) {
      if (overRow) overRow.classList.remove('is-drop-before', 'is-drop-after');
      overRow = row;
      dropAfter = after;
      if (row && row !== dragRow) row.classList.add(after ? 'is-drop-after' : 'is-drop-before');
    }

    function finishDrag() {
      mark(null, false);
      if (dragRow) dragRow.classList.remove('is-dragging');
      dragRow = null;
    }

    document.querySelectorAll(NAME).forEach(function (name) { name.draggable = true; });

    document.addEventListener('dragstart', function (e) {
      var name = e.target.closest && e.target.closest(NAME);
      if (!name) return;
      dragRow = name.closest(ROW);
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('application/x-fg2-calendar', rowId(dragRow));
      window.setTimeout(function () { if (dragRow) dragRow.classList.add('is-dragging'); }, 0);
    });

    document.addEventListener('dragover', function (e) {
      if (!dragRow) return;
      var row = e.target.closest && e.target.closest(ROW);
      if (!row || row.parentNode !== dragRow.parentNode) {
        mark(null, false);
        return;
      }
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      var rect = row.getBoundingClientRect();
      mark(row, e.clientY > rect.top + rect.height / 2);
    });

    document.addEventListener('drop', function (e) {
      if (!dragRow) return;
      e.preventDefault();
      var current = listIds();
      var next = current.slice();
      if (overRow && overRow !== dragRow) {
        next.splice(next.indexOf(rowId(dragRow)), 1);
        next.splice(next.indexOf(rowId(overRow)) + (dropAfter ? 1 : 0), 0, rowId(dragRow));
      }
      finishDrag();
      if (next.join() !== current.join()) {
        applyOrder(next);
        saveOrder(next);
      }
    });
    document.addEventListener('dragend', finishDrag);
  })();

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
        var item = label.closest('.app-calendar-sidebar__item[title]');
        if (item) item.title = label.parentNode.textContent;  // 名前が切れたときのキャプション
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

    markDraggable = function () {
      document.querySelectorAll('.app-calendar__bar[data-move-url]').forEach(function (bar) {
        bar.draggable = true;
      });
    };
    markDraggable();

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
