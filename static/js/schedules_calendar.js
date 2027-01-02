/* 予定の月・週・日の画面の操作（詳しくは HIG 7.9・7.10）。
   登録・編集の画面と詳細画面では、日時の欄・添付のメモ・#delete の扱いだけが働く。 */
(function () {
  'use strict';

  /* ---- 予定の日時の欄（登録画面と登録ダイアログで共通） ----
     終日なら時刻を隠す。開始を変えると、終了も同じ長さのまま動く。終了を直したあとは動かさない。 */
  function setUpPeriodFields(form) {
    if (!form || !form.querySelector('[name="is_all_day"]')) return;  // 日時の欄がない入力（施設など）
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
  /* ---- 繰り返し（登録の画面） ----
     選んだときだけ、間隔と終了日を出す。繰り返しのあいだは、添付の欄を出さない。 */
  function setUpRepeatFields(form) {
    var type = form && form.querySelector('[name="repeat_type"]');
    if (!type) return;
    var detail = form.querySelector('.js-repeat-detail');
    var unit = form.querySelector('.js-repeat-unit');
    var interval = form.querySelector('[name="repeat_interval"]');
    var until = form.querySelector('[name="repeat_until"]');
    var note = form.querySelector('.js-attachment-note');

    function update() {
      var on = !!type.value;
      detail.hidden = !on;
      // 隠れている欄は、送らず、入力の確認もしない
      interval.disabled = until.disabled = !on;
      interval.required = until.required = on;
      if (on) unit.textContent = { day: '日ごと', week: '週ごと', month: 'か月ごと' }[type.value];
      form.querySelectorAll('.js-attachment-fields').forEach(function (group) {
        group.hidden = on;
        if (on) group.querySelectorAll('input[type="file"]').forEach(function (input) { input.value = ''; });
      });
      if (note) note.hidden = !on;
    }

    type.addEventListener('change', update);
    update();
  }

  /* ---- 「参加者にメールで知らせる」の人数 ----
     チェックしたときだけ「N人にメールを送ります」を出す。人数は、
     入力の画面では選んでいる参加者から数え（data-mailable は送れる人の ID）、
     削除の確認では選んだ範囲（ラジオの data-mail-count）か data-count を使う。 */
  function mailCountText(count) {
    return count > 0 ? count + '人にメールを送ります' : 'メールを送る相手はいません';
  }

  function updateMailCount(box) {
    var label = box.querySelector('.js-mail-count');
    var check = box.querySelector('input[name="notify"]');
    var form = box.closest('form');
    if (!label || !check || !form) return;
    var count;
    if (box.hasAttribute('data-mailable')) {
      var mailable = box.getAttribute('data-mailable').split(',');
      count = Array.prototype.filter.call(
        form.querySelectorAll('input[name="participants"]:checked'),
        function (input) { return mailable.indexOf(input.value) !== -1; }
      ).length;
    } else {
      var scope = form.querySelector('input[name="scope"]:checked');
      count = Number((scope ? scope.getAttribute('data-mail-count') : box.getAttribute('data-count')) || 0);
    }
    // まとめて変更は回ごとに参加者が違うことがあるので、人数は確認の画面で出す
    var wholeSeries = box.hasAttribute('data-mailable') &&
      form.querySelector('.js-series-scope input[value="from_here"]:checked');
    label.textContent = wholeSeries ? '人数は次の確認で出ます' : mailCountText(count);
    label.hidden = !check.checked;
  }

  function updateMailCounts(form) {
    if (form) form.querySelectorAll('.js-mail-notify').forEach(updateMailCount);
  }

  document.addEventListener('change', function (e) {
    updateMailCounts(e.target.closest && e.target.closest('form'));
  });

  /* 繰り返しの予定の「この予定だけ／これ以降もまとめて」。日付を変えたら「この予定だけ」にして、理由を出す。 */
  function setUpSeriesScope(form) {
    var box = form.querySelector('.js-series-scope');
    var all = box && box.querySelector('input[value="from_here"]');
    if (!all || all.hasAttribute('data-blocked')) return;
    var one = box.querySelector('input[value="one"]');
    var note = box.querySelector('.js-series-date-note');
    var start = form.querySelector('[name="start_date"]');
    var end = form.querySelector('[name="end_date"]');
    var wanted = all.checked; // 日付を戻したら、選び直さなくてよいように覚える

    box.addEventListener('change', function () { wanted = all.checked; updateMailCounts(form); });

    function update() {
      var moved = start.value !== box.getAttribute('data-start-date') ||
        end.value !== box.getAttribute('data-end-date');
      note.hidden = !moved;
      all.disabled = moved;
      if (moved) one.checked = true;
      else if (wanted) all.checked = true;
      updateMailCounts(form);
    }

    form.addEventListener('input', update);
    form.addEventListener('change', update);
    update();
  }

  function setUpEventForm(form) {
    if (!form) return;
    setUpPeriodFields(form);
    setUpRepeatFields(form);
    setUpSeriesScope(form);
    // 参加者の一覧の「×」は change を出さないので、一覧の書き換えを見る
    var list = form.querySelector('[name="participants"]') &&
      form.querySelector('[name="participants"]').closest('.js-user-picker');
    list = list && list.querySelector('.js-user-picker-list');
    if (list) {
      new MutationObserver(function () { updateMailCounts(form); }).observe(list, { childList: true });
    }
    updateMailCounts(form);
  }

  setUpEventForm(document.querySelector('.js-event-form'));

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
    if (e.target.id !== 'eventDeleteModal') return;
    var deleteForm = e.target.querySelector('form');
    if (deleteForm) {
      deleteForm.reset();
      updateMailCounts(deleteForm);
    }
    if (!deleteOpener) return;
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

  /* ---- 並び順の一覧（部署・社員の順番と非表示の画面） ---- */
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

  /* ここまでと下の2つは、予定の画面でなくても動かす（一覧画面のサイドバーの歯車でも使う） */
  /* ---- ダイアログ：開いたら中へ、閉じたら元の所へ戻る（Tab を中で回すのは app.js） ---- */
  var paletteModal = document.getElementById('colorPalette-calendarPrefBg');
  var prefModal = document.getElementById('calendarPrefModal');
  var moveModal = document.getElementById('moveEventModal');
  var dialogs = [paletteModal, document.getElementById('quickEventModal'), prefModal, moveModal].filter(Boolean);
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
      sample.textContent = (nameInput && nameInput.value.trim()) || current.name;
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
      if (nameInput) nameInput.value = button.getAttribute('data-display-name');
      bgInput.value = ownBg;
      fgInput.value = ownFg;
      originalName.textContent = current.name;
      prefModal.querySelectorAll('.js-pref-kind').forEach(function (label) {
        label.textContent = button.getAttribute('data-kind') || label.getAttribute('data-default');
      });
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
        if (data.label) label.textContent = data.label;  // 表示名のない種類は、名前を変えない
        var item = label.closest('.app-calendar-sidebar__item[title]');
        if (item) item.title = label.parentNode.textContent;  // 名前が切れたときのキャプション
      });
      document.querySelectorAll('.js-calendar-setting[data-calendar-id="' + calendarId + '"]').forEach(function (button) {
        button.setAttribute('data-bg', data.background_color);
        button.setAttribute('data-fg', data.text_color);
        if (!data.label) return;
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
          document.dispatchEvent(new CustomEvent('app:list-colors-saved'));  // 一覧の札も取り直す（app.js）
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

  function rememberBoardScroll() {
    if (scroller) {
      try {
        window.sessionStorage.setItem(SCROLL_KEY, JSON.stringify({
          page: window.location.pathname + window.location.search,
          top: scroller.scrollTop,
          left: scroller.scrollLeft
        }));
      } catch (e) { /* 保存できなくても、再読み込みはする */ }
    }
  }

  function reloadKeepingScroll() {
    if (window.appModal) window.appModal.allowUnload();  // 保存できたあとは、確認を出さない
    rememberBoardScroll();
    window.location.reload();
  }

  /* サイドバーの表示の切り替えで、保存の途中に画面を移ると、次の画面が保存の前の状態で作られ、
     続けて操作した分は送られない。リンクを押したら、保存が終わるまで待ってから移る。
     busy() は保存の途中か、last() は今の保存の列を返す。 */
  function createLeaveGate(busy, last) {
    var destination = '';  // 保存を待ってから移る先

    function leave() {
      last().then(function () {
        if (!destination) return;
        if (busy()) { leave(); return; }
        var to = destination;
        destination = '';
        window.location.assign(to);
      });
    }

    // window で受けるので、ほかの処理がウインドウを開いたリンク（defaultPrevented）は対象にならない
    window.addEventListener('click', function (e) {
      if (!busy() || e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      var link = e.target.closest && e.target.closest('a[href]');
      if (!link || link.target === '_blank' || link.getAttribute('href').charAt(0) === '#') return;
      e.preventDefault();
      destination = link.href;
      leave();
    });

    return {
      waiting: function () { return !!destination; },  // 移るのを待っている
      cancel: function () { destination = ''; }
    };
  }

  /* 保存の途中のカレンダーの設定が終わるのを待つ（下のサイドバーの処理が差し替える） */
  var pendingSaves = function () { return Promise.resolve(); };

  /* ---- 絞り込みの置き場所 ----
     サイドバーが隠れる幅では、ドロワーの側へ移す（フォームは1つのまま）。 */
  var narrowSidebar = window.matchMedia('(max-width: 900px)');
  (function () {
    var form = document.querySelector('.js-calendar-filter');
    var main = document.querySelector('.app-main-area .js-calendar-filter-slot');
    var drawer = document.querySelector('.app-drawer .js-calendar-filter-slot');
    if (!form || !main || !drawer) return;
    function place() { (narrowSidebar.matches ? drawer : main).appendChild(form); }
    narrowSidebar.addEventListener('change', place);
    place();
  })();

  /* ---- 絞り込みの開閉 ----
     閉じたかどうかはブラウザに覚えて、画面を移っても保つ。最初は開いている。 */
  (function () {
    var KEY = 'fg2CalendarFilterClosed';
    var button = document.querySelector('.js-filter-toggle');
    var body = document.querySelector('.js-filter-body');
    if (!button || !body) return;
    function show(open) {
      body.hidden = !open;
      button.setAttribute('aria-expanded', String(open));
    }
    try { show(window.localStorage.getItem(KEY) !== '1'); } catch (e) { /* 覚えられないときは、開いたまま */ }
    button.addEventListener('click', function () {
      var open = body.hidden;
      show(open);
      try {
        if (open) window.localStorage.removeItem(KEY);
        else window.localStorage.setItem(KEY, '1');
      } catch (e) { /* この画面の中だけで開閉する */ }
    });
  })();

  /* ---- 月の画面：マスに入る数だけ帯を出し、残りは「その他 N 件」にする ----
     週の高さは CSS が画面の高さから決める。ここでは、その高さに何段入るかを数える。 */
  function fitWeek(week) {
    var bars = Array.prototype.slice.call(week.querySelectorAll('.app-calendar__bar'));
    var mores = week.querySelectorAll('.app-calendar__more');
    bars.forEach(function (bar) { bar.hidden = false; });
    mores.forEach(function (more) { more.hidden = true; });
    if (!bars.length) return;

    var dateHeight = Math.max.apply(null, Array.prototype.map.call(
      week.querySelectorAll('.app-calendar__date'), function (date) { return date.offsetHeight; }));
    var style = window.getComputedStyle(bars[0]);
    var laneHeight = bars[0].offsetHeight + parseFloat(style.marginTop) + parseFloat(style.marginBottom);
    // 「その他 N 件」は帯の1段と同じ高さで数える。低くても、この1段は残す
    var slots = Math.max(1, Math.floor((week.clientHeight - dateHeight) / laneHeight));

    var items = bars.map(function (bar) {
      var col = Number(bar.getAttribute('data-col'));
      var cols = [];
      for (var i = 0; i < Number(bar.getAttribute('data-span')); i += 1) cols.push(col + i);
      return { bar: bar, cols: cols, lane: Number(bar.getAttribute('data-lane')) };
    });
    var full = {};  // 「その他」を出す列
    function hides(item) {
      var limit = item.cols.some(function (c) { return full[c]; }) ? slots - 1 : slots;
      return item.lane >= limit;
    }
    // 複数日の帯を隠すと、かかる列すべてに「その他」の段が要る。列が増えなくなるまで数える
    var grew = true;
    while (grew) {
      grew = false;
      items.forEach(function (item) {
        if (!hides(item)) return;
        item.cols.forEach(function (c) {
          if (!full[c]) { full[c] = true; grew = true; }
        });
      });
    }
    var counts = {};
    items.forEach(function (item) {
      if (!hides(item)) return;
      item.bar.hidden = true;
      item.cols.forEach(function (c) { counts[c] = (counts[c] || 0) + 1; });
    });
    mores.forEach(function (more) {
      var count = counts[Number(more.getAttribute('data-col'))];
      if (!count) return;
      more.textContent = 'その他 ' + count + ' 件・・・';
      more.setAttribute('aria-label', more.getAttribute('data-date-label') + 'のその他' + count + '件を見る');
      more.style.gridRow = String(slots + 1);  // 日付の行の下の、最後の段
      more.hidden = false;
      // 列が狭いときは「・・・」を落として、件数が切れないようにする
      if (more.scrollWidth > more.clientWidth) more.textContent = 'その他 ' + count + ' 件';
    });
  }

  function fitMonth() {
    var calendar = document.querySelector('.app-calendar--month');
    if (!calendar || !calendar.getClientRects().length) return;  // 幅の狭い画面では表を出さない
    calendar.classList.add('is-fitted');
    calendar.querySelectorAll('.app-calendar__week--month').forEach(fitWeek);
  }

  if (scroller && window.ResizeObserver) {
    // 画面の高さが変わったら、件数を数え直す
    new ResizeObserver(function () { window.requestAnimationFrame(fitMonth); }).observe(scroller);
  }
  fitMonth();

  /* ---- 絞り込み：社員も相手先も、追加・外した時点で表に反映する ----
     選ぶダイアログは、閉じたとき（「決定」「閉じる」Esc）に反映する。名札や一覧の「×」は、押したとき。
     日付などのほかの条件は、同じフォームで一緒に送る。 */
  (function () {
    var form = document.querySelector('.js-calendar-filter');
    if (!form) return;
    var FOCUS_KEY = 'fg2FilterFocus';
    var byKeyboard = false;
    var sending = false;
    document.addEventListener('keydown', function () { byKeyboard = true; }, true);
    document.addEventListener('pointerdown', function () { byKeyboard = false; }, true);

    var statusSelect = form.querySelector('[name="task_status"]');

    function selection() {
      return Array.prototype.map.call(
        form.querySelectorAll('input[name="user"]:checked, input[name="person"]'),
        function (input) { return input.name + '=' + input.value; }).sort().join('&') +
        (statusSelect ? '&task_status=' + statusSelect.value : '');
    }
    var shown = selection();  // 今の表に出している選択

    function apply(kind) {
      if (sending || selection() === shown) return;
      sending = true;
      /* キーボードで操作した人は、読み直したあとも同じ所から続けられるようにする */
      try {
        if (byKeyboard) window.sessionStorage.setItem(FOCUS_KEY, kind);
      } catch (e) { /* 覚えられなくても、反映はする */ }
      pendingSaves().then(function () { form.requestSubmit(); });
    }

    var pickers = { staff: '.js-user-picker', person: '.js-person-picker' };
    var openers = {};
    Object.keys(pickers).forEach(function (kind) {
      var picker = form.querySelector(pickers[kind]);
      if (!picker) return;
      openers[kind] = picker.querySelector('[data-action="open-modal"]');
      picker.querySelector('.app-modal').addEventListener('app:modal-closed', function () { apply(kind); });
      picker.addEventListener('app:picker-removed', function () { apply(kind); });
    });
    if (statusSelect) {
      openers.status = statusSelect;
      statusSelect.addEventListener('change', function () { apply('status'); });
    }

    try {
      var kind = window.sessionStorage.getItem(FOCUS_KEY);
      if (openers[kind]) {
        window.sessionStorage.removeItem(FOCUS_KEY);
        var target = openers[kind];
        // 最後の相手を外すと欄は閉じて出るので、見出しへ
        if (!target.getClientRects().length && kind === 'person') target = form.querySelector('.js-person-toggle');
        // 狭い画面ではドロワーが閉じているので、開くボタンへ
        if (narrowSidebar.matches) target = document.querySelector('.app-topbar__menu-btn');
        target.focus();
      }
    } catch (e) { /* 何もしない */ }
  })();

  /* ---- サイドバーのカレンダーとタスクリスト ----
     チェック（表示・非表示）と順番は、利用者の設定。変えたらすぐ保存して、帯を取り直す。
     サイドバーはスマホのドロワーにも同じものがあるので、両方をそろえる。
     data-order-url がない一覧は、順番を入れ替えない（1つの画面で入れ替える一覧は1種類まで）。 */
  (function () {
    var sidebar = document.querySelector('.js-calendar-sidebar');
    if (!sidebar) return;
    var LIST = '.js-calendar-sidebar';
    var ROW = '.app-calendar-sidebar__row';
    var NAME = ROW + ' .app-calendar-sidebar__name';
    var sortable = document.querySelector(LIST + '[data-order-url]');
    var orderUrl = sortable && sortable.getAttribute('data-order-url');
    var sortField = sortable ? fieldOf(sortable) : '';
    var token = sidebar.querySelector('[name="csrfmiddlewaretoken"]').value;
    var queue = Promise.resolve();
    var waiting = 0;  // 保存の途中の数
    var latestOrder = 0;
    pendingSaves = function () { return queue; };
    var gate = createLeaveGate(function () { return waiting > 0; }, pendingSaves);

    function fieldOf(list) {  // 送るリストの項目名
      return list.getAttribute('data-field') || 'calendar';
    }

    function listsOf(field) {  // 同じ種類の一覧（サイドバーとドロワー）
      return Array.prototype.filter.call(document.querySelectorAll(LIST), function (list) {
        return fieldOf(list) === field;
      });
    }

    function rowId(row) {
      return row.querySelector('.js-calendar-toggle').value;
    }

    function rowIds(list) {
      return Array.prototype.map.call(list.querySelectorAll(ROW), rowId);
    }

    var savedIds = sortable ? rowIds(sortable) : [];

    function applyOrder(ids) {
      function position(id) { return ids.indexOf(id); }
      var focused = document.activeElement;
      listsOf(sortField).forEach(function (list) {
        var rows = Array.prototype.slice.call(list.querySelectorAll(ROW));
        if (!rows.length) return;
        var marker = rows[rows.length - 1].nextSibling;
        rows.sort(function (a, b) { return position(rowId(a)) - position(rowId(b)); })
          .forEach(function (row) { list.insertBefore(row, marker); });
      });
      /* 同じ順で並べる選択欄（タスクの一覧の絞り込み）。先頭の「指定なし」は動かさない。 */
      document.querySelectorAll('select[data-list-order="' + sortField + '"]').forEach(function (select) {
        ids.forEach(function (id) {
          var option = select.querySelector('option[value="' + id + '"]');
          if (option) select.appendChild(option);
        });
      });
      /* 行を入れ直すとフォーカスが外れるので、戻す。 */
      if (focused && focused !== document.activeElement && focused.closest(ROW)) focused.focus();
    }

    function showError(field, text) {
      listsOf(field).forEach(function (list) {
        var box = list.querySelector('.js-calendar-error');
        if (!box) {
          box = document.createElement('div');
          box.className = 'app-alert app-alert--danger js-calendar-error';
          box.setAttribute('role', 'alert');
          list.insertBefore(box, list.querySelector(ROW));
        }
        box.textContent = text;
        box.hidden = !text;
      });
    }

    /* 続けて操作しても送った順に保存されるように、前の保存を待つ。全部終わったら帯を取り直す。 */
    function save(field, url, data, done, failed) {
      data.append('csrfmiddlewaretoken', token);
      showError(field, '');
      waiting += 1;
      queue = queue.then(function () {
        return fetch(url, {
          method: 'POST',
          credentials: 'same-origin',
          keepalive: true,
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: data
        })
          .then(function (res) {
            if (!res.ok || res.redirected) throw new Error('HTTP ' + res.status);
            return res.json();
          })
          .then(done)
          .catch(function () {
            gate.cancel();  // 移らずに、保存できなかったことを知らせる
            failed();
            showError(field, '保存できませんでした。画面を読み直してから、もう一度お試しください。');
          })
          .then(function () {
            waiting -= 1;
            if (!waiting && !gate.waiting()) refreshBoard().catch(reloadKeepingScroll);
          });
      });
    }

    /* checked は今の表示、defaultChecked は保存できた状態。 */
    function toggles(id) {
      return document.querySelectorAll('.js-calendar-toggle[value="' + id + '"]');
    }

    document.addEventListener('change', function (e) {
      var box = e.target;
      if (!box.classList.contains('js-calendar-toggle')) return;
      var id = box.value;
      var checked = box.checked;
      var list = box.closest(LIST);
      var field = fieldOf(list);
      toggles(id).forEach(function (other) { other.checked = checked; });
      var data = new FormData();
      data.append(field, id);
      data.append('shown', checked ? '1' : '0');
      save(field, list.getAttribute('data-visibility-url'), data, function () {
        toggles(id).forEach(function (other) { other.defaultChecked = checked; });
      }, function () {
        toggles(id).forEach(function (other) { other.checked = other.defaultChecked; });
      });
    });
    // 押した内容が捨てられないように、チェックはここまでは押せない
    document.querySelectorAll('.js-calendar-toggle').forEach(function (box) { box.disabled = false; });

    function saveOrder(ids) {
      var number = ++latestOrder;
      var data = new FormData();
      ids.forEach(function (id) { data.append('order', id); });
      applyOrder(ids);
      save(sortField, orderUrl, data, function () {
        savedIds = ids;
      }, function () {
        if (number === latestOrder) applyOrder(savedIds);
      });
    }

    /* キーボード：行の中（チェック・設定アイコン）で Alt+上下キー。 */
    document.addEventListener('keydown', function (e) {
      if (!orderUrl || !e.altKey || e.ctrlKey || e.metaKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
      var row = e.target.closest && e.target.closest(ROW);
      if (!row) return;
      var list = row.closest(LIST);
      if (!list || !list.hasAttribute('data-order-url')) return;
      e.preventDefault();
      var ids = rowIds(list);
      var from = ids.indexOf(rowId(row));
      var to = from + (e.key === 'ArrowUp' ? -1 : 1);
      if (to < 0 || to >= ids.length) return;
      ids.splice(to, 0, ids.splice(from, 1)[0]);
      saveOrder(ids);
      var status = list.querySelector('.js-calendar-status');
      status.textContent = '「' + row.querySelector('.app-list-badge').textContent + '」を' + (to + 1) + '番目にしました';
    });

    /* ブラウザの「戻る」で戻ったときは、ほかの画面で変えた設定に合わせるために読み直す。 */
    window.addEventListener('pageshow', function (e) {
      if (e.persisted) reloadKeepingScroll();
    });

    /* 名前のドラッグで順番を入れ替える（マウスで操作する画面だけ）。 */
    if (!orderUrl || (window.matchMedia && window.matchMedia('(pointer: coarse)').matches)) return;
    var dragRow = null;
    var overRow = null;
    var dropAfter = false;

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

    document.querySelectorAll(LIST + '[data-order-url] ' + NAME).forEach(function (name) { name.draggable = true; });

    document.addEventListener('dragstart', function (e) {
      var name = e.target.closest && e.target.closest(NAME);
      if (!name || !name.closest(LIST + '[data-order-url]')) return;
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
      var current = rowIds(dragRow.parentNode);
      var next = current.slice();
      if (overRow && overRow !== dragRow) {
        next.splice(next.indexOf(rowId(dragRow)), 1);
        next.splice(next.indexOf(rowId(overRow)) + (dropAfter ? 1 : 0), 0, rowId(dragRow));
      }
      finishDrag();
      if (next.join() !== current.join()) saveOrder(next);
    });
    document.addEventListener('dragend', finishDrag);
  })();

  /* ---- 予約表のサイドバー：表示する施設 ----
     施設リストの表示・非表示は、利用者の表示設定に保存する。施設ごとの表示・非表示は Cookie に
     （表はサーバーが組み立てるので）、見出しの開閉は localStorage に覚える。
     サイドバーはスマホのドロワーにも同じものがあるので、両方をそろえる。 */
  (function () {
    var sidebar = document.querySelector('.js-facility-sidebar');
    if (!sidebar) return;
    var url = sidebar.getAttribute('data-visibility-url');
    var cookie = sidebar.getAttribute('data-cookie');
    var token = sidebar.querySelector('[name="csrfmiddlewaretoken"]').value;
    var CLOSED_KEY = 'fg2FacilityListsClosed';
    var queue = Promise.resolve();
    var waiting = 0;
    var gate = createLeaveGate(function () { return waiting > 0; }, function () { return queue; });

    function groups(id) {
      return document.querySelectorAll('.js-facility-group[data-list="' + id + '"]');
    }

    function facilityIds(group) {
      return Array.prototype.map.call(group.querySelectorAll('.js-facility-toggle'), function (box) { return box.value; });
    }

    function readHidden() {
      var found = document.cookie.split('; ').filter(function (part) { return part.indexOf(cookie + '=') === 0; })[0];
      return found ? found.slice(cookie.length + 1).split('.').filter(Boolean) : [];
    }

    function writeHidden(ids) {
      var age = ids.length ? 60 * 60 * 24 * 365 : 0;
      document.cookie = cookie + '=' + ids.join('.') + '; path=/facilities/; max-age=' + age + '; SameSite=Lax';
    }

    /* 施設リストの表示設定と、Cookie の内容を、チェックに反映する。 */
    function render() {
      var hidden = readHidden();
      document.querySelectorAll('.js-facility-group').forEach(function (group) {
        var listHidden = group.hasAttribute('data-hidden');
        var boxes = group.querySelectorAll('.js-facility-toggle');
        var shown = 0;
        boxes.forEach(function (box) {
          box.checked = !listHidden && hidden.indexOf(box.value) < 0;
          box.disabled = false;
          if (box.checked) shown += 1;
        });
        var all = group.querySelector('.js-facility-list-toggle');
        all.disabled = false;  // 押した内容が捨てられないように、ここまでは押せない
        all.checked = shown > 0 && shown === boxes.length;
        all.indeterminate = shown > 0 && shown < boxes.length;
      });
    }

    function showError(text) {
      document.querySelectorAll('.js-facility-sidebar').forEach(function (list) {
        var box = list.querySelector('.js-facility-error');
        if (!box) {
          box = document.createElement('div');
          box.className = 'app-alert app-alert--danger js-facility-error';
          box.setAttribute('role', 'alert');
          list.insertBefore(box, list.querySelector('.js-facility-group'));
        }
        box.textContent = text;
        box.hidden = !text;
      });
    }

    function refresh() {
      if (!waiting && !gate.waiting()) refreshBoard().catch(reloadKeepingScroll);
    }

    function setListHidden(id, hidden) {
      groups(id).forEach(function (group) { group.toggleAttribute('data-hidden', hidden); });
    }

    /* 施設リストの表示・非表示を保存する。続けて押しても、押した順に送る。 */
    function saveList(id, shown) {
      setListHidden(id, !shown);
      var data = new FormData();
      data.append('csrfmiddlewaretoken', token);
      data.append('facility_list', id);
      data.append('shown', shown ? '1' : '0');
      waiting += 1;
      queue = queue.then(function () {
        return fetch(url, {
          method: 'POST',
          credentials: 'same-origin',
          keepalive: true,
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          body: data
        })
          .then(function (res) {
            if (!res.ok || res.redirected) throw new Error('HTTP ' + res.status);
          })
          .catch(function () {
            gate.cancel();  // 移らずに、保存できなかったことを知らせる
            setListHidden(id, shown);
            render();
            showError('保存できませんでした。画面を読み直してから、もう一度お試しください。');
          })
          .then(function () {
            waiting -= 1;
            refresh();
          });
      });
    }

    document.addEventListener('change', function (e) {
      var box = e.target;
      var whole = box.classList.contains('js-facility-list-toggle');
      if (!whole && !box.classList.contains('js-facility-toggle')) return;
      var group = box.closest('.js-facility-group');
      var id = group.getAttribute('data-list');
      var ids = facilityIds(group);
      var listHidden = group.hasAttribute('data-hidden');
      var checked = box.checked;
      var hidden = readHidden();
      showError('');
      if (whole) {
        // 見出しのチェックは、リストの全部を出す・隠す。施設ごとの指定は消す
        hidden = hidden.filter(function (pk) { return ids.indexOf(pk) < 0; });
      } else if (listHidden) {
        // 隠しているリストで1つだけ選んだら、その施設だけを出す
        hidden = hidden.filter(function (pk) { return ids.indexOf(pk) < 0; })
          .concat(ids.filter(function (pk) { return pk !== box.value; }));
      } else {
        hidden = hidden.filter(function (pk) { return pk !== box.value; });
        if (!checked) hidden.push(box.value);
      }
      writeHidden(hidden);
      if (whole && checked === listHidden) saveList(id, checked);
      else if (!whole && listHidden) saveList(id, true);
      else if (!waiting) refresh();
      render();
    });

    /* 見出しの開閉。閉じたリストをブラウザに覚える（最初は開いている）。 */
    function readClosed() {
      try {
        return JSON.parse(window.localStorage.getItem(CLOSED_KEY)) || [];
      } catch (e) { return []; }
    }

    function showOpen(id, open) {
      groups(id).forEach(function (group) {
        group.querySelector('.js-facility-items').hidden = !open;
        group.querySelector('.js-facility-group-toggle').setAttribute('aria-expanded', String(open));
      });
    }

    document.addEventListener('click', function (e) {
      var button = e.target.closest('.js-facility-group-toggle');
      if (!button) return;
      var id = button.closest('.js-facility-group').getAttribute('data-list');
      var open = button.getAttribute('aria-expanded') !== 'true';
      showOpen(id, open);
      var closed = readClosed().filter(function (other) { return other !== id; });
      if (!open) closed.push(id);
      try { window.localStorage.setItem(CLOSED_KEY, JSON.stringify(closed)); } catch (err) { /* この画面の中だけで開閉する */ }
    });

    readClosed().forEach(function (id) { showOpen(id, false); });
    render();

    /* ブラウザの「戻る」で戻ったときは、ほかの画面で変えた設定に合わせるために読み直す。 */
    window.addEventListener('pageshow', function (e) {
      if (e.persisted) reloadKeepingScroll();
    });
  })();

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
    // 予定以外の画面（施設予約）では、文言を画面の側で指定する
    if (status === '404') return (config && config.getAttribute('data-not-found')) || '予定が見つかりません。画面を更新してください。';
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

  /* data-keeps-scroll のある中身（テンプレートの詳細）は、並べ替え・追加・削除などで入れ替えても、
     見ていた位置に戻す。縦は最初のカードを基準にするので、上に知らせが増えてもずれない。 */
  function rememberScroll(modal) {
    var body = windowBody(modal);
    var content = body.querySelector(':scope > [data-keeps-scroll]');
    if (!content) return;
    var card = content.querySelector('.app-card');
    var table = content.querySelector('.app-table-wrapper');
    modal.fg2Scroll = {
      key: content.getAttribute('data-keeps-scroll'),
      top: body.scrollTop,
      card: card.getBoundingClientRect().top - body.getBoundingClientRect().top,
      left: table ? table.scrollLeft : 0
    };
  }

  function restoreScroll(modal) {
    var body = windowBody(modal);
    var content = body.querySelector(':scope > [data-keeps-scroll]');
    var saved = modal.fg2Scroll;
    if (!content || !saved || saved.key !== content.getAttribute('data-keeps-scroll')) return;
    var table = content.querySelector('.app-table-wrapper');
    if (table) table.scrollLeft = saved.left;
    if (!saved.top) return;  // いちばん上にいたときは、そのまま（知らせが見える）
    var card = content.querySelector('.app-card');
    body.scrollTop = card.getBoundingClientRect().top - body.getBoundingClientRect().top - saved.card;
  }

  function fillWindow(modal, html, dirty) {
    rememberScroll(modal);
    closeNested(modal);
    if (modal.fg2Filled) pinWindow(modal);
    modal.fg2Filled = true;
    var body = windowBody(modal);
    body.innerHTML = html;
    var content = body.firstElementChild;
    /* 表のある中身は、広いウインドウで出す。前の中身の幅に固定されていても広げ、閉じるまで保つ */
    if (content && content.hasAttribute('data-window-wide')) modal.classList.add('app-modal--wide');
    if (content && content.getAttribute('data-detail-url')) {
      modal.fg2DetailUrl = content.getAttribute('data-detail-url');  // 入力をやめたときに戻る先
    }
    if (content && content.getAttribute('data-window-title')) {
      modal.querySelector('.app-modal__header h2').textContent = content.getAttribute('data-window-title');
    }
    placeWindowActions(modal);
    setDiscardWords(modal);
    if (window.initEventPickers) window.initEventPickers(body);
    setUpEventForm(body.querySelector('.js-event-form'));
    window.appModal.markClean(modal);
    if (dirty) modal.dataset.dirty = '1';
    body.scrollTop = 0;
    (body.querySelector('input[name="title"]') || modal.querySelector('[data-action="close-modal"]')).focus();
    restoreScroll(modal);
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

  var refreshCount = 0;  // 続けて取り直したときは、最後のものだけを使う

  function refreshBoard() {
    var mine = ++refreshCount;
    return fetch(window.location.href, { credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok || resp.redirected) throw new Error('HTTP ' + resp.status);
        return resp.text();
      })
      .then(function (html) {
        if (mine !== refreshCount) return;
        var next = new DOMParser().parseFromString(html, 'text/html');
        var replaced = false;
        ['.app-calendar-scroll', '.app-calendar-day', '.app-task-board'].forEach(function (selector) {
          var now = document.querySelector(selector);
          var fresh = next.querySelector(selector);
          if (!now || !fresh) return;
          now.className = fresh.className;
          now.innerHTML = fresh.innerHTML;
          replaced = true;
        });
        if (!replaced) throw new Error('no board');
        fitMonth();
        markDraggable();
      });
  }

  /* 編集・複製を保存できた：同じウインドウに保存後の詳細を出し、帯にも反映する。
     出せないとき（見られなくなったなど）は、画面を読み直す。 */
  function showSaved(modal, url) {
    modal.fg2Busy = true;
    window.appModal.markClean(modal);
    // 表だけを取り直すので、画面の上の知らせ（前の件名の登録メッセージなど）は自分で消す
    document.querySelectorAll('.app-main > .app-messages').forEach(function (box) { box.remove(); });
    requestWindow(url, {})
      .then(function (result) {
        if (result.html === undefined) throw new Error('no content');
        modal.fg2Busy = false;
        if (document.contains(modal)) fillWindow(modal, result.html);
        return refreshBoard().then(function () { stale = false; });
      })
      .catch(reloadKeepingScroll);
  }

  /* 小窓（参加者・関係者）で保存できた：同じ位置のまま中身を取り直し、後ろの表にも反映する。
     表を取り直せない画面（施設予約の一覧など）は、ウインドウを閉じたときに読み直す。 */
  function showPickerSaved(modal, pencilUrl) {
    var top = windowBody(modal).scrollTop;
    modal.fg2Busy = true;
    // 表だけを取り直すので、画面の上の知らせは自分で消す
    document.querySelectorAll('.app-main > .app-messages').forEach(function (box) { box.remove(); });
    requestWindow(modal.fg2DetailUrl, {})
      .then(function (result) {
        if (result.html === undefined) throw new Error('no content');
        modal.fg2Busy = false;
        if (!document.contains(modal)) { stale = true; return; }
        fillWindow(modal, result.html);
        var body = windowBody(modal);
        // 送れなかった知らせがあるときは、上のまま
        if (!body.querySelector('.app-alert--warning')) body.scrollTop = top;
        var pencil = modal.querySelector('[data-picker="' + pencilUrl + '"]');
        if (pencil) pencil.focus({ preventScroll: true });
        return refreshBoard().then(function () { stale = false; }, function () { stale = true; });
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
    modal.setAttribute('data-picker-host', '');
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
    modal.addEventListener('app:picker-saved', function (e) {
      showPickerSaved(modal, e.detail.url);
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
    // 詳細の中身が返る操作（担当者の変更・タスクの完了など）。閉じたときに画面を読み直す
    var forOwner = !!form.querySelector('[name="new_owner"]') || form.hasAttribute('data-keeps-window');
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
          result.html.indexOf('confirm_calendar_change') !== -1 ||
          result.html.indexOf('confirm_series') !== -1 ||
          result.html.indexOf('confirm_repeat') !== -1;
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

  /* 帯と「新規予定」はウインドウで開く。ウインドウの中の「編集」「複製」と、予約の詳細の予定名は、
     中身を入れ替える（ウインドウの取得先が画面と違うリンクは data-window-url に持つ）。 */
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
      if (current) switchWindow(current, link.getAttribute('data-window-url') || link.getAttribute('href'));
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
    if (target.hasAttribute('data-facility')) url.searchParams.set('facility', target.getAttribute('data-facility'));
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

  /* メニューから押す操作（タスクの完了など）。画面の送信と同じにして、この画面へ戻る。 */
  function postFromMenu(url) {
    var form = document.createElement('form');
    form.method = 'post';
    form.action = url;
    var values = {
      csrfmiddlewaretoken: document.querySelector('[name="csrfmiddlewaretoken"]').value,
      return_to: window.location.pathname + window.location.search
    };
    Object.keys(values).forEach(function (name) {
      var input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = values[name];
      form.appendChild(input);
    });
    document.body.appendChild(form);
    pendingSaves().then(function () {
      rememberBoardScroll();
      form.submit();
    });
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
      if (item.post) item.action = function () { postFromMenu(item.post); };
      /* disabled は押せない理由。矢印キーで選んで読めるように、ボタンのまま出す。 */
      var el = document.createElement(item.action || item.disabled ? 'button' : 'a');
      if (!item.action && !item.disabled) {
        el.href = item.url;
      } else {
        el.type = 'button';
        if (!item.disabled) {
          el.addEventListener('click', function () {
            closeMenu(false);
            item.action();
          });
        }
      }
      el.className = 'app-context-menu__item';
      el.setAttribute('role', 'menuitem');
      el.textContent = item.label;
      if (item.disabled) {
        el.setAttribute('aria-disabled', 'true');
        var note = document.createElement('span');
        note.className = 'app-context-menu__note';
        note.textContent = item.disabled;
        el.appendChild(note);
      }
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
        label: config.getAttribute('data-new-label') || '新規予定',
        action: function () { delete returnFocus.quickEventModal; openQuick(target); }
      });
    }
    var taskUrl = config.getAttribute('data-task-url');
    if (taskUrl) {
      var query = 'date=' + target.getAttribute('data-date');
      var rowUser = target.getAttribute('data-user');
      if (rowUser !== null) query += '&user=' + encodeURIComponent(rowUser);
      items.push({ label: '新規タスク', window: taskUrl + (taskUrl.indexOf('?') === -1 ? '?' : '&') + query });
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
      form.reset();  // 「メールで知らせる」は、毎回オフから
      var mailBox = form.querySelector('.js-mail-notify');
      mailBox.setAttribute('data-count', bar.getAttribute('data-mail-count') || '0');
      updateMailCount(mailBox);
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
