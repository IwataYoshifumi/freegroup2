(function () {
  const drawer = document.getElementById('drawer');
  const backdrop = document.querySelector('.app-backdrop');
  const userMenu = document.getElementById('userMenu');
  const appMenu = document.getElementById('appMenu');
  const modalBackdrop = document.querySelector('.app-modal-backdrop');
  const toast = document.querySelector('.app-toast');
  const loadingOverlay = document.querySelector('.app-loading-overlay');
  let activeModal = null;
  // モーダルの上に別のモーダルを重ねたとき、閉じたら下のモーダルに戻すための控え
  const modalStack = [];
  let toastTimer = null;

  function openDrawer() {
    if (!drawer || !backdrop) return;
    drawer.classList.add('is-open');
    backdrop.classList.add('is-open');
    // is-open と aria-hidden を同期（開いている間は支援技術にも公開）。
    drawer.setAttribute('aria-hidden', 'false');
  }

  function closeDrawer() {
    if (!drawer || !backdrop) return;
    drawer.classList.remove('is-open');
    backdrop.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
  }

  function toggleUserMenu() {
    if (!userMenu) return;
    userMenu.classList.toggle('is-open');
  }

  function closeUserMenu() {
    if (!userMenu) return;
    userMenu.classList.remove('is-open');
  }

  // ロゴ横の▼（横断ナビ）ドロップダウン。ユーザーメニューと同型（is-open トグル）。
  function toggleAppMenu() {
    if (!appMenu) return;
    appMenu.classList.toggle('is-open');
  }

  function closeAppMenu() {
    if (!appMenu) return;
    appMenu.classList.remove('is-open');
  }

  function toggleCollapsible(event, trigger) {
    const targetId = trigger.getAttribute('data-target');
    const panel = targetId ? document.getElementById(targetId) : trigger.closest('.app-collapsible');
    if (!panel) return;
    const isOpen = panel.classList.toggle('is-open');
    const icon = trigger.querySelector('.app-collapsible__icon');
    trigger.setAttribute('aria-expanded', String(isOpen));
    if (icon) icon.textContent = isOpen ? '▾' : '▸';
  }

  function toggleDrawerSection(event, trigger) {
    const section = trigger.closest('.app-drawer__section');
    if (!section) return;
    const isOpen = section.classList.toggle('is-open');
    const icon = section.querySelector('.app-drawer__section-icon');
    trigger.setAttribute('aria-expanded', String(isOpen));
    if (icon) icon.textContent = isOpen ? '▾' : '▸';
  }

  const SIDEBAR_COLLAPSED_STORAGE_KEY = 'fg2_accounts_sidebar_collapsed_v1';

  function readCollapsedSidebarKeys() {
    try {
      const raw = window.localStorage.getItem(SIDEBAR_COLLAPSED_STORAGE_KEY);
      if (!raw) return new Set();
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? new Set(parsed.map(String)) : new Set();
    } catch (e) {
      return new Set();
    }
  }

  function writeCollapsedSidebarKeys(keys) {
    try {
      window.localStorage.setItem(
        SIDEBAR_COLLAPSED_STORAGE_KEY,
        JSON.stringify(Array.from(keys))
      );
    } catch (e) {
      /* ignore storage errors */
    }
  }

  function applySidebarSectionState(sectionKey, isCollapsed) {
    const sections = document.querySelectorAll(
      '[data-sidebar-section="' + sectionKey + '"]'
    );
    sections.forEach(function (sec) {
      sec.classList.toggle('is-collapsed', isCollapsed);
      const btn = sec.querySelector('[data-action="toggle-sidebar-section"]');
      if (btn) btn.setAttribute('aria-expanded', String(!isCollapsed));
      const icon = sec.querySelector('.js-sidebar-toggle-icon');
      if (icon) icon.textContent = isCollapsed ? '▶' : '▼';
    });
  }

  function initGroupedSidebarSections() {
    const sections = document.querySelectorAll('[data-sidebar-section]');
    if (!sections.length) return;
    const collapsed = readCollapsedSidebarKeys();
    sections.forEach(function (sec) {
      const key = sec.getAttribute('data-sidebar-section');
      if (key) {
        applySidebarSectionState(key, collapsed.has(key));
      }
    });
  }

  function toggleSidebarSection(event, trigger) {
    const key = trigger.getAttribute('data-section-key');
    if (!key) return;
    const section = trigger.closest('[data-sidebar-section]');
    const nextCollapsed = section ? !section.classList.contains('is-collapsed') : false;
    const collapsed = readCollapsedSidebarKeys();
    if (nextCollapsed) {
      collapsed.add(key);
    } else {
      collapsed.delete(key);
    }
    writeCollapsedSidebarKeys(collapsed);
    applySidebarSectionState(key, nextCollapsed);
  }

  initGroupedSidebarSections();

  // モーダルウィンドウ自体の移動（ヘッダードラッグ）およびモーダル画像パン＆ズーム（内容ドラッグ・ホイール／ピンチ拡大縮小）制御
  /* ドラッグ中のパネル。移動した量は、パネルごとに data-pan-x / data-pan-y に持つ。
     位置は left / top で動かす（transform にすると、中に重ねて開くダイアログが、
     画面全体ではなくパネルの中に閉じ込められるため）。 */
  let draggedPanel = null;
  let panelStartX = 0;
  let panelStartY = 0;
  const narrowScreen = window.matchMedia ? window.matchMedia('(max-width: 640px)') : { matches: false };
  const panelSizes = window.ResizeObserver
    ? new ResizeObserver(function (entries) {
        entries.forEach(function (entry) { keepPanelInView(entry.target); });
      })
    : null;

  let zoomScale = 1.0;
  let imagePanX = 0;
  let imagePanY = 0;
  let isImageDragging = false;
  let imageStartX = 0;
  let imageStartY = 0;
  let initialPinchDist = 0;
  let initialPinchScale = 1.0;

  function resetModalTransforms(modalEl) {
    draggedPanel = null;

    zoomScale = 1.0;
    imagePanX = 0;
    imagePanY = 0;
    isImageDragging = false;

    if (!modalEl) return;
    const panel = modalEl.querySelector('.app-modal__panel');
    if (panel) {
      setPanelPan(panel, 0, 0);
    }

    const imgs = modalEl.querySelectorAll('.app-modal__body img, .js-image-zoom-img');
    imgs.forEach(function (img) {
      img.style.transform = 'translate(0px, 0px) scale(1)';
      img.style.cursor = 'grab';
    });
  }

  function panelPan(panel) {
    return { x: parseFloat(panel.dataset.panX) || 0, y: parseFloat(panel.dataset.panY) || 0 };
  }

  function setPanelPan(panel, x, y) {
    panel.dataset.panX = x;
    panel.dataset.panY = y;
    panel.style.position = x || y ? 'relative' : '';
    panel.style.left = x || y ? x + 'px' : '';
    panel.style.top = x || y ? y + 'px' : '';
  }

  /* パネル全体が画面の中に残る範囲に収める（画面の外へ出して戻せなくならないように）。
     画面より大きいときは、左上（タイトルの側）を画面に残す。 */
  function movePanel(panel, x, y) {
    const rect = panel.getBoundingClientRect();
    const pan = panelPan(panel);
    const left = rect.left - pan.x;
    const top = rect.top - pan.y;
    const maxX = window.innerWidth - left - rect.width;
    const maxY = window.innerHeight - top - rect.height;
    setPanelPan(panel,
      Math.round(Math.max(-left, Math.min(x, maxX))),
      Math.round(Math.max(-top, Math.min(y, maxY))));
  }

  /* 動かしたあとで画面や中身の大きさが変わっても、外へはみ出さないようにする。 */
  function keepPanelInView(panel) {
    const pan = panelPan(panel);
    if (!pan.x && !pan.y) return;
    if (narrowScreen.matches) setPanelPan(panel, 0, 0);
    else if (panel.getClientRects().length) movePanel(panel, pan.x, pan.y);
  }

  window.addEventListener('resize', function () {
    document.querySelectorAll('.app-modal__panel[data-pan-x]').forEach(keepPanelInView);
  });

  function applyImageTransform(img) {
    if (!img) return;
    img.style.transform = 'translate(' + imagePanX + 'px, ' + imagePanY + 'px) scale(' + zoomScale + ')';
    if (zoomScale > 1.0) {
      img.style.cursor = isImageDragging ? 'grabbing' : 'grab';
    } else {
      img.style.cursor = 'grab';
    }
  }

  function clampImagePan(img) {
    if (!img || zoomScale <= 1.0) {
      imagePanX = 0;
      imagePanY = 0;
      return;
    }
    const rect = img.getBoundingClientRect();
    const parent = img.parentElement;
    if (!parent) return;
    const parentRect = parent.getBoundingClientRect();

    const unscaledW = rect.width / zoomScale;
    const unscaledH = rect.height / zoomScale;

    const maxPanX = Math.max((unscaledW * (zoomScale - 1)) / 2, (unscaledW * zoomScale - parentRect.width) / 2);
    const maxPanY = Math.max((unscaledH * (zoomScale - 1)) / 2, (unscaledH * zoomScale - parentRect.height) / 2);

    imagePanX = Math.min(Math.max(imagePanX, -maxPanX), maxPanX);
    imagePanY = Math.min(Math.max(imagePanY, -maxPanY), maxPanY);
  }

  function getActiveModalImage(event) {
    if (!activeModal) return null;
    if (event && event.target) {
      const img = event.target.closest('.app-modal__body img, .js-image-zoom-img');
      if (img) return img;
    }
    return activeModal.querySelector('.app-modal__body img, .js-image-zoom-img');
  }

  function openModal(event, trigger) {
    const targetId = trigger ? trigger.getAttribute('data-target') : null;
    const modal = targetId ? document.getElementById(targetId) : null;
    if (!modal || !modalBackdrop) return;

    if (trigger) {
      const imgUrl = trigger.getAttribute('data-image-url') || (trigger.tagName === 'IMG' ? trigger.getAttribute('src') : null);
      if (imgUrl) {
        const commonImg = modal.querySelector('#commonImageModalImg');
        if (commonImg) {
          commonImg.src = imgUrl;
        }
      }
    }

    showModal(modal);
  }

  function showModal(modal) {
    if (!modalBackdrop) return;
    if (activeModal && activeModal !== modal && !activeModal.hidden) {
      modalStack.push(activeModal);
    }
    activeModal = modal;
    modalBackdrop.hidden = false;
    modal.hidden = false;
    /* あとから開いたものが上（HTML の中の並びに左右されないように）。 */
    modal.style.zIndex = modalStack.length ? 'calc(var(--app-z-modal) + ' + modalStack.length + ')' : '';
    resetModalTransforms(modal);
    if (modal.hasAttribute('data-confirm-unsaved')) markModalClean(modal);

    /* 隠し入力などには focus できないので、実際に移れる最初の部品へ移す。 */
    const firstFocus = findTabbable(modal)[0];
    if (firstFocus) firstFocus.focus();
  }

  /* ---- 保存していない入力 ----
     data-confirm-unsaved を付けたダイアログは、入力を変えたまま閉じようとすると確認を出す。
     中身をあとから差し込んだときは、差し込んだあとで markClean を呼んで基準を取り直す。 */
  function formState(form) {
    const skip = ['csrfmiddlewaretoken', 'back_stack', 'next'];
    const parts = [];
    new FormData(form).forEach(function (value, name) {
      if (skip.indexOf(name) !== -1) return;
      const text = typeof value === 'string' ? value : (value.name ? value.name + ':' + value.size : '');
      parts.push(name + '=' + text);
    });
    return parts.join('\n');
  }

  function markFormClean(form) {
    form.fg2CleanState = formState(form);
  }

  function markModalClean(modal) {
    delete modal.dataset.dirty;
    modal.querySelectorAll('form').forEach(markFormClean);
  }

  function isModalDirty(modal) {
    if (modal.dataset.dirty) return true;
    return Array.from(modal.querySelectorAll('form')).some(function (form) {
      return form.fg2CleanState !== undefined && form.fg2CleanState !== formState(form);
    });
  }

  let discardModal = null;
  let discardTarget = null;

  function askDiscard(modal) {
    if (!discardModal) {
      discardModal = document.createElement('div');
      discardModal.className = 'app-modal';
      discardModal.id = 'appDiscardModal';
      discardModal.hidden = true;
      discardModal.setAttribute('role', 'alertdialog');
      discardModal.setAttribute('aria-modal', 'true');
      discardModal.setAttribute('aria-labelledby', 'appDiscardModalTitle');
      discardModal.innerHTML =
        '<div class="app-modal__panel" style="width:min(440px, 100%);">' +
        '<div class="app-modal__header"><h2 id="appDiscardModalTitle">入力を破棄しますか？</h2></div>' +
        '<div class="app-modal__body"><p style="margin:0;"></p></div>' +
        '<div class="app-modal__footer">' +
        '<button type="button" class="app-btn app-btn--secondary" data-action="close-modal">入力に戻る</button>' +
        '<button type="button" class="app-btn app-btn--danger" data-action="discard-modal"></button>' +
        '</div></div>';
    }
    /* 閉じたあとの動きが違うダイアログは、data-discard-label / data-discard-message で言い方を変える。 */
    discardModal.querySelector('.app-modal__body p').textContent =
      modal.getAttribute('data-discard-message') || '保存していない入力があります。閉じると、入力は失われます。';
    discardModal.querySelector('[data-action="discard-modal"]').textContent =
      modal.getAttribute('data-discard-label') || '破棄して閉じる';
    document.body.appendChild(discardModal);
    discardTarget = modal;
    showModal(discardModal);
  }

  function discardAndClose() {
    const target = discardTarget;
    discardTarget = null;
    dismissModal(discardModal);
    if (!target) return;
    target.querySelectorAll('form').forEach(function (form) { form.reset(); });
    delete target.dataset.dirty;
    closeByUser(target);
  }

  let unloadAllowed = false;
  window.addEventListener('beforeunload', function (event) {
    if (unloadAllowed) return;
    const dirty = Array.from(document.querySelectorAll('.app-modal[data-confirm-unsaved]')).some(function (modal) {
      return !modal.hidden && isModalDirty(modal);
    });
    if (dirty) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  /* ダイアログの中で Tab で移れる部品（画面に出ているものだけ、並びの順）。 */
  function findTabbable(root) {
    const selector = 'a[href], area[href], button, input, select, textarea, summary, iframe, [tabindex], [contenteditable="true"]';
    const items = Array.from(root.querySelectorAll(selector)).filter(function (el) {
      return !el.disabled && el.type !== 'hidden' && el.tabIndex >= 0 && isShown(el);
    });
    /* ラジオボタンは、選ばれているものが 1 つの止まり先になる。 */
    return items.filter(function (el) {
      if (el.type !== 'radio' || el.checked || !el.name) return true;
      return !items.some(function (other) {
        return other.type === 'radio' && other.name === el.name && other.form === el.form && other.checked;
      });
    });
  }

  function isShown(el) {
    return el.getClientRects().length > 0 && window.getComputedStyle(el).visibility !== 'hidden';
  }

  /* 開いているダイアログ。画面ごとの JS が直接開くものもあるので、見えているものを調べる。 */
  function findTopModal() {
    if (activeModal && isShown(activeModal)) return activeModal;
    const shown = Array.from(document.querySelectorAll('.app-modal')).filter(isShown);
    return shown.length ? shown[shown.length - 1] : null;
  }

  /* Tab が後ろの画面へ抜けないように、ダイアログの中を回す。 */
  function keepTabInModal(event) {
    if (event.key !== 'Tab' || event.defaultPrevented) return;
    const modal = findTopModal();
    if (!modal) return;
    const items = findTabbable(modal);
    if (!items.length) {
      event.preventDefault();
      return;
    }
    const current = document.activeElement;
    const first = items[0];
    const last = items[items.length - 1];
    let next = null;
    if (!modal.contains(current)) {
      next = event.shiftKey ? last : first;
    } else if (event.shiftKey) {
      const hasBefore = items.some(function (el) {
        return el !== current && (current.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_PRECEDING);
      });
      if (!hasBefore) next = last;
    } else {
      const hasAfter = items.some(function (el) {
        return el !== current && (current.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
      });
      if (!hasAfter) next = first;
    }
    if (next) {
      event.preventDefault();
      next.focus();
    }
  }
  document.addEventListener('keydown', keepTabInModal);

  /* 一番上のダイアログを閉じる（閉じるボタン・背景・Esc）。 */
  function closeModal() {
    if (activeModal && activeModal.hasAttribute('data-confirm-unsaved') && isModalDirty(activeModal)) {
      askDiscard(activeModal);
      return;
    }
    if (activeModal) {
      closeByUser(activeModal);
    } else if (modalBackdrop) {
      modalBackdrop.hidden = true;
    }
  }

  /* 閉じるボタン・背景・Esc で閉じる直前に知らせる。画面ごとの JS が preventDefault すると閉じない。 */
  function closeByUser(modal) {
    if (modal.dispatchEvent(new CustomEvent('app:modal-closing', { cancelable: true }))) dismissModal(modal);
  }

  /* 指定したダイアログを、確認を出さずに閉じる（保存できたあとなど）。 */
  function dismissModal(modal) {
    resetModalTransforms(modal);
    modal.hidden = true;
    const index = modalStack.indexOf(modal);
    if (index !== -1) modalStack.splice(index, 1);
    if (activeModal === modal) activeModal = null;
    while (modalStack.length && !activeModal) {
      const below = modalStack.pop();
      if (!below.hidden) activeModal = below;
    }
    if (modalBackdrop) modalBackdrop.hidden = !activeModal;
    modal.dispatchEvent(new CustomEvent('app:modal-closed'));
  }

  /* 画面ごとの JS から使う入口。 */
  window.appModal = {
    open: showModal,
    dismiss: dismissModal,
    markClean: markModalClean,
    markFormClean: markFormClean,
    isDirty: isModalDirty,
    allowUnload: function () { unloadAllowed = true; }
  };

  /* ステップ3b：data-preview-url から HTML フラグメントを取得し #previewModal の
     body に流し込んで開く。閉じる動作は既存 closeModal (Escape / 背景 / 閉じるボタン) と共有。 */
  function openPreviewModal(event, trigger) {
    const url = trigger.getAttribute('data-preview-url');
    if (!url) return;
    const modal = document.getElementById('previewModal');
    if (!modal || !modalBackdrop) return;
    const body = modal.querySelector('.app-modal__body');
    if (!body) return;

    /* モーダルを先に表示（既存 openModal の挙動を踏襲、AJAX 中はローディングを見せる） */
    body.innerHTML = '<p>読み込み中…</p>';
    activeModal = modal;
    modalBackdrop.hidden = false;
    modal.hidden = false;

    /* AJAX で HTML フラグメント取得（同一オリジン GET、CSRF トークン不要）。
       LoginRequiredMixin の認証維持のため credentials を同一オリジンに。 */
    fetch(url, { credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.text();
      })
      .then(function (html) {
        body.innerHTML = html;
      })
      .catch(function () {
        body.innerHTML = '<p>読み込みに失敗しました。</p>';
      });
  }

  function showToast() {
    if (!toast) return;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toast.hidden = true;
    }, 2400);
  }

  function toggleLoading() {
    if (!loadingOverlay) return;
    loadingOverlay.hidden = !loadingOverlay.hidden;
  }

  function copyToClipboard(event, trigger) {
    const targetId = trigger.getAttribute('data-target');
    const el = targetId ? document.getElementById(targetId) : null;
    if (!el) return;
    const original = trigger.textContent;
    function say(text) {
      trigger.textContent = text;
      setTimeout(function () { trigger.textContent = original; }, 2000);
    }
    // http の画面などでは clipboard が使えないので、文字を選んでコピーする
    function copySelection() {
      const range = document.createRange();
      range.selectNodeContents(el);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      let copied = false;
      try { copied = document.execCommand('copy'); } catch (e) { copied = false; }
      say(copied ? 'コピーしました' : '選択しました。コピーしてください');
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(el.textContent).then(function () { say('コピーしました'); }, copySelection);
    } else {
      copySelection();
    }
  }

  const actions = {
    'toggle-drawer': openDrawer,
    'close-drawer': closeDrawer,
    'toggle-user-menu': toggleUserMenu,
    'toggle-app-menu': toggleAppMenu,
    'toggle-collapsible': toggleCollapsible,
    'toggle-drawer-section': toggleDrawerSection,
    'toggle-sidebar-section': toggleSidebarSection,
    'open-modal': openModal,
    'close-modal': closeModal,
    'discard-modal': discardAndClose,
    'open-preview-modal': openPreviewModal,
    'show-toast': showToast,
    'toggle-loading': toggleLoading,
    'copy-to-clipboard': copyToClipboard
  };

  document.addEventListener('click', function (event) {
    const trigger = event.target.closest('[data-action]');
    const action = trigger ? trigger.getAttribute('data-action') : null;
    if (action && actions[action]) {
      actions[action](event, trigger);
    }

    /* .app-modal 自身（panel の外、余白部分）クリックで閉じる。
       .app-modal-backdrop に data-action="close-modal" を付けても、CSS で
       .app-modal が backdrop より上の z-index なので背景クリックが backdrop に届かない。
       event.target が .app-modal 自身（panel やその子要素ではない、modal の余白）
       のときのみ closeModal を呼ぶ。 */
    /* パネルの中で押して余白で離した（文字の選択など）ときは、閉じない。 */
    /* data-keep-open-outside を付けたダイアログは、外を押しても閉じない（閉じるボタンと Esc では閉じる）。 */
    if (event.target.classList && event.target.classList.contains('app-modal') && pressedOn === event.target
        && !event.target.hasAttribute('data-keep-open-outside')) {
      closeModal();
    }

    if (!event.target.closest('.app-user-menu')) {
      closeUserMenu();
    }

    if (!event.target.closest('.app-app-menu')) {
      closeAppMenu();
    }
  });

  /* ファイルを落とす枠（.attachment-dropzone）：Tab で移り、Enter・Space でファイルを選ぶ。
     枠を押したときの動き（ファイルを選ぶ画面を開く）は、画面ごとの JS が持つ。 */
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const zone = event.target;
    if (!zone.classList || !zone.classList.contains('attachment-dropzone')) return;
    event.preventDefault();
    zone.click();
  });

  let pressedOn = null;
  document.addEventListener('pointerdown', function (event) { pressedOn = event.target; }, true);

  document.addEventListener('keydown', function (event) {
    /* 日本語の変換中の Esc と、部品が自分で使った Esc では閉じない。 */
    if (event.key === 'Escape' && !event.isComposing && !event.defaultPrevented) {
      closeDrawer();
      closeUserMenu();
      closeAppMenu();
      closeModal();
    }
  });

  // ブラウザ標準の名刺画像ネイティブドラッグ＆ドロップ動作を無効化（ポインタードラッグ優先）
  document.addEventListener('dragstart', function (e) {
    if (e.target && e.target.closest && e.target.closest('.app-modal img, .js-image-zoom-img')) {
      e.preventDefault();
    }
  });

  // モーダルウィンドウドラッグ（ヘッダー指定）および画像パン（内容ポインタードラッグ）
  document.addEventListener('pointerdown', function (e) {
    // ヘッダー部分をクリック・ドラッグした場合：モーダルウィンドウ枠（.app-modal__panel）を移動。
    // 画面ごとの JS が直接開いたダイアログも動かせるように、押した場所から対象を決める。
    // 画像比較モーダルは独自のドラッグがあるので除く。幅の狭い画面では動かさない。
    const header = e.target.closest('.app-modal__header');
    const owner = header && header.closest('.app-modal');
    if (owner && owner.id !== 'review-img-modal-compare') {
      if (e.button !== 0 || narrowScreen.matches || e.target.closest('button, a, input, select, textarea')) return;
      const panel = header.closest('.app-modal__panel');
      if (panel) {
        const pan = panelPan(panel);
        draggedPanel = panel;
        panelStartX = e.clientX - pan.x;
        panelStartY = e.clientY - pan.y;
        if (panelSizes) panelSizes.observe(panel);
        try { panel.setPointerCapture(e.pointerId); } catch (err) {}
      }
      return;
    }

    if (!activeModal) return;
    // 手動切り出しモーダル・画像比較モーダルは除外（独自のドラッグロジックがあるため）
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    // 画像部分をクリック・ドラッグした場合：画像の中身をパン（拡大時移動）
    const img = e.target.closest('.app-modal__body img, .js-image-zoom-img');
    if (img && activeModal.contains(img)) {
      isImageDragging = true;
      imageStartX = e.clientX - imagePanX;
      imageStartY = e.clientY - imagePanY;
      try { img.setPointerCapture(e.pointerId); } catch (err) {}
    }
  });

  document.addEventListener('pointermove', function (e) {
    if (draggedPanel) {
      movePanel(draggedPanel, e.clientX - panelStartX, e.clientY - panelStartY);
      return;
    }
    if (!activeModal) return;
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    if (isImageDragging) {
      const img = activeModal.querySelector('.app-modal__body img, .js-image-zoom-img');
      if (img) {
        imagePanX = e.clientX - imageStartX;
        imagePanY = e.clientY - imageStartY;
        clampImagePan(img);
        applyImageTransform(img);
      }
    }
  });

  document.addEventListener('pointerup', function (e) {
    if (draggedPanel) {
      try { draggedPanel.releasePointerCapture(e.pointerId); } catch (err) {}
      draggedPanel = null;
      return;
    }
    if (!activeModal) return;
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    if (isImageDragging && activeModal) {
      isImageDragging = false;
      const img = activeModal.querySelector('.app-modal__body img, .js-image-zoom-img');
      if (img) {
        try { img.releasePointerCapture(e.pointerId); } catch (err) {}
        applyImageTransform(img);
      }
    }
  });

  document.addEventListener('pointercancel', function () {
    draggedPanel = null;
    isImageDragging = false;
  });

  // マウスホイールズーム
  document.addEventListener('wheel', function (e) {
    if (!activeModal) return;
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    const img = e.target.closest('.app-modal__body img, .js-image-zoom-img');
    if (!img) return;

    e.preventDefault();
    const zoomDelta = e.deltaY < 0 ? 0.25 : -0.25;
    let newScale = zoomScale + zoomDelta;
    newScale = Math.min(Math.max(newScale, 1.0), 5.0);

    if (newScale === 1.0) {
      imagePanX = 0;
      imagePanY = 0;
    }
    zoomScale = newScale;
    clampImagePan(img);
    applyImageTransform(img);
  }, { passive: false });

  // ダブルクリック切替
  document.addEventListener('dblclick', function (e) {
    if (!activeModal) return;
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    const img = e.target.closest('.app-modal__body img, .js-image-zoom-img');
    if (!img) return;

    if (zoomScale > 1.0) {
      zoomScale = 1.0;
      imagePanX = 0;
      imagePanY = 0;
    } else {
      zoomScale = 2.5;
    }
    applyImageTransform(img);
  });

  // ピンチズーム
  document.addEventListener('touchstart', function (e) {
    if (!activeModal) return;
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    const img = e.target.closest('.app-modal__body img, .js-image-zoom-img');
    if (!img) return;

    if (e.touches.length === 2) {
      isImageDragging = false;
      initialPinchDist = Math.hypot(
        e.touches[0].clientX - e.touches[1].clientX,
        e.touches[0].clientY - e.touches[1].clientY
      );
      initialPinchScale = zoomScale;
    }
  }, { passive: true });

  document.addEventListener('touchmove', function (e) {
    if (!activeModal) return;
    if (activeModal.id === 'manualCropModal' || activeModal.id === 'review-img-modal-compare') return;

    const img = activeModal.querySelector('.app-modal__body img, .js-image-zoom-img');
    if (!img) return;

    if (e.touches.length === 2 && initialPinchDist > 0) {
      const dist = Math.hypot(
        e.touches[0].clientX - e.touches[1].clientX,
        e.touches[0].clientY - e.touches[1].clientY
      );
      let newScale = initialPinchScale * (dist / initialPinchDist);
      zoomScale = Math.min(Math.max(newScale, 1.0), 5.0);
      if (zoomScale === 1.0) {
        panX = 0;
        panY = 0;
      }
      clampPan(img);
      applyTransform(img);
    }
  }, { passive: true });

  document.addEventListener('touchend', function () {
    if (activeModal) {
      isDragging = false;
      initialPinchDist = 0;
      const img = getActiveModalImage();
      if (img) applyTransform(img);
    }
  });
})();

/* パーミッション一覧：アプリ▼・対象モデル▼（各複数選択）＋テキストの即時フィルタ。該当ページのみ動作。
   表示は appOk && ctOk && textOk。▼開閉はユーザーメニュー同型（is-open トグル／外側・Escapeで閉じる／
   内部チェック操作では閉じない）。開閉は .app-filter-menu 単位に一般化しアプリ▼・モデル▼で共用。 */
(function () {
  const table = document.getElementById('permTable');
  if (!table) return;
  const textInput = document.querySelector('.js-perm-filter-text');
  const appChecks = Array.prototype.slice.call(document.querySelectorAll('.js-perm-app-check'));
  const ctChecks = Array.prototype.slice.call(document.querySelectorAll('.js-perm-ct-check'));
  const rows = Array.prototype.slice.call(table.querySelectorAll('.js-perm-row'));
  const appCountEl = document.querySelector('.js-perm-app-count');
  const ctCountEl = document.querySelector('.js-perm-ct-count');
  const emptyEl = document.querySelector('.js-perm-empty');
  const menus = Array.prototype.slice.call(document.querySelectorAll('.app-filter-menu'));

  function checkedSet(checks, countEl) {
    const set = {};
    let n = 0;
    checks.forEach(function (c) { if (c.checked) { set[c.value] = true; n++; } });
    if (countEl) countEl.textContent = String(n);
    return set;
  }

  function applyFilter() {
    const text = (textInput ? textInput.value : '').trim().toLowerCase();
    const checkedApps = checkedSet(appChecks, appCountEl);
    const checkedCts = checkedSet(ctChecks, ctCountEl);
    let visible = 0;
    rows.forEach(function (row) {
      const appOk = checkedApps[row.getAttribute('data-app')] === true;
      const ctOk = checkedCts[row.getAttribute('data-ct')] === true;
      const search = row.getAttribute('data-search') || '';
      const textOk = !text || search.indexOf(text) !== -1;
      const show = appOk && ctOk && textOk;
      row.hidden = !show;
      if (show) visible++;
    });
    if (emptyEl) emptyEl.hidden = visible !== 0;
  }

  function closeAllMenus(except) {
    menus.forEach(function (m) { if (m !== except) m.classList.remove('is-open'); });
  }
  menus.forEach(function (menu) {
    const toggle = menu.querySelector('button[aria-haspopup]');
    if (!toggle) return;
    toggle.addEventListener('click', function (event) {
      // 外側クリッククローズに即座に拾われないよう伝播を止める。
      event.stopPropagation();
      const willOpen = !menu.classList.contains('is-open');
      closeAllMenus(menu);
      menu.classList.toggle('is-open', willOpen);
    });
  });
  document.addEventListener('click', function (event) {
    // ドロップダウン内（チェックボックス含む）クリックでは閉じない。
    if (!event.target.closest('.app-filter-menu')) closeAllMenus(null);
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') closeAllMenus(null);
  });

  if (textInput) textInput.addEventListener('input', applyFilter);
  appChecks.forEach(function (c) { c.addEventListener('change', applyFilter); });
  ctChecks.forEach(function (c) { c.addEventListener('change', applyFilter); });
  applyFilter();
})();

/* ツールチップ。テーブルのoverflowに邪魔されないようbody直下に表示する。
   マウスを乗せて出すのは PC だけ。説明の「ⓘ」（.js-info-tip）は、キーボードで選んだときと押したときにも出す。 */
(function () {
  const canHover = window.matchMedia && window.matchMedia('(hover: hover)').matches;

  let tooltip = null;
  let owner = null;

  function removeTooltip() {
    if (tooltip) {
      tooltip.remove();
      tooltip = null;
    }
    owner = null;
  }

  function isInfoOpen() {
    return !!owner && owner.classList.contains('js-info-tip');
  }

  function showTooltip(target) {
    const text = target.getAttribute('data-tooltip');
    if (!text) return;
    removeTooltip();
    tooltip = document.createElement('div');
    tooltip.className = 'app-floating-tooltip';
    if (target.classList.contains('js-info-tip')) tooltip.classList.add('app-floating-tooltip--info');
    tooltip.textContent = text;
    document.body.appendChild(tooltip);
    owner = target;
    const rect = target.getBoundingClientRect();
    const tipRect = tooltip.getBoundingClientRect();
    let left = rect.left;
    let top = rect.top - tipRect.height - 8;
    if (left + tipRect.width > window.innerWidth - 12) left = window.innerWidth - tipRect.width - 12;
    if (left < 12) left = 12;
    if (top < 12) top = rect.bottom + 8;
    tooltip.style.left = left + 'px';
    tooltip.style.top = top + 'px';
  }

  if (canHover) {
    document.addEventListener('mouseover', function (event) {
      const target = event.target.closest('[data-tooltip]');
      if (target) showTooltip(target);
    });

    document.addEventListener('mouseout', function (event) {
      if (event.target.closest('[data-tooltip]')) removeTooltip();
    });
  }

  function infoTipOf(event) {
    return event.target.closest ? event.target.closest('.js-info-tip') : null;
  }

  document.addEventListener('focusin', function (event) {
    const tip = infoTipOf(event);
    if (tip) showTooltip(tip);
  });
  document.addEventListener('focusout', function (event) {
    if (infoTipOf(event)) removeTooltip();
  });
  /* 指で押したときは、フォーカスが移らない端末があるので、押したことでも出す。ほかを押すと消える。 */
  document.addEventListener('click', function (event) {
    const tip = infoTipOf(event);
    if (tip) showTooltip(tip);
    else if (isInfoOpen()) removeTooltip();
  });
  /* 説明が出ている間の Esc は、説明だけを消す（ウインドウは閉じない）。 */
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape' || event.isComposing || !isInfoOpen()) return;
    event.preventDefault();
    removeTooltip();
  }, true);

  /* overflow:scroll要素内も拾いやすいよう、windowではなくdocumentのキャプチャフェーズで監視する。
     キーボードで「ⓘ」へ移ったときに画面が送られた場合は、消さずに位置を合わせ直す。 */
  document.addEventListener('scroll', function () {
    if (isInfoOpen() && document.activeElement === owner) showTooltip(owner);
    else removeTooltip();
  }, true);
  window.addEventListener('resize', removeTooltip);
})();

(function () {
  /* 日付・時刻の整形はあくまで入力補助。実在する日付・時刻かどうかの最終バリデーションはDjango Form側で行う。 */
  function formatDateValue(value) {
    const raw = value.replace(/\D/g, '');
    if (raw.length === 8) return `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}`;
    return value;
  }

  function formatTimeValue(value) {
    const raw = value.replace(/\D/g, '');
    if (raw.length === 4) return `${raw.slice(0, 2)}:${raw.slice(2, 4)}`;
    return value;
  }

  function formatDateTimeValue(value) {
    const raw = value.replace(/\D/g, '');
    if (raw.length === 12) {
      return `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)} ${raw.slice(8, 10)}:${raw.slice(10, 12)}`;
    }
    return value;
  }

  const formatters = [
    ['.js-date-text', formatDateValue],
    ['.js-time-text', formatTimeValue],
    ['.js-datetime-text', formatDateTimeValue]
  ];

  formatters.forEach(([selector, formatter]) => {
    document.querySelectorAll(selector).forEach((input) => {
      input.addEventListener('focus', () => {
        setTimeout(() => input.select(), 0);
      });
      input.addEventListener('blur', () => {
        input.value = formatter(input.value);
      });
    });
  });
})();

/* flatpickrより後にこのapp.jsを読み込むこと。CDN失敗時は通常のTextInputとして動作する。 */
(function () {
  if (!window.flatpickr) return;

  const locale = window.flatpickr.l10ns && window.flatpickr.l10ns.ja ? window.flatpickr.l10ns.ja : undefined;

  window.flatpickr('.js-flatpickr-date', {
    dateFormat: 'Y-m-d',
    allowInput: true,
    locale
  });

  window.flatpickr('.js-flatpickr-time', {
    enableTime: true,
    noCalendar: true,
    dateFormat: 'H:i',
    time_24hr: true,
    allowInput: true,
    locale
  });

  window.flatpickr('.js-flatpickr-datetime', {
    enableTime: true,
    dateFormat: 'Y-m-d H:i',
    time_24hr: true,
    allowInput: true,
    locale
  });
})();

/* ============================================================
 * D-3d-1 + D-3d-6: 共通 AJAX ヘルパー（CSRF + fetch ラッパー + toast 通知）
 *
 * window.appAjax 名前空間で公開：
 *   - window.appAjax.postJson(url, payload) → Promise<{ok, status, data}>
 *   - window.appAjax.showToastMessage(message) → void
 *
 * 既存 showToast() は引数なしで textContent を書き換えない仕様のため、
 * メッセージ付き表示の独自関数を本ブロック内で実装する（既存ブロックは触らない）。
 * ============================================================ */
(function () {
  function getCookie(name) {
    if (!document.cookie) return null;
    const cookies = document.cookie.split(';');
    for (let i = 0; i < cookies.length; i++) {
      const cookie = cookies[i].trim();
      if (cookie.substring(0, name.length + 1) === name + '=') {
        return decodeURIComponent(cookie.substring(name.length + 1));
      }
    }
    return null;
  }

  let toastTimer = null;
  function showToastMessage(message) {
    const toast = document.querySelector('.app-toast');
    if (!toast) return;
    toast.textContent = message || '';
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toast.hidden = true;
    }, 2400);
  }

  function errorMessageForStatus(status) {
    if (status === 400) return '入力内容に問題があります';
    if (status === 403) return 'この項目は編集できません';
    if (status === 404) return 'データが見つかりません';
    if (status >= 500 && status < 600) return 'サーバーエラーが発生しました';
    if (status === 0) return '通信エラーが発生しました';
    return 'エラーが発生しました';
  }

  function postJson(url, payload) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken') || ''
      },
      body: JSON.stringify(payload)
    }).then(function (response) {
      const status = response.status;
      return response.json().then(
        function (data) {
          const success = response.ok && data && data.success === true;
          if (!success) {
            showToastMessage(errorMessageForStatus(status));
            return { ok: false, status: status, data: data };
          }
          return { ok: true, status: status, data: data };
        },
        function () {
          /* JSON パース失敗 */
          showToastMessage(errorMessageForStatus(0));
          return { ok: false, status: 0, data: null };
        }
      );
    }, function () {
      /* ネットワークエラー */
      showToastMessage(errorMessageForStatus(0));
      return { ok: false, status: 0, data: null };
    });
  }

  window.appAjax = {
    postJson: postJson,
    showToastMessage: showToastMessage
  };
})();

/* ============================================================
 * D-3d-2 + D-3d-3: Contact 詳細画面 個別フィールドの「確認 OK」+ 値修正 AJAX
 *
 * テンプレート：templates/contacts/_contact_field.html。
 * edit ラジオは画面内 1 行のみ展開（排他制御）— confirm 選択は他行に影響しない。
 * ============================================================ */
(function () {
  const CONFIRMED_BADGE_HTML =
    '<span class="app-status-badge app-status-badge--success">確認済み</span>';

  function findRow(target) {
    return target.closest('.js-contact-field-row');
  }

  function setHidden(el, hidden) {
    if (!el) return;
    el.hidden = !!hidden;
  }

  function resetRow(row) {
    /* ラジオの選択を解除 + 確定ボタン / 修正フォームを hidden に戻す */
    row.querySelectorAll('.js-contact-field-action').forEach(function (input) {
      input.checked = false;
    });
    setHidden(row.querySelector('.js-contact-field-confirm-btn'), true);
    setHidden(row.querySelector('.js-contact-field-edit-form'), true);
  }

  function applyConfirmedState(row, unconfirmedCount, updatedValue) {
    /* .app-contact-field-actions を丸ごと削除して、リロード時の confirmed 状態
       （テンプレートが actions を出力しない）と一致させる。
       updatedValue は string のみ反映（空文字含む、省略時は値表示を触らない）。 */
    const actionsDiv = row.querySelector('.app-contact-field-actions');
    if (actionsDiv) actionsDiv.remove();

    row.dataset.confidenceState = 'confirmed';
    const slot = row.querySelector('.js-contact-field-badge-slot');
    if (slot) slot.innerHTML = CONFIRMED_BADGE_HTML;

    if (typeof updatedValue === 'string') {
      const valueEl = row.querySelector('.js-contact-field-value');
      if (valueEl) valueEl.textContent = updatedValue;
    }

    if (typeof unconfirmedCount === 'number') {
      const counter = document.querySelector('.js-unconfirmed-count');
      if (counter) counter.textContent = String(unconfirmedCount);
    }
  }

  function onActionChange(input, row) {
    const value = input.value;
    const confirmBtn = row.querySelector('.js-contact-field-confirm-btn');
    const editForm = row.querySelector('.js-contact-field-edit-form');
    if (value === 'confirm') {
      setHidden(confirmBtn, false);
      setHidden(editForm, true);
    } else if (value === 'edit') {
      /* 他行の edit を閉じてから自行を展開（同時 1 行のみ）。 */
      document
        .querySelectorAll('.js-contact-field-row')
        .forEach(function (otherRow) {
          if (otherRow === row) return;
          const otherEditRadio = otherRow.querySelector(
            '.js-contact-field-action[value="edit"]'
          );
          if (otherEditRadio && otherEditRadio.checked) {
            resetRow(otherRow);
          }
        });
      setHidden(confirmBtn, true);
      setHidden(editForm, false);
    }
  }

  function onConfirmClick(btn, row) {
    const contactId = row.dataset.contactId;
    const fieldName = row.dataset.fieldName;
    if (!contactId || !fieldName) return;

    btn.disabled = true;
    const url = '/contacts/' + contactId + '/ajax-confirm-fields/';
    window.appAjax
      .postJson(url, { field_names: [fieldName] })
      .then(function (result) {
        if (result.ok) {
          const count = result.data && result.data.unconfirmed_count;
          applyConfirmedState(row, count);
        }
        /* 失敗時はヘルパー側で toast 表示済み、UI はそのまま操作可能 */
      })
      .finally(function () {
        btn.disabled = false;
      });
  }

  function onUpdateClick(btn, row) {
    /* バリデーションはサーバー側に委ねる（空文字も POST）。
       失敗時は共通ヘルパーが toast を出すだけで、修正フォームは開いたまま維持。 */
    const contactId = row.dataset.contactId;
    const fieldName = row.dataset.fieldName;
    if (!contactId || !fieldName) return;

    const input = row.querySelector('.js-contact-field-edit-input');
    if (!input) return;
    const newValue = input.value;

    btn.disabled = true;
    const url = '/contacts/' + contactId + '/ajax-update-field/';
    window.appAjax
      .postJson(url, { field_name: fieldName, new_value: newValue })
      .then(function (result) {
        if (result.ok) {
          const count = result.data && result.data.unconfirmed_count;
          const updated = result.data && result.data.updated_value;
          applyConfirmedState(row, count, updated);
        }
      })
      .finally(function () {
        btn.disabled = false;
      });
  }

  function onCancelClick(row) {
    resetRow(row);
  }

  document.addEventListener('change', function (event) {
    const input = event.target.closest('.js-contact-field-action');
    if (!input) return;
    const row = findRow(input);
    if (!row) return;
    onActionChange(input, row);
  });

  document.addEventListener('click', function (event) {
    const confirmBtn = event.target.closest('.js-contact-field-confirm-btn');
    if (confirmBtn) {
      const row = findRow(confirmBtn);
      if (row) onConfirmClick(confirmBtn, row);
      return;
    }

    const updateBtn = event.target.closest('.js-contact-field-update-btn');
    if (updateBtn) {
      const row = findRow(updateBtn);
      if (row) onUpdateClick(updateBtn, row);
      return;
    }

    const cancelBtn = event.target.closest('.js-contact-field-cancel-btn');
    if (cancelBtn) {
      const row = findRow(cancelBtn);
      if (row) onCancelClick(row);
    }
  });

  // ----- full_name 補助組み立て＋派生フィールドの自動/手動トグル（v1.7 コミット3/3）-----
  // 原本（last/first/other/name_order）の変更に追従して、自動状態（is_manual=false）の派生
  // フィールド（氏名 full_name・表示名 display_name）の表示と入力値をリアルタイム更新する
  // （正本はサーバ save。本JSは入力中の補助）。salutation の自動値は save 時に確定する。

  function derivedField(name) {
    return document.querySelector('.js-derived-field[data-derived="' + name + '"]');
  }

  function isDerivedAuto(name) {
    // 派生フィールドが自動状態か（hidden フラグが 'true' でない＝自動）。
    // 判定は大文字小文字非依存：サーバ初期描画は Django 標準の "True"/"False"、JS の
    // setManualMode は小文字 'true'/'false' を書くため、両系統を同一に扱わないと load 時
    // is_manual=True のコンタクトを auto と誤判定して手動値を上書きしてしまう（v1.7 修正）。
    const field = derivedField(name);
    if (!field) return false;
    const flag = field.querySelector('input[type="hidden"][name$="_is_manual"]');
    return flag ? flag.value.toLowerCase() !== 'true' : false;
  }

  function setDerivedDisplay(name, value) {
    // 自動表示モードの淡色 span を更新する（見た目の追従）。
    const field = derivedField(name);
    if (!field) return;
    const disp = field.querySelector('.js-derived-display');
    if (disp) disp.textContent = value;
  }

  function composeFullNameField() {
    const full = document.querySelector('.js-name-full');
    if (!full) return;
    // 氏名が手動状態なら自動組み立てしない（手入力尊重）。
    if (!isDerivedAuto('full_name')) return;
    const valueOf = function (selector) {
      const el = document.querySelector(selector);
      return el ? el.value.trim() : '';
    };
    const last = valueOf('.js-name-last');
    const first = valueOf('.js-name-first');
    const other = valueOf('.js-name-other');
    const orderEl = document.querySelector('.js-name-order');
    const order = orderEl ? orderEl.value : '';
    let result;
    if (order === 'last_first') {
      result = [last, first].filter(Boolean).join(' ');
    } else if (order === 'first_last') {
      result = [first, other, last].filter(Boolean).join(' ');
    } else if (order === 'single') {
      result = last || first;
    } else {
      return; // other / 未選択 は自動組み立てしない（手入力のみ、仕様書 §6.5）
    }
    full.value = result;
    setDerivedDisplay('full_name', result);
    // 表示名が自動なら full_name に追従（入力値＋淡色表示）。
    if (isDerivedAuto('display_name')) {
      const disp = document.querySelector('#id_display_name');
      if (disp) disp.value = result;
      setDerivedDisplay('display_name', result);
    }
  }

  function composeSalutationField() {
    // 敬称付き氏名（salutation_name）を全言語でライブ追従する（v1.7）。サーバ
    // normalization.compute_salutation_name の 4 分岐（ja / ko / zh / en=und・その他）と
    // 出力文字列をバイト単位で一致させる（画面プレビューと save 再計算値のズレ防止）。
    // lang 判定は毎回 #id_lang を読み lower().startsWith(...)（ja-JP 等も接頭辞で寄せる。
    // どれにも当たらない未知値・und は else＝en 扱いで、サーバの分岐順と一致させる）。
    const langEl = document.querySelector('#id_lang');
    const lang = langEl ? langEl.value.trim().toLowerCase() : '';
    // 敬称が手動状態なら書き換えない（全言語共通）。full_name の手動状態からは独立
    // （salutation 自身の is_manual だけでゲート＝composeFullNameField の early-return に相乗りしない）。
    if (!isDerivedAuto('salutation_name')) return;
    const valueOf = function (selector) {
      const el = document.querySelector(selector);
      return el ? el.value.trim() : '';
    };
    // base はサーバと同じ取り方：ja/ko は last_name（空なら full_name）、zh/en/und は full_name。
    // full は composeFullNameField が先に更新した .js-name-full の現在値（auto/manual 問わず）。
    const last = valueOf('.js-name-last');
    const full = valueOf('.js-name-full');
    let result;
    if (lang.startsWith('ja')) {
      const base = last || full;         // サーバ: f"{base} 様"（半角スペース）
      result = base ? base + ' 様' : '';
    } else if (lang.startsWith('ko')) {
      const base = last || full;         // サーバ: f"{base} 님"（半角スペース）
      result = base ? base + ' 님' : '';
    } else if (lang.startsWith('zh')) {
      result = full;                     // サーバ: full_name のみ（接尾辞なし）
    } else {
      result = full ? 'Dear ' + full + ',' : '';  // サーバ: f"Dear {full_name},"
    }
    // base（full）が空なら空文字＝敬称欄を書き換えず前の値を残す（氏名未入力時は触らない。
    // "Dear ," のような空ベースの文字列を出さない。サーバも空なら空文字を返す）。
    if (!result) return;
    // 書き換えは氏名・表示名と同じ 2 点セット：実入力（#id_salutation_name＝auto 時も
    // js-derived-manual[hidden] 内で DOM 残存し POST される）と淡色 span（js-derived-display）。
    const input = document.querySelector('#id_salutation_name');
    if (input) input.value = result;
    setDerivedDisplay('salutation_name', result);
  }

  function setManualMode(field, manual) {
    // 派生フィールドの自動/手動表示を切り替え、hidden フラグを true/false にセットする。
    const auto = field.querySelector('.js-derived-auto');
    const man = field.querySelector('.js-derived-manual');
    const flag = field.querySelector('input[type="hidden"][name$="_is_manual"]');
    if (auto) auto.hidden = manual;
    if (man) man.hidden = !manual;
    if (flag) flag.value = manual ? 'true' : 'false';
  }

  document.addEventListener('click', function (event) {
    const editBtn = event.target.closest('.js-derived-edit');
    if (editBtn) {
      const field = editBtn.closest('.js-derived-field');
      if (field) {
        setManualMode(field, true);
        const input = field.querySelector(
          '.js-derived-manual input, .js-derived-manual textarea'
        );
        if (input) input.focus();
      }
      return;
    }
    const revertBtn = event.target.closest('.js-derived-revert');
    if (revertBtn) {
      const field = revertBtn.closest('.js-derived-field');
      if (field) {
        setManualMode(field, false);
        // 自動に戻したら原本から再組み立てして表示を即追従（保存時にサーバも再計算）。
        composeFullNameField();
        // 敬称も同様に再追従（全言語・自身の auto 判定でゲート。両者とも自分の
        // is_manual を見るのでどの派生欄の↻でも安全）。
        composeSalutationField();
      }
    }
  });

  document.addEventListener('input', function (event) {
    const target = event.target;
    if (!target || !target.classList) return;
    if (
      target.classList.contains('js-name-last') ||
      target.classList.contains('js-name-first') ||
      target.classList.contains('js-name-other')
    ) {
      composeFullNameField();
      // 敬称は full_name 手動でも姓変更で追従させたいので、composeFullNameField の
      // early-return に依存せず独立に呼ぶ（内部で lang 別分岐と salutation の auto 判定を行う）。
      composeSalutationField();
    }
  });

  document.addEventListener('change', function (event) {
    const target = event.target;
    if (target && target.classList && target.classList.contains('js-name-order')) {
      composeFullNameField();
      composeSalutationField();
    }
  });
})();

/* ============================================================
 * Phase F1: ContactSns InlineFormSet の動的追加・削除（仕様書 §11.6.7）
 *
 * partial: templates/contacts/_contact_sns_formset.html。
 * 「＋追加」: <template> から空行を複製し __prefix__ を TOTAL_FORMS の現在値で
 *            置換して挿入、TOTAL_FORMS をインクリメント。
 * 「×削除」: 既存行（hidden id に値あり = DB 由来）なら DELETE チェックを ON にして
 *            行を隠す（POST で削除反映）。新規行（id 空）なら DOM ごと除去する
 *            （TOTAL_FORMS は据え置き。欠番のインデックスは Django 側で空フォーム扱い
 *            となり empty_permitted で無視されるため、再採番は不要）。
 * ============================================================ */
(function () {
  function mgmtInput(prefix, key) {
    return document.querySelector('[name="' + prefix + '-' + key + '"]');
  }

  function onAdd(btn) {
    const block = btn.closest('.js-sns-formset');
    if (!block) return;
    const prefix = block.getAttribute('data-prefix');
    const container = block.querySelector('.js-sns-formset-container');
    const template = block.querySelector('.js-sns-empty-form-template');
    const total = mgmtInput(prefix, 'TOTAL_FORMS');
    if (!container || !template || !total) return;
    let index = parseInt(total.value, 10);
    if (isNaN(index)) index = 0;
    const html = template.innerHTML.replace(/__prefix__/g, index);
    const temp = document.createElement('div');
    temp.innerHTML = html.trim();
    const row = temp.firstElementChild;
    if (!row) return;
    container.appendChild(row);
    total.value = index + 1;
  }

  function onRemove(btn) {
    const row = btn.closest('.js-sns-formset-row');
    if (!row) return;
    /* sns_id のフィールド名は "...-sns_id"（末尾 _id）なので "-id"（PK）にはマッチしない。 */
    const idInput = row.querySelector('input[name$="-id"]');
    const isExisting = idInput && idInput.value;
    if (isExisting) {
      const del = row.querySelector('input[type="checkbox"][name$="-DELETE"]');
      if (del) del.checked = true;
      row.hidden = true;
    } else {
      row.remove();
    }
  }

  document.addEventListener('click', function (event) {
    const addBtn = event.target.closest('.js-sns-add-btn');
    if (addBtn) { onAdd(addBtn); return; }
    const removeBtn = event.target.closest('.js-sns-remove-btn');
    if (removeBtn) { onRemove(removeBtn); return; }
  });
})();

/* ============================================================
 * Phase 1c-β-2b: タグ選択 UI 動的挙動（仕様書 rev6 §4.4）
 *
 * 対象：mailings/_tag_selection.html（create mode のみ。add_by_tag /
 *       remove_by_tag mode は β-3 で同関数を mode 別に拡張する想定）
 *
 * 主な機能：
 *   - カテゴリアコーディオン初期化（選択 0 件は折りたたみ）+ 選択数バッジ
 *   - 演算切替（OR/AND）でプレビュー再発火
 *   - 含むタグ・除外タグの相互排他（双方向、後の操作優先）
 *   - 横断除外モーダル（検索可能なタグ追加 + チップ削除）
 *   - preview-v2 への JSON POST（debounce 300ms 固定 §9.2-40、スピナー）
 *   - 警告ダイアログ（§4.4.2 の 4 条件）
 *   - js-current-conditions JSON から UI 状態を復元（戻り時）
 *
 * 設計指針（指示書 §3.0 / §3.1）：
 *   - data-tag-selection-root を持つページでのみ動作（他画面に影響なし）
 *   - CSRF は update-meta 流儀（form 内 [name=csrfmiddlewaretoken]）に揃える
 *   - preview-v2 のレスポンスは {ok:false,...} 以外を成功扱い（β-1 確定形式）
 *     のため appAjax.postJson は使わず、本ブロック内に専用 fetch を書く
 *   - 含むタグ・除外タグの static checkbox（β-2a 骨格）は JS off フォールバック
 *     として残し、JS はそれを操作する補助役
 * ============================================================ */
(function () {
  const root = document.querySelector('[data-tag-selection-root]');
  if (!root) return;

  const form = document.getElementById('js-tag-conditions-form');
  if (!form) return;

  const mode = root.dataset.mode || 'create';
  const previewUrl = root.dataset.previewUrl;
  const previewCountEl = document.getElementById('js-preview-count');
  const previewSamplesEl = document.getElementById('js-preview-samples');
  const submitBtn = form.querySelector('.js-tag-selection-submit');
  const chipsEl = root.querySelector('.js-global-exclude-chips');
  const emptyEl = root.querySelector('.js-global-exclude-empty');
  const fallbackDetails = root.querySelector('.js-global-exclude-fallback');
  const modalSearchInput = document.getElementById('js-global-exclude-modal-search');
  const modalListEl = document.getElementById('js-global-exclude-modal-list');

  let debounceTimer = null;
  let lastPreviewCount = null;
  let lastPreviewNewCount = null;
  let lastPreviewInListCount = null;
  let inflightController = null;

  /* ---------- ヘルパー ---------- */
  function getCsrf() {
    const input = form.querySelector('[name=csrfmiddlewaretoken]');
    return input ? input.value : '';
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /* ---------- conditions の UI ⇄ dict 変換 ---------- */
  function buildConditions() {
    const categories = [];
    form.querySelectorAll('.js-category-block').forEach(function (block) {
      const catId = block.dataset.categoryId;
      const includeIds = Array.prototype.map.call(
        block.querySelectorAll('.js-include-checkbox:checked'),
        function (cb) { return cb.value; }
      );
      const excludeIds = Array.prototype.map.call(
        block.querySelectorAll('.js-exclude-checkbox:checked'),
        function (cb) { return cb.value; }
      );
      const opSel = block.querySelector('.js-operator-select');
      const operator = opSel ? opSel.value : 'OR';
      if (includeIds.length === 0 && excludeIds.length === 0) {
        /* 空カテゴリは送らない（サーバ側は空 include を「無視」、§4.1.4） */
        return;
      }
      categories.push({
        category_id: catId,
        operator: operator,
        include_tag_ids: includeIds,
        exclude_tag_ids: excludeIds
      });
    });
    const globalExclude = Array.prototype.map.call(
      form.querySelectorAll('.js-global-exclude-checkbox:checked'),
      function (cb) { return cb.value; }
    );
    return { categories: categories, global_exclude_tag_ids: globalExclude };
  }

  function applyCurrentConditions(current) {
    if (!current || typeof current !== 'object') return;
    (current.categories || []).forEach(function (cat) {
      const block = form.querySelector(
        '.js-category-block[data-category-id="' + cat.category_id + '"]'
      );
      if (!block) return;
      (cat.include_tag_ids || []).forEach(function (tagId) {
        const cb = block.querySelector(
          '.js-include-checkbox[data-tag-id="' + tagId + '"]'
        );
        if (cb) cb.checked = true;
      });
      (cat.exclude_tag_ids || []).forEach(function (tagId) {
        const cb = block.querySelector(
          '.js-exclude-checkbox[data-tag-id="' + tagId + '"]'
        );
        if (cb) cb.checked = true;
      });
      const opSel = block.querySelector('.js-operator-select');
      if (opSel && cat.operator) opSel.value = cat.operator;
    });
    (current.global_exclude_tag_ids || []).forEach(function (tagId) {
      const cb = form.querySelector(
        '.js-global-exclude-checkbox[data-tag-id="' + tagId + '"]'
      );
      if (cb) cb.checked = true;
    });
  }

  /* ---------- アコーディオン初期化 + 選択数バッジ更新 ----------
     注：`.app-status-badge` は CSS で `display: inline-flex` を持つため、
     HTML5 の `hidden` 属性（暗黙 `display: none`）は CSS に上書きされる。
     さらに `.app-status-badge[hidden] { display: none }` を CSS に追加して
     `[hidden]` 属性を効かせている都合、show パスでは textContent と
     `style.display` の更新だけでは足りず、`removeAttribute('hidden')` で
     CSS の `[hidden]` セレクタも解除する必要がある。
  */
  function refreshCategoryBadge(block) {
    const catId = block.dataset.categoryId;
    const total = parseInt(block.dataset.totalTags || '0', 10);
    const includeCount = block.querySelectorAll('.js-include-checkbox:checked').length;
    const badge = block.querySelector('.js-category-count[data-category-id="' + catId + '"]');
    if (!badge) return;
    if (includeCount > 0) {
      badge.textContent = '選択 ' + includeCount + ' / ' + total;
      badge.removeAttribute('hidden');
      badge.style.display = '';
    } else {
      badge.textContent = '';
      badge.setAttribute('hidden', '');
      badge.style.display = 'none';
    }
  }

  function initAccordion() {
    form.querySelectorAll('.js-category-block').forEach(function (block) {
      const hasSelection =
        block.querySelectorAll('.js-include-checkbox:checked').length > 0 ||
        block.querySelectorAll('.js-exclude-checkbox:checked').length > 0;
      /* 選択 0 件のカテゴリは折りたたむ（JS off では open のまま、両層） */
      if (!hasSelection) block.removeAttribute('open');
      refreshCategoryBadge(block);
    });
  }

  /* ---------- 含む/除外 相互排他（双方向、論点 2 採用） ---------- */
  function handleExclusiveCheck(changedEl) {
    const tagId = changedEl.dataset.tagId;
    const catId = changedEl.dataset.categoryId;
    if (!tagId || !catId || !changedEl.checked) return;
    const block = form.querySelector('.js-category-block[data-category-id="' + catId + '"]');
    if (!block) return;
    if (changedEl.classList.contains('js-include-checkbox')) {
      const exclude = block.querySelector(
        '.js-exclude-checkbox[data-tag-id="' + tagId + '"]'
      );
      if (exclude && exclude.checked) exclude.checked = false;
    } else if (changedEl.classList.contains('js-exclude-checkbox')) {
      const include = block.querySelector(
        '.js-include-checkbox[data-tag-id="' + tagId + '"]'
      );
      if (include && include.checked) include.checked = false;
    }
  }

  /* ---------- 横断除外チップの再描画 ---------- */
  function refreshGlobalExcludeChips() {
    if (!chipsEl) return;
    const checked = form.querySelectorAll('.js-global-exclude-checkbox:checked');
    chipsEl.innerHTML = '';
    if (checked.length === 0) {
      if (emptyEl) emptyEl.hidden = false;
      return;
    }
    if (emptyEl) emptyEl.hidden = true;
    Array.prototype.forEach.call(checked, function (cb) {
      const chip = document.createElement('span');
      chip.className = 'app-status-badge app-status-badge--warning';
      chip.style.display = 'inline-flex';
      chip.style.alignItems = 'center';
      chip.style.gap = '6px';
      chip.style.padding = '4px 8px';
      const catName = cb.dataset.tagCategoryName || '';
      const tagName = cb.dataset.tagName || '';
      chip.innerHTML =
        '<span style="font-size:0.8em; color:#64748b;">[' + escapeHtml(catName) + ']</span>' +
        '<span>' + escapeHtml(tagName) + '</span>';
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'js-global-exclude-chip-remove';
      del.dataset.tagId = cb.dataset.tagId;
      del.setAttribute('aria-label', '削除');
      del.style.background = 'transparent';
      del.style.border = 'none';
      del.style.cursor = 'pointer';
      del.style.color = '#64748b';
      del.style.padding = '0 0 0 2px';
      del.innerHTML = '×';
      chip.appendChild(del);
      chipsEl.appendChild(chip);
    });
  }

  function handleChipRemoveClick(event) {
    const btn = event.target.closest('.js-global-exclude-chip-remove');
    if (!btn) return;
    const tagId = btn.dataset.tagId;
    const cb = form.querySelector(
      '.js-global-exclude-checkbox[data-tag-id="' + tagId + '"]'
    );
    if (cb && cb.checked) {
      cb.checked = false;
      refreshGlobalExcludeChips();
      schedulePreview();
    }
  }

  /* ---------- 横断除外モーダル ---------- */
  function renderModalList(filter) {
    if (!modalListEl) return;
    const norm = (filter || '').toLowerCase().trim();
    modalListEl.innerHTML = '';
    const all = form.querySelectorAll('.js-global-exclude-checkbox');
    let visibleCount = 0;
    Array.prototype.forEach.call(all, function (cb) {
      const tagName = (cb.dataset.tagName || '').toLowerCase();
      const catName = (cb.dataset.tagCategoryName || '').toLowerCase();
      if (norm && tagName.indexOf(norm) === -1 && catName.indexOf(norm) === -1) return;
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'center';
      row.style.justifyContent = 'space-between';
      row.style.padding = '8px 12px';
      row.style.borderBottom = '1px solid #f1f5f9';
      const label = document.createElement('span');
      label.innerHTML =
        '<span style="color:#64748b; font-size:0.85em;">[' +
        escapeHtml(cb.dataset.tagCategoryName || '') + ']</span> ' +
        escapeHtml(cb.dataset.tagName || '');
      row.appendChild(label);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'app-btn app-btn--sm js-global-exclude-modal-add';
      btn.dataset.tagId = cb.dataset.tagId;
      if (cb.checked) {
        btn.classList.add('app-btn--secondary');
        btn.disabled = true;
        btn.textContent = '追加済み';
      } else {
        btn.classList.add('app-btn--primary');
        btn.textContent = '追加';
      }
      row.appendChild(btn);
      modalListEl.appendChild(row);
      visibleCount++;
    });
    if (visibleCount === 0) {
      const empty = document.createElement('div');
      empty.className = 'app-muted';
      empty.style.padding = '12px';
      empty.textContent = '該当タグがありません。';
      modalListEl.appendChild(empty);
    }
  }

  function handleModalAddClick(event) {
    const btn = event.target.closest('.js-global-exclude-modal-add');
    if (!btn) return;
    const tagId = btn.dataset.tagId;
    const cb = form.querySelector(
      '.js-global-exclude-checkbox[data-tag-id="' + tagId + '"]'
    );
    if (!cb || cb.checked) return;
    cb.checked = true;
    /* 含むタグとの競合は注記のみ（論点 3 採用、抽出式に任せる） */
    const includeConflict = form.querySelector(
      '.js-include-checkbox[data-tag-id="' + tagId + '"]:checked'
    );
    if (includeConflict && window.appAjax && window.appAjax.showToastMessage) {
      window.appAjax.showToastMessage(
        '横断除外と含むタグに同じタグが指定されています。横断除外が優先されます。'
      );
    }
    refreshGlobalExcludeChips();
    renderModalList(modalSearchInput ? modalSearchInput.value : '');
    schedulePreview();
  }

  /* ---------- プレビュー AJAX（debounce 300ms 固定、§9.2-40） ---------- */
  function setSpinnerVisible(visible) {
    if (!previewCountEl) return;
    if (visible) {
      previewCountEl.innerHTML =
        '<span class="app-loading__spinner" style="display:inline-block; vertical-align:middle;"></span>' +
        ' <span style="margin-left:8px; color:#64748b;">計算中…</span>';
    }
  }

  function renderPreview(data) {
    if (previewCountEl) {
      const total = (typeof data.total_count === 'number') ? data.total_count : 0;
      if (mode === 'add_by_tag') {
        /* 追加モード（§4.6.1）：新規追加対象 N / 抽出 X / 既登録 Y。
           list_id 指定時は new_count / already_in_list が数値で返る（β-1 §4.3.3）。 */
        const newC = (typeof data.new_count === 'number') ? data.new_count : 0;
        const already = (typeof data.already_in_list === 'number') ? data.already_in_list : 0;
        previewCountEl.innerHTML =
          '新規追加対象 <strong>' + newC + '</strong> 件 ' +
          '<span style="color:#64748b; font-size:0.9em;">' +
          '（抽出 ' + total + ' 件 / 既登録 ' + already + ' 件）</span>';
      } else if (mode === 'remove_by_tag') {
        /* 除外モード（§4.6.5.2）：除外対象 N / 抽出 X / リスト外 Y。
           中立別名 in_list_count（=除外対象）/ out_of_list_count（=リスト外）を読む
           （§3.1 / §9.2-46〜48、new_count/already_in_list と値は同じだが命名で
           用途を明示することで配線ミスを構造的に防ぐ）。
           「除外対象 N 件」は赤太字で強調（§4.6.5.4-4）。 */
        const inList = (typeof data.in_list_count === 'number') ? data.in_list_count : 0;
        const outList = (typeof data.out_of_list_count === 'number') ? data.out_of_list_count : 0;
        previewCountEl.innerHTML =
          '除外対象 <strong style="color:#991b1b;">' + inList + '</strong> 件 ' +
          '<span style="color:#64748b; font-size:0.9em;">' +
          '（抽出 ' + total + ' 件 / リスト外 ' + outList + ' 件）</span>';
      } else {
        previewCountEl.textContent = '抽出 ' + total + ' 件';
      }
    }
    if (!previewSamplesEl) return;
    previewSamplesEl.innerHTML = '';
    const samples = data.samples || [];
    if (samples.length === 0) {
      previewSamplesEl.innerHTML =
        '<div class="app-muted" style="margin-top:4px; font-size:0.9em;">サンプル：該当なし</div>';
      return;
    }
    const wrap = document.createElement('div');
    wrap.className = 'app-table-wrapper';
    wrap.style.marginTop = '4px';
    const table = document.createElement('table');
    table.className = 'app-table app-table--nowrap';
    const thead = document.createElement('thead');
    thead.innerHTML =
      '<tr><th>氏名</th><th>会社</th><th>役職</th><th>部署</th>' +
      '<th>住所</th><th style="min-width:240px;">メール</th></tr>';
    table.appendChild(thead);
    const tbody = document.createElement('tbody');
    samples.forEach(function (s) {
      const tr = document.createElement('tr');
      const unsubBadge = s.is_unsubscribed
        ? ' <span class="app-status-badge app-status-badge--warning js-unsubscribed-badge" ' +
          'style="margin-left:6px; font-size:0.85em;" ' +
          'title="メール配信停止フラグが立っています">退会済み</span>'
        : '';
      tr.innerHTML =
        '<td>' + escapeHtml(s.name || '(氏名なし)') + unsubBadge + '</td>' +
        '<td>' + escapeHtml(s.company || '-') + '</td>' +
        '<td>' + escapeHtml(s.title || '-') + '</td>' +
        '<td>' + escapeHtml(s.department || '-') + '</td>' +
        '<td>' + escapeHtml(s.address || '-') + '</td>' +
        '<td style="font-weight:bold;">' + escapeHtml(s.email || '-') + '</td>';
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    previewSamplesEl.appendChild(wrap);
  }

  function fetchPreview() {
    if (!previewUrl) return;
    /* 進行中のリクエストを破棄して直近結果のみ採用 */
    if (inflightController) inflightController.abort();
    inflightController = new AbortController();
    const controller = inflightController;
    setSpinnerVisible(true);
    const conditions = buildConditions();
    /* mode 別の list_id 渡し：create は null、add_by_tag/remove_by_tag は β-3 で
       data-list-id を読む（mode 非依存に書ける部分の汎用化、§3.8） */
    const listId = root.dataset.listId || null;
    return fetch(previewUrl, {
      method: 'POST',
      credentials: 'same-origin',
      signal: controller.signal,
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrf()
      },
      body: JSON.stringify({ list_id: listId, conditions: conditions })
    }).then(function (resp) {
      return resp.json().then(function (data) {
        if (controller !== inflightController) return; /* 競合：古い結果は捨てる */
        if (!resp.ok || (data && data.ok === false)) {
          if (previewCountEl) previewCountEl.textContent = '-';
          if (previewSamplesEl) {
            previewSamplesEl.innerHTML =
              '<div class="app-message app-message--error" style="margin-top:4px;">' +
              escapeHtml((data && data.message) || ('プレビューに失敗しました (HTTP ' + resp.status + ')')) +
              '</div>';
          }
          lastPreviewCount = null;
          lastPreviewNewCount = null;
          lastPreviewInListCount = null;
        } else {
          lastPreviewCount = (typeof data.total_count === 'number') ? data.total_count : null;
          /* mode 別に警告ダイアログの参照件数を保存：
             - add_by_tag：new_count（新規追加対象、既登録は重複除外、§4.6.1）
             - remove_by_tag：in_list_count（除外対象＝抽出 ∩ リスト内、§4.6.5.2）
                              中立別名を読む。new_count と in_list_count は別物として扱う。 */
          lastPreviewNewCount = (typeof data.new_count === 'number') ? data.new_count : null;
          lastPreviewInListCount = (typeof data.in_list_count === 'number') ? data.in_list_count : null;
          renderPreview(data);
        }
        updateSubmitDisabledState();
      });
    }).catch(function (err) {
      if (err && err.name === 'AbortError') return; /* 競合キャンセル、無視 */
      if (previewCountEl) previewCountEl.textContent = '-';
      if (previewSamplesEl) {
        previewSamplesEl.innerHTML =
          '<div class="app-message app-message--error" style="margin-top:4px;">通信エラーが発生しました。</div>';
      }
      lastPreviewCount = null;
      lastPreviewNewCount = null;
      lastPreviewInListCount = null;
    });
  }

  function schedulePreview() {
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(fetchPreview, 300);
    /* デバウンス開始時にスピナーを出す（実 fetch は 300ms 後だが UI フィードバックを優先） */
    setSpinnerVisible(true);
    updateSubmitDisabledState();
  }

  /* ---------- バリデーション / 警告ダイアログ（§4.4.2） ---------- */
  function hasAnyInclude() {
    return form.querySelectorAll('.js-include-checkbox:checked').length > 0;
  }

  function hasAnyGlobalExclude() {
    return form.querySelectorAll('.js-global-exclude-checkbox:checked').length > 0;
  }

  function updateSubmitDisabledState() {
    if (!submitBtn) return;
    /* 含む 0 件 + 横断除外 0 件 → disabled（サーバ側保険と二層防御） */
    const isEmpty = !hasAnyInclude() && !hasAnyGlobalExclude();
    submitBtn.disabled = isEmpty;
  }

  function handleSubmit(event) {
    /* §4.4.2 警告ダイアログ 4 条件。mode により参照件数と文言が変わる：
       - create：lastPreviewCount（total_count）= 抽出件数
       - add_by_tag：lastPreviewNewCount（new_count）= 新規追加対象（既登録は重複除外、§4.6.1）
       - remove_by_tag：lastPreviewInListCount（in_list_count）= 除外対象（抽出 ∩ リスト内、§4.6.5.2）
       「除外を確定」押下時の二重確認ダイアログは _member_confirmation.html 側で
       別途 submit イベントに confirm() を仕掛ける（§4.6.5.4-8、本処理は 1-L 側）。
    */
    const includeOn = hasAnyInclude();
    const globalOn = hasAnyGlobalExclude();
    const isAddByTag = (mode === 'add_by_tag');
    const isRemoveByTag = (mode === 'remove_by_tag');
    let targetCount;
    if (isAddByTag) targetCount = lastPreviewNewCount;
    else if (isRemoveByTag) targetCount = lastPreviewInListCount;
    else targetCount = lastPreviewCount;
    const n = (typeof targetCount === 'number') ? targetCount : '?';
    if (!includeOn && !globalOn) {
      /* disabled で来ないはずだが保険 */
      event.preventDefault();
      return;
    }
    if (!includeOn && globalOn) {
      let msg;
      if (isAddByTag) {
        msg = '全 Person から除外条件を適用します（新規追加対象 ' + n + ' 件）。続けますか？';
      } else if (isRemoveByTag) {
        msg = '全 Person から除外条件を適用します（除外対象 ' + n + ' 件）。続けますか？';
      } else {
        msg = '全 Person から除外条件を適用します（対象 ' + n + ' 件）。続けますか？';
      }
      if (!window.confirm(msg)) { event.preventDefault(); return; }
      return;
    }
    if (includeOn && targetCount === 0) {
      let msg;
      if (isAddByTag) {
        msg = '新規追加対象が 0 人です（抽出結果はすべて既登録、または抽出 0 件）。続けますか？';
      } else if (isRemoveByTag) {
        msg = '除外対象が 0 人です（抽出結果はすべてリスト外、または抽出 0 件）。続けますか？';
      } else {
        msg = '対象 Person が 0 人です。続けますか？';
      }
      if (!window.confirm(msg)) {
        event.preventDefault();
        return;
      }
      return;
    }
    /* 通常遷移（警告なし）：そのまま POST */
  }

  /* ---------- イベント結線 ---------- */
  form.addEventListener('change', function (event) {
    const target = event.target;
    if (
      target.classList.contains('js-include-checkbox') ||
      target.classList.contains('js-exclude-checkbox')
    ) {
      handleExclusiveCheck(target);
      const block = target.closest('.js-category-block');
      if (block) refreshCategoryBadge(block);
      schedulePreview();
      return;
    }
    if (target.classList.contains('js-operator-select')) {
      schedulePreview();
      return;
    }
    if (target.classList.contains('js-global-exclude-checkbox')) {
      refreshGlobalExcludeChips();
      schedulePreview();
      return;
    }
  });

  if (chipsEl) chipsEl.addEventListener('click', handleChipRemoveClick);
  if (modalListEl) modalListEl.addEventListener('click', handleModalAddClick);
  if (modalSearchInput) {
    modalSearchInput.addEventListener('input', function () {
      renderModalList(modalSearchInput.value);
    });
    /* モーダルが開かれた時点で再描画（既存 app-modal の openModal フックが
       無いので、グローバル click で「タグを追加」ボタンを拾った瞬間にも描画する） */
    document.addEventListener('click', function (event) {
      const opener = event.target.closest(
        '[data-action="open-modal"][data-target="globalExcludeModal"]'
      );
      if (opener) {
        modalSearchInput.value = '';
        renderModalList('');
        /* フォーカスは既存 openModal が当てるので追加処理は不要 */
      }
    });
  }

  form.addEventListener('submit', handleSubmit);

  /* ---------- 初期化 ---------- */
  function initFromSessionConditions() {
    const dataEl = document.getElementById('js-current-conditions');
    if (!dataEl) return;
    try {
      const current = JSON.parse(dataEl.textContent || 'null');
      applyCurrentConditions(current);
    } catch (e) { /* 不正 JSON は無視、空状態で続行 */ }
  }

  initFromSessionConditions();
  initAccordion();
  refreshGlobalExcludeChips();
  updateSubmitDisabledState();
  /* 初期プレビューを 1 回発火（条件が空なら 0 件 + samples=[] が返るだけ） */
  fetchPreview();
})();

/* ============================================================
 * Campaign 編集フォーム：送信元方式トグルと差出人欄の連動補完
 *
 * 「メール作成者」を選んだ瞬間に sender_email / sender_name が空欄なら、
 * <form data-creator-email=... data-creator-name=...> から拾ったログインユーザー値で
 * 補完する。既に値が入っている欄は触らない（手入力尊重）。
 * 「メルマガ」側への切替時は何もしない（メルマガ用差出人はユーザー入力に任せる）。
 * ============================================================ */
(function () {
  document.addEventListener('change', function (event) {
    const radio = event.target;
    if (!radio || radio.tagName !== 'INPUT' || radio.type !== 'radio') return;
    if (radio.name !== 'sender_mode' || radio.value !== 'creator' || !radio.checked) return;
    const form = radio.closest('form');
    if (!form) return;
    const userEmail = (form.dataset.creatorEmail || '').trim();
    const userName = (form.dataset.creatorName || '').trim();
    const emailInput = form.querySelector('input[name="sender_email"]');
    const nameInput = form.querySelector('input[name="sender_name"]');
    if (emailInput && userEmail && !emailInput.value.trim()) {
      emailInput.value = userEmail;
    }
    if (nameInput && userName && !nameInput.value.trim()) {
      nameInput.value = userName;
    }
  });
})();

/* 人物一覧：列見出しクリックによる「現在ページ内のDOMソート」（クライアント側）。
   - サーバー側の多段フォームソート（?sort=）とは完全に別系統。URLは書き換えず、サーバーにも送らず、
     リロードもしない。旧 _sort_script の URL クエリ書き換え方式とは別物（混同しない）。
   - 並べ替え対象は .js-person-page-sort テーブルの tbody 行（＝現在ページに出ている行）のみ。
   - 状態遷移：昇順 → 降順 → 解除（解除でサーバー返却の元順へ戻す）の3状態。
   - 値が両方とも数値とみなせる列は数値比較、それ以外は日本語ロケールの文字列比較。 */
(function () {
  function parseNum(s) {
    if (!/^-?[\d,]+(\.\d+)?$/.test(s)) return null;
    var n = Number(s.replace(/,/g, ''));
    return isFinite(n) ? n : null;
  }
  function cellText(row, idx) {
    var cell = row.cells[idx];
    if (!cell) return '';
    // data-sort-key があれば比較に優先（例：氏名列はカタカナ読み phonetic_name で五十音順）。
    // 無い列は従来どおり表示テキストで比較＝挙動不変。
    var key = cell.getAttribute('data-sort-key');
    if (key !== null) return key.trim();
    return cell.textContent.trim();
  }
  function initTable(table) {
    var tbody = table.tBodies[0];
    if (!tbody) return;
    // サーバー返却順を保存（解除時に戻すため）。
    Array.prototype.forEach.call(tbody.rows, function (row, i) {
      row.dataset.pageSortOrig = i;
    });
    var headers = Array.prototype.slice.call(table.querySelectorAll('th[data-sort-col]'));
    var current = null; // { th, dir }
    table.fg2PageSort = true;

    headers.forEach(function (th) {
      th.addEventListener('click', function () {
        var colIndex = th.cellIndex;
        var dir;
        if (current && current.th === th) {
          dir = current.dir === 'asc' ? 'desc' : 'none';
        } else {
          dir = 'asc';
        }
        headers.forEach(function (h) { h.removeAttribute('data-sort-dir'); });

        var rows = Array.prototype.slice.call(tbody.rows);
        if (dir === 'none') {
          rows.sort(function (a, b) {
            return (+a.dataset.pageSortOrig) - (+b.dataset.pageSortOrig);
          });
          current = null;
        } else {
          th.setAttribute('data-sort-dir', dir);
          var mul = dir === 'asc' ? 1 : -1;
          rows.sort(function (a, b) {
            var av = cellText(a, colIndex);
            var bv = cellText(b, colIndex);
            var an = parseNum(av);
            var bn = parseNum(bv);
            var cmp;
            if (an !== null && bn !== null) {
              cmp = an - bn;
            } else {
              cmp = av.localeCompare(bv, 'ja');
            }
            return cmp * mul;
          });
          current = { th: th, dir: dir };
        }
        rows.forEach(function (r) { tbody.appendChild(r); });
      });
    });
  }
  function initMergeReasonMutualExclusion() {
    var checkboxes = document.querySelectorAll('input[name="review_result"]');
    if (!checkboxes.length) return;

    var sameCardCb = null;
    for (var i = 0; i < checkboxes.length; i++) {
      if (checkboxes[i].value === 'same_card') {
        sameCardCb = checkboxes[i];
        break;
      }
    }
    if (!sameCardCb) return;

    checkboxes.forEach(function (cb) {
      cb.addEventListener('change', function () {
        if (this.value === 'same_card' && this.checked) {
          // 「同一名刺」が選択されたら、他の選択状態をすべて解除
          checkboxes.forEach(function (other) {
            if (other !== sameCardCb) {
              other.checked = false;
            }
          });
        } else if (this.value !== 'same_card' && this.checked) {
          // 「同一名刺」以外のいずれかが選択されたら、「同一名刺」の選択を解除
          sameCardCb.checked = false;
        }
      });
    });
  }

  function initPanelDrag() {
    var panel = document.getElementById('reviewSidebarPanel');
    if (!panel) return;
    var handle = panel.querySelector('.js-panel-drag-handle');
    if (!handle) return;

    var isDragging = false;
    var startX = 0, startY = 0;
    var initialLeft = 0, initialTop = 0;

    function onPointerDown(e) {
      if (window.innerWidth <= 900) return;
      // ボタン等の操作時はドラッグを開始しない
      if (e.target.closest('button, input, select, textarea, a')) return;

      isDragging = true;
      startX = e.clientX;
      startY = e.clientY;

      var rect = panel.getBoundingClientRect();
      initialLeft = rect.left;
      initialTop = rect.top;

      panel.style.right = 'auto';
      panel.style.left = initialLeft + 'px';
      panel.style.top = initialTop + 'px';

      document.addEventListener('pointermove', onPointerMove);
      document.addEventListener('pointerup', onPointerUp);
      document.addEventListener('pointercancel', onPointerUp);

      e.preventDefault();
    }

    function onPointerMove(e) {
      if (!isDragging) return;
      var dx = e.clientX - startX;
      var dy = e.clientY - startY;

      var newLeft = initialLeft + dx;
      var newTop = initialTop + dy;

      var topBarHeight = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--app-topbar-height')) || 56;
      var minLeft = 10 - (panel.offsetWidth - 100);
      var maxLeft = window.innerWidth - 100;
      var minTop = topBarHeight + 8; // TopBar（56px）の下に潜り込まないよう制限
      var maxTop = window.innerHeight - 50;

      newLeft = Math.max(minLeft, Math.min(newLeft, maxLeft));
      newTop = Math.max(minTop, Math.min(newTop, maxTop));

      panel.style.left = newLeft + 'px';
      panel.style.top = newTop + 'px';
    }

    function onPointerUp() {
      isDragging = false;
      document.removeEventListener('pointermove', onPointerMove);
      document.removeEventListener('pointerup', onPointerUp);
      document.removeEventListener('pointercancel', onPointerUp);
    }

    handle.addEventListener('pointerdown', onPointerDown);
  }

  /**
   * テキストをクリップボードにコピーする共通関数（HTTP/HTTPS両対応）。
   * 非表示 textarea と document.execCommand('copy') を使用し、
   * セキュアコンテキスト外（HTTP・IPアドレス直アクセス等）でも動作する。
   * コピー成功時、buttonEl 内の <i> アイコンを一時的に bi-check2 に変化させる。
   */
  function copyTextToClipboard(text, buttonEl) {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '0';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    let success = false;
    try {
      success = document.execCommand('copy');
    } catch (e) {
      success = false;
    }
    document.body.removeChild(textarea);
    if (success && buttonEl) {
      const icon = buttonEl.querySelector('i');
      if (icon) {
        const original = icon.className;
        icon.className = 'bi bi-clipboard-check';
        setTimeout(function () { icon.className = original; }, 1500);
      }
    } else if (!success) {
      alert('コピーに失敗しました。手動で選択してコピーしてください。');
    }
    return success;
  }

  function copyTextFromElement(elementId, buttonEl) {
    const el = document.getElementById(elementId);
    if (!el) return false;
    const text = (el.value !== undefined) ? el.value : el.textContent;
    return copyTextToClipboard(text, buttonEl);
  }

  window.copyTextToClipboard = copyTextToClipboard;
  window.copyTextFromElement = copyTextFromElement;

  function resetQuotationRowMenuPopover(det) {
    const pop = det.querySelector('.qt-row-menu__popover');
    if (pop) {
      pop.style.position = '';
      pop.style.left = '';
      pop.style.top = '';
    }
  }

  function closeAllQuotationRowMenus(except) {
    document.querySelectorAll('details.qt-row-menu[open]').forEach(function (d) {
      if (d !== except) {
        d.removeAttribute('open');
        resetQuotationRowMenuPopover(d);
      }
    });
  }

  function positionQuotationRowMenu(det) {
    const pop = det.querySelector('.qt-row-menu__popover');
    const sum = det.querySelector('summary');
    if (!pop || !sum) return;
    const rect = sum.getBoundingClientRect();
    pop.style.position = 'fixed';
    pop.style.left = rect.left + 'px';
    pop.style.top = (rect.bottom + 4) + 'px';
    const popRect = pop.getBoundingClientRect();
    let left = rect.left;
    if (left + popRect.width > window.innerWidth - 12) {
      left = Math.max(12, window.innerWidth - popRect.width - 12);
    }
    let top = rect.bottom + 4;
    if (top + popRect.height > window.innerHeight - 12 && rect.top > popRect.height + 12) {
      top = rect.top - popRect.height - 4;
    }
    pop.style.left = left + 'px';
    pop.style.top = top + 'px';
  }

  function initQuotationRowMenus() {
    document.addEventListener('toggle', function (ev) {
      const det = ev.target;
      if (!det || !det.classList || !det.classList.contains('qt-row-menu')) return;
      if (!det.open) {
        resetQuotationRowMenuPopover(det);
        return;
      }
      closeAllQuotationRowMenus(det);
      positionQuotationRowMenu(det);
    }, true);

    document.addEventListener('click', function (ev) {
      document.querySelectorAll('details.qt-row-menu[open]').forEach(function (d) {
        if (!d.contains(ev.target)) {
          d.removeAttribute('open');
          resetQuotationRowMenuPopover(d);
        }
      });
    });

    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        closeAllQuotationRowMenus(null);
      }
    });

    window.addEventListener('scroll', function () {
      closeAllQuotationRowMenus(null);
    }, true);
  }

  function init() {
    // persons / contacts / tags / mailings 一覧の各テーブルに同じ現在ページ内DOMソートを適用する
    // （フック追加のみ・挙動は共通）。
    var sortTables = '.js-person-page-sort, .js-contact-page-sort, .js-tag-page-sort, .js-mailings-page-sort';
    document.querySelectorAll(sortTables).forEach(initTable);
    // サイドバーのリストの切り替えで一覧を取り直したら、新しい表にも掛ける
    document.addEventListener('app:board-refreshed', function () {
      document.querySelectorAll(sortTables).forEach(function (table) {
        if (!table.fg2PageSort) initTable(table);
      });
    });
    // 重複候補レビュー画面のマージ理由相互排他制御
    initMergeReasonMutualExclusion();
    // 重複候補レビュー画面の右パネルドラッグ機能
    initPanelDrag();
    // 見積一覧・案件詳細の行操作メニュー（⋮）
    initQuotationRowMenus();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

/* data-keeps-page-scroll のある画面（テンプレートの詳細）は、送信や操作のリンクで画面が変わって
   同じ内容に戻ったときに、見ていた位置に戻す。ウインドウの中は schedules_calendar.js が扱う。 */
(function () {
  var KEY = 'fg2PageScroll';
  function init() {
    var box = document.querySelector('[data-keeps-page-scroll]');
    if (!box) return;
    var key = box.getAttribute('data-keeps-page-scroll');
    try {
      var saved = JSON.parse(window.sessionStorage.getItem(KEY));
      if (saved && saved.key === key) {
        window.sessionStorage.removeItem(KEY);
        window.scrollTo(saved.left, saved.top);
      }
    } catch (e) { /* 読めなければ、いちばん上のまま */ }
    function save() {
      try {
        window.sessionStorage.setItem(KEY, JSON.stringify({ key: key, top: window.scrollY, left: window.scrollX }));
      } catch (e) { /* 保存できなくても、操作は続ける */ }
    }
    box.addEventListener('submit', save, true);
    box.addEventListener('click', function (e) {
      if (e.target.closest('a.js-event-window-link')) save();
    });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

/* 知らせの「×」（js-alert-close）。知らせが消えた分だけ中身が動かないように、見ていた位置を保つ。 */
document.addEventListener('click', function (e) {
  var button = e.target.closest && e.target.closest('.js-alert-close');
  if (!button) return;
  var alert = button.closest('.app-alert');
  var box = alert.parentElement;
  var gone = box.classList.contains('app-messages') && box.children.length === 1 ? box : alert;
  var windowBody = button.closest('.app-modal__body');
  var scroller = windowBody || document.scrollingElement;
  var anchor = gone.nextElementSibling;
  var scrolled = scroller.scrollTop > 0;
  var before = anchor ? anchor.getBoundingClientRect().top : 0;
  scroller.style.overflowAnchor = 'none';  // ブラウザの自動の位置合わせと、二重に動かさない
  gone.remove();
  if (scrolled && anchor) scroller.scrollTop += anchor.getBoundingClientRect().top - before;
  scroller.style.overflowAnchor = '';
  if (windowBody) {  // 押したボタンが消えるので、フォーカスはウインドウの「×」へ
    var close = windowBody.closest('.app-modal').querySelector('.app-modal__header [data-action="close-modal"]');
    if (close) close.focus({ preventScroll: true });
  }
});

/* 一覧画面のサイドバーの「○○リスト」（js-list-filter-toggle。_sidebar_list_filter.html）。チェックは
   「リスト表示設定」の表示・非表示で、押したらすぐ保存して、一覧（js-list-board）だけを取り直す。
   色を保存したときも取り直す。サイドバーとドロワーの両方をそろえる。
   checked は今の表示、defaultChecked は保存できた状態。 */
(function () {
  var sidebars = document.querySelectorAll('.js-list-filter-sidebar');
  if (!sidebars.length) return;
  var queue = Promise.resolve();
  var waiting = 0;  // 保存の途中の数

  function toggles(id) {
    return document.querySelectorAll('.js-list-filter-toggle[value="' + id + '"]');
  }

  function showError(text) {
    sidebars.forEach(function (sidebar) {
      var box = sidebar.querySelector('.app-alert');
      if (!box) {
        if (!text) return;
        box = document.createElement('div');
        box.className = 'app-alert app-alert--danger';
        box.setAttribute('role', 'alert');
        sidebar.insertBefore(box, sidebar.querySelector('.app-calendar-sidebar__row'));
      }
      box.textContent = text;
      box.hidden = !text;
    });
  }

  function refreshBoard() {
    // 表示するリストを変えると件数が変わるので、1ページ目を取り直す
    var url = new URL(window.location.href);
    url.searchParams.delete('page');
    window.history.replaceState(window.history.state, '', url);
    return fetch(url, { credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok || res.redirected) throw new Error('HTTP ' + res.status);
        return res.text();
      })
      .then(function (html) {
        if (waiting) return;  // 後から押した分の保存が終わったときに、取り直す
        var fresh = new DOMParser().parseFromString(html, 'text/html').querySelector('.js-list-board');
        document.querySelector('.js-list-board').innerHTML = fresh.innerHTML;
        document.dispatchEvent(new CustomEvent('app:board-refreshed'));  // 表示列の選択を掛け直す
      });
  }

  document.addEventListener('change', function (e) {
    var box = e.target;
    if (!box.classList.contains('js-list-filter-toggle')) return;
    var sidebar = box.closest('.js-list-filter-sidebar');
    var checked = box.checked;
    toggles(box.value).forEach(function (other) { other.checked = checked; });
    var data = new FormData();
    data.append('csrfmiddlewaretoken', sidebar.querySelector('[name="csrfmiddlewaretoken"]').value);
    data.append(sidebar.getAttribute('data-field'), box.value);
    data.append('shown', checked ? '1' : '0');
    showError('');
    waiting += 1;
    queue = queue.then(function () {
      return fetch(sidebar.getAttribute('data-visibility-url'), {
        method: 'POST', credentials: 'same-origin', keepalive: true, body: data
      })
        .then(function (res) {
          if (!res.ok || res.redirected) throw new Error('HTTP ' + res.status);
          toggles(box.value).forEach(function (other) { other.defaultChecked = checked; });
        })
        .catch(function () {
          toggles(box.value).forEach(function (other) { other.checked = other.defaultChecked; });
          showError('保存できませんでした。画面を読み直してから、もう一度お試しください。');
        })
        .then(function () {
          waiting -= 1;
          if (!waiting) refreshBoard().catch(function () { window.location.reload(); });
        });
    });
  });

  document.addEventListener('app:list-colors-saved', function () {
    if (!waiting) refreshBoard().catch(function () { window.location.reload(); });
  });

  // 押した内容が捨てられないように、チェックはここまでは押せない
  document.querySelectorAll('.js-list-filter-toggle').forEach(function (box) { box.disabled = false; });

  // ブラウザの「戻る」で戻ったときは、ほかの画面で変えた設定に合わせるために読み直す
  window.addEventListener('pageshow', function (e) {
    if (e.persisted) window.location.reload();
  });
})();

/* 「表示列を選択」（js-column-toggle。HIG 6.4）。表の見出しのアイコンを押すと開き、もう一度押すか、
   外を押すか、Esc で閉じる。小窓は開いている間だけ body の直下に出す（表の枠や横スクロールで切れず、
   中の操作が見出しの並べ替えに伝わらない）。
   選んだ列は、このブラウザの localStorage（data-storage-key）に {列のキー: 表示するか} で残す。
   チェックの data-default="0" は初期非表示、data-col-type="badge" は列ではなく退会済みの札。
   js-column-toggle__cb がない小窓（品目一覧の社内メモ）は、開閉と位置だけを受け持つ。 */
(function () {
  var opened = null;  // 開いている小窓 {wrap, button, menu}

  function close(focusButton) {
    if (!opened) return;
    var current = opened;
    opened = null;
    current.menu.hidden = true;
    current.wrap.appendChild(current.menu);
    current.button.setAttribute('aria-expanded', 'false');
    if (focusButton) current.button.focus();
  }

  /* アイコンの下に出す。下が狭いときは上へ。左向きに開き、画面の左右からはみ出さない。 */
  function place() {
    if (!opened) return;
    var menu = opened.menu;
    var button = opened.button.getBoundingClientRect();
    var below = window.innerHeight - button.bottom - 8;
    var above = button.top - 8;
    var upward = below < 240 && above > below;
    var width = document.documentElement.clientWidth;
    menu.style.maxHeight = Math.max(120, Math.min(420, upward ? above : below)) + 'px';
    // アイコンは表の右端にあるので、右端をそろえて左向きに開く
    menu.style.left = Math.max(8, Math.min(button.right - menu.offsetWidth, width - menu.offsetWidth - 8)) + 'px';
    menu.style.top = upward ? 'auto' : button.bottom + 'px';
    menu.style.bottom = upward ? (window.innerHeight - button.top) + 'px' : 'auto';
  }

  function setUp(wrap) {
    if (wrap.fg2ColumnToggle) return;
    wrap.fg2ColumnToggle = true;
    var button = wrap.querySelector('.js-column-toggle__btn');
    var menu = wrap.querySelector('.js-column-toggle__menu');
    var boxes = menu.querySelectorAll('.js-column-toggle__cb');
    var storageKey = wrap.getAttribute('data-storage-key');
    var tables = wrap.getAttribute('data-table') || 'table';

    button.addEventListener('click', function (e) {
      // 並べ替えができる見出し（氏名など）に置いたときは、並べ替えに伝えない
      if (button.closest('th[data-sort-key], th[data-sort-col]')) e.stopPropagation();
      var wasOpen = opened && opened.wrap === wrap;
      close(false);
      if (wasOpen) return;
      opened = { wrap: wrap, button: button, menu: menu };
      document.body.appendChild(menu);
      menu.hidden = false;
      button.setAttribute('aria-expanded', 'true');
      place();
    });

    // 小窓は body の直下にあるので、Tab の順番はここでつなぐ
    button.addEventListener('keydown', function (e) {
      if (e.key !== 'Tab' || e.shiftKey || !opened || opened.wrap !== wrap) return;
      var first = menu.querySelector('input:not(:disabled)');
      if (!first) return;
      e.preventDefault();
      first.focus();
    });
    menu.addEventListener('keydown', function (e) {
      if (e.key !== 'Tab') return;
      var inputs = menu.querySelectorAll('input:not(:disabled)');
      if (e.shiftKey && document.activeElement === inputs[0]) {
        e.preventDefault();
        button.focus();
      } else if (!e.shiftKey && document.activeElement === inputs[inputs.length - 1]) {
        e.preventDefault();
        close(true);
      }
    });
    menu.addEventListener('change', place);  // 列が出入りすると、アイコンの位置が動く

    function show(el, shown) { el.style.display = shown ? '' : 'none'; }

    function apply() {
      boxes.forEach(function (box) {
        var shown = box.checked;
        if (box.getAttribute('data-col-type') === 'badge') {
          document.querySelectorAll('.js-unsubscribed-badge').forEach(function (el) { show(el, shown); });
          return;
        }
        var key = box.getAttribute('data-col-key');
        var cells = 'th[data-col-key="' + key + '"], td[data-col-key="' + key + '"]';
        document.querySelectorAll(tables).forEach(function (table) {
          table.querySelectorAll(cells).forEach(function (el) { show(el, shown); });
          // 帳票などの一覧は、リストの列を隠したときだけ、番号の下に「案件と別」を出す
          if (key === 'access_list' && table.classList.contains('js-doc-list-table')) {
            table.classList.toggle('is-col-access-list-hidden', !shown);
          }
        });
      });
    }

    function save() {
      var state = {};
      boxes.forEach(function (box) { state[box.getAttribute('data-col-key')] = box.checked; });
      try { localStorage.setItem(storageKey, JSON.stringify(state)); } catch (e) { /* 残せなくても表示は切り替える */ }
    }

    if (!boxes.length) return;
    var saved = {};
    try { saved = JSON.parse(localStorage.getItem(storageKey) || '{}') || {}; } catch (e) { saved = {}; }
    boxes.forEach(function (box) {
      var key = box.getAttribute('data-col-key');
      box.checked = Object.prototype.hasOwnProperty.call(saved, key)
        ? !!saved[key]
        : box.getAttribute('data-default') !== '0';
      box.addEventListener('change', function () { apply(); save(); });
    });
    apply();
  }

  function setUpAll() {
    document.querySelectorAll('.js-column-toggle').forEach(setUp);
  }

  document.addEventListener('click', function (e) {
    if (opened && !opened.menu.contains(e.target) && !opened.wrap.contains(e.target)) close(false);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || e.isComposing || !opened) return;
    e.preventDefault();
    close(true);
  });
  window.addEventListener('scroll', place, true);
  window.addEventListener('resize', place);
  // 表を取り直したあと（案件一覧）は、見出しの部品も新しくなる
  document.addEventListener('app:board-refreshed', function () {
    close(false);
    setUpAll();
  });
  setUpAll();
})();

// 一覧の左の固定列（操作・氏名。table.js-pin-name、HIG 6.5）
// 固定する列（右端のアイコンの列も数える）が、表の見える幅の半分を超えるときは固定しない
(function () {
  document.querySelectorAll('table.js-pin-name').forEach(function (table) {
    const wrap = table.closest('.app-table-wrapper');
    const name = table.querySelector('thead th[data-col-key="name"]');
    if (!wrap || !name) return;
    const action = table.querySelector('thead th.app-table__col--action');
    const icon = table.querySelector('thead th.app-table__col--columns');
    function width(cell) { return cell ? cell.getBoundingClientRect().width : 0; }
    function update() {
      const left = width(action);
      table.style.setProperty('--app-pin-left', left + 'px');
      table.classList.toggle('is-name-pinned', left + width(name) + width(icon) <= wrap.clientWidth / 2);
    }
    if (window.ResizeObserver) {
      const observer = new ResizeObserver(update);
      [wrap, table, action, name].forEach(function (el) { if (el) observer.observe(el); });
    } else {
      window.addEventListener('resize', update);
    }
    update();
  });
})();

// 区画（.app-collapsible）の開閉を、画面を書き換える前に読み、書き換えたあとに戻す
window.appSections = (function () {
  function named(root) {
    return Array.prototype.map.call(root.querySelectorAll('.app-collapsible'), function (node) {
      return { node: node, name: node.getAttribute('data-section-key') || node.getAttribute('aria-label') };
    }).filter(function (item) { return item.name; });
  }
  return {
    read: function (root) {
      const state = {};
      named(root).forEach(function (item) { state[item.name] = item.node.classList.contains('is-open'); });
      return state;
    },
    apply: function (root, state) {
      named(root).forEach(function (item) {
        if (!(item.name in state)) return;
        item.node.classList.toggle('is-open', state[item.name]);
        const header = item.node.querySelector('[data-action="toggle-collapsible"]');
        if (header) header.setAttribute('aria-expanded', String(state[item.name]));
      });
    }
  };
})();

// picker_base：人などを選んで保存する AJAX の小窓の共通の土台（templates/picker_base/、HIG 7.17）。
// 社外は person_picker、社内は user_picker の中身を読み込む。関係者の追加・編集、案件オーナーの変更、
// 案件リストの付け替えで使う。data-picker="中身の URL" を付けた鉛筆で開く。開く・探す・保存はすべて AJAX で、
// 画面は移らない
(function () {
  const modal = document.getElementById('pickerModal');
  if (!modal || !window.appModal) return;
  const title = modal.querySelector('#pickerTitle');
  const content = modal.querySelector('.js-picker-content');
  let trigger = null;   // 開いた鉛筆の中身の URL（保存で画面を書き換えても、同じ鉛筆へ戻れるように）
  let host = null;      // 鉛筆があるウインドウ（data-picker-host）。画面の鉛筆なら null
  let opening = 0;      // あとから届いた古い返事は使わない
  let form = null;
  let query = null;
  let dropdown = null;  // 候補のプルダウン（②の上に重ねる）
  let results = null;
  let note = null;      // プルダウンの中の知らせ（該当なし、件数の上限）
  let message = null;
  let list = null;
  let chooser = null;   // 候補を選べるか・選んだらどうするか（関係者と案件オーナーで違う）
  let found = [];
  let active = -1;
  let timer = null;
  let searching = 0;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function fetchOk(url, options) {
    return fetch(url, Object.assign({ credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' } }, options));
  }

  function members() {
    return Array.prototype.slice.call(list.querySelectorAll('.app-picker__member'));
  }

  function memberFor(candidateId) {
    return members().find(function (item) { return item.getAttribute('data-candidate') === candidateId; });
  }

  function updateEmpty() {
    const shown = members().some(function (item) { return !item.classList.contains('is-removed'); });
    form.querySelector('.js-picker-empty').hidden = shown;
  }

  /* ---- 探す ---- */

  function closeResults() {
    clearTimeout(timer);
    searching += 1;
    found = [];
    active = -1;
    if (!dropdown) return;
    dropdown.hidden = true;
    results.textContent = '';
    note.textContent = '';
    query.setAttribute('aria-expanded', 'false');
    query.removeAttribute('aria-activedescendant');
  }

  /* 候補を選べない理由（選べるときは空）。外した人は、元に戻せるので選べる。 */
  function memberBlockedLabel(person) {
    const item = memberFor(person.id);
    if (item && item.classList.contains('is-removed')) return '';
    if (person.disabled_label) return person.disabled_label;
    return item ? '追加済み' : '';
  }

  /* プルダウンを探す欄のすぐ下に合わせ、小窓の中身の下端（「キャンセル」「保存」の上）に収まる高さにする。
     入りきらない分は中でスクロールする。下がほとんどないときだけ、欄の上に出す。 */
  function placeDropdown() {
    if (!form || !dropdown || dropdown.hidden) return;
    const rect = query.getBoundingClientRect();
    const body = form.querySelector('.app-picker__body').getBoundingClientRect();
    if (rect.bottom < body.top || rect.top > body.bottom) { closeResults(); return; }
    const height = window.visualViewport ? window.visualViewport.height : window.innerHeight;
    const below = Math.min(body.bottom, height) - rect.bottom - 8;
    const above = rect.top - Math.max(body.top, 0) - 8;
    const upward = below < 96 && above > below;
    dropdown.style.left = rect.left + 'px';
    dropdown.style.width = rect.width + 'px';
    dropdown.style.maxHeight = Math.max(48, Math.min(320, upward ? above : below)) + 'px';
    dropdown.style.top = (upward ? rect.top - 4 - dropdown.offsetHeight : rect.bottom + 4) + 'px';
  }

  function openDropdown() {
    dropdown.hidden = false;
    query.setAttribute('aria-expanded', found.length ? 'true' : 'false');
    placeDropdown();
  }

  function setActive(index) {
    active = index;
    Array.prototype.forEach.call(results.children, function (option, i) {
      option.classList.toggle('is-active', i === index);
      option.setAttribute('aria-selected', i === index ? 'true' : 'false');
    });
    const current = results.children[index];
    if (current) {
      query.setAttribute('aria-activedescendant', current.id);
      current.scrollIntoView({ block: 'nearest' });
    } else {
      query.removeAttribute('aria-activedescendant');
    }
  }

  function step(from, direction) {
    for (let i = from + direction; i >= 0 && i < found.length; i += direction) {
      if (!chooser.blocked(found[i])) return i;
    }
    return from;
  }

  function showResults(data) {
    found = data.results || [];
    results.textContent = '';
    found.forEach(function (person, i) {
      const blocked = chooser.blocked(person);
      const badge = blocked || person.label;  // label は、選べる候補に付ける印
      const option = el('li', 'app-combobox__option' + (blocked ? ' is-disabled' : ''));
      option.id = 'pickerResult' + i;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-disabled', blocked ? 'true' : 'false');
      option.appendChild(el('span', '', person.name));
      if (person.affiliation) option.appendChild(el('span', 'app-combobox__sub', ' ' + person.affiliation));
      if (person.email) option.appendChild(el('span', 'app-combobox__sub', person.email));
      if (badge) option.appendChild(el('span', 'app-status-badge app-status-badge--muted', badge));
      option.addEventListener('click', function () { choose(i); });
      results.appendChild(option);
    });
    if (!found.length) note.textContent = chooser.emptyText;
    else if (data.more) note.textContent = '上位' + found.length + '件を表示しています。言葉を足して絞り込んでください。';
    else note.textContent = '';
    openDropdown();
    results.scrollTop = 0;
    setActive(step(-1, 1));
  }

  function search() {
    const q = query.value.trim();
    if (!q) { closeResults(); return; }
    const mine = ++searching;
    message.textContent = '';
    fetchOk(form.getAttribute('data-search-url') + '?q=' + encodeURIComponent(q))
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function (data) { if (mine === searching) showResults(data); })
      .catch(function () {
        if (mine !== searching) return;
        found = [];
        results.textContent = '';
        note.textContent = '検索に失敗しました。';
        openDropdown();
      });
  }

  /* ---- 追加・解除・主担当 ---- */

  function newMember(person) {
    const item = form.querySelector('.js-picker-template').content.firstElementChild.cloneNode(true);
    const replace = function (node, name) {
      node.setAttribute(name, node.getAttribute(name).split('__id__').join(person.id));
    };
    replace(item, 'data-candidate');
    item.querySelectorAll('[name*="__id__"]').forEach(function (node) { replace(node, 'name'); });
    item.querySelectorAll('[value="__id__"]').forEach(function (node) { node.value = person.id; node.setAttribute('value', person.id); });
    item.querySelectorAll('[data-label]').forEach(function (node) {
      node.setAttribute('aria-label', person.name + node.getAttribute('data-label'));
    });
    item.setAttribute('data-name', person.name);
    item.querySelector('.js-picker-name').textContent = person.name;
    item.querySelector('.js-picker-affiliation').textContent = person.affiliation || '';
    return item;
  }

  function choose(index) {
    const person = found[index];
    if (person && !chooser.blocked(person)) chooser.choose(person);
  }

  function addMember(person) {
    let item = memberFor(person.id);
    if (item) {
      // 外した人をもう一度選んだときは、元の内容のまま戻す
      item.classList.remove('is-removed');
      item.classList.add('is-added');
      item.querySelectorAll('input[name="remove"]').forEach(function (input) { input.remove(); });
    } else {
      item = newMember(person);
    }
    list.insertBefore(item, list.firstChild);
    query.value = '';
    closeResults();
    message.textContent = person.name + 'さんを追加しました。';
    updateEmpty();
    updateNotify();
    query.focus();
    item.scrollIntoView({ block: 'nearest' });
  }

  function remove(item) {
    if (item.querySelector('input[name="add"]')) {
      item.remove();
    } else {
      item.querySelectorAll('input[name="row"]').forEach(function (row) {
        const input = el('input');
        input.type = 'hidden';
        input.name = 'remove';
        input.value = row.value;
        item.appendChild(input);
      });
      item.classList.add('is-removed');
    }
    message.textContent = item.getAttribute('data-name') + 'さんを外しました。「保存」で反映します。';
    updateEmpty();
    updateNotify();
    query.focus();
  }

  function makePrimary(item) {
    form.querySelector('.js-picker-primary-value').value = item.getAttribute('data-candidate');
    members().forEach(function (other) {
      const chosen = other === item;
      const badge = other.querySelector('.js-picker-primary-badge');
      const button = other.querySelector('.js-picker-make-primary');
      const removeButton = other.querySelector('.js-picker-remove');
      badge.hidden = !chosen;
      if (button) button.hidden = chosen || other.getAttribute('data-can-primary') !== '1';
      removeButton.disabled = chosen;
      removeButton.title = chosen ? '主担当は外せません' : '外す';
    });
    message.textContent = item.getAttribute('data-name') + 'さんを主担当にします。「保存」で反映します。';
    const next = item.querySelector('select');
    if (next) next.focus();
  }

  /* ---- 案件オーナー ---- */

  function chooseOwner(person) {
    form.querySelector('.js-owner-value').value = person.id;
    form.querySelector('.js-owner-name').textContent = person.name;
    form.querySelector('.js-owner-sub').textContent = person.affiliation || '';
    query.value = '';
    closeResults();
    message.textContent = person.name + 'さんを選びました。「案件オーナーを変更する」で反映します。';
    const button = form.querySelector('.js-picker-save');
    button.disabled = false;
    button.focus();
  }

  const memberChooser = { emptyText: '該当する人がいません。', blocked: memberBlockedLabel, choose: addMember };
  const ownerChooser = {
    emptyText: '該当するユーザーが見つかりませんでした。',
    blocked: function () { return ''; },
    choose: chooseOwner
  };

  /* ---- 「参加者にメールで知らせる」の人数 ----
     チェックしたときだけ出す。参加者の小窓は②に並ぶ人から数え（data-mailable は送れる人の ID）、
     参加者が変わらない小窓は data-count を使う。 */
  function updateNotify() {
    const box = form && form.querySelector('.js-picker-notify');
    if (!box) return;
    let count = Number(box.getAttribute('data-count') || 0);
    if (box.hasAttribute('data-mailable')) {
      const mailable = box.getAttribute('data-mailable').split(',');
      count = members().filter(function (item) {
        return !item.classList.contains('is-removed') && mailable.indexOf(item.getAttribute('data-candidate')) !== -1;
      }).length;
    }
    const label = box.querySelector('.js-picker-mail-count');
    label.textContent = count > 0 ? count + '人にメールを送ります' : 'メールを送る相手はいません';
    label.hidden = !box.querySelector('input[name="notify"]').checked;
  }

  /* ---- 保存 ---- */

  function showErrors(errors) {
    const box = form.querySelector('.js-picker-errors');
    box.textContent = '';
    errors.forEach(function (text) { box.appendChild(el('div', '', text)); });
    box.hidden = false;
    box.scrollIntoView({ block: 'nearest' });
  }

  /* 保存できたら、指定の部分だけを書き換える。開いていた開閉はそのまま残す。 */
  function replaceSection(id, html) {
    const section = document.getElementById(id);
    if (!section) { window.location.reload(); return; }
    const state = window.appSections.read(section);
    const holder = el('div');
    holder.innerHTML = html.trim();
    const next = holder.firstElementChild;
    window.appSections.apply(next, state);
    section.replaceWith(next);
  }

  /* 権限で表示や押せるボタンが変わる保存（案件オーナー・案件リスト）は、今の画面を取り直して中身を差し替える。
     画面は移らず、履歴も増えない。開閉とスクロールの位置はそのまま。 */
  function refreshPage() {
    return fetchOk(window.location.href)
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.text();
      })
      .then(function (html) {
        const body = document.querySelector('[data-page-body]');
        const next = new DOMParser().parseFromString(html, 'text/html').querySelector('[data-page-body]');
        if (!body || !next) throw new Error('no page body');
        const state = window.appSections.read(body);
        window.appSections.apply(next, state);
        body.replaceChildren.apply(body, Array.prototype.slice.call(next.childNodes));
        document.dispatchEvent(new CustomEvent('app:page-refreshed'));
      });
  }

  function save(event) {
    event.preventDefault();
    const button = form.querySelector('.js-picker-save');
    if (button.disabled) return;
    button.disabled = true;
    const data = new FormData(form);
    const back = document.querySelector('[data-picker-back] input[name="back_stack"]');
    if (back) data.set('back_stack', back.value);
    const saving = form;
    fetchOk(form.getAttribute('action'), { method: 'POST', body: data })
      .then(function (res) {
        return res.json().then(function (body) { return { ok: res.ok && body.ok, body: body }; });
      })
      .then(function (response) {
        if (saving !== form) return;
        if (!response.ok) {
          button.disabled = false;
          showErrors(response.body.errors || ['保存できませんでした。']);
          return;
        }
        if (response.body.redirect) {
          window.location.href = response.body.redirect;
          return;
        }
        if (response.body.reload) {  // 押せるものが大きく変わる保存。知らせは読み直した画面に出る
          window.location.reload();
          return;
        }
        if (response.body.refresh) {
          const url = trigger;
          window.appModal.dismiss(modal);
          // ウインドウの鉛筆から開いたときは、画面ではなくウインドウの中身を取り直す（schedules_calendar.js）
          if (host) {
            if (document.contains(host)) {
              host.dispatchEvent(new CustomEvent('app:picker-saved', { detail: { url: url } }));
            }
            window.appAjax.showToastMessage(response.body.message);
            return;
          }
          refreshPage()
            .then(function () {
              const pencil = document.querySelector('[data-picker="' + url + '"]');
              if (pencil) pencil.focus({ preventScroll: true });
              window.appAjax.showToastMessage(response.body.message);
            })
            .catch(function () { window.location.reload(); });
          return;
        }
        replaceSection(response.body.section_id, response.body.html);
        window.appModal.dismiss(modal);
        window.appAjax.showToastMessage(response.body.message);
      })
      .catch(function () {
        if (saving !== form) return;
        button.disabled = false;
        showErrors(['保存できませんでした。通信の状態を確かめて、画面を読み直してください。']);
      });
  }

  /* ---- 開く ---- */

  function setUp() {
    form = content.querySelector('.js-picker-form');
    query = form.querySelector('.js-picker-query');
    dropdown = form.querySelector('.js-picker-dropdown');
    results = form.querySelector('.js-picker-results');
    note = form.querySelector('.js-picker-results-note');
    message = form.querySelector('.js-picker-message');
    list = form.querySelector('.js-picker-list');
    found = [];
    active = -1;
    chooser = form.querySelector('.js-owner-value') ? ownerChooser : memberChooser;
    title.textContent = form.getAttribute('data-title');

    form.addEventListener('keydown', function (e) {
      // メモの欄の Enter で、意図せず保存しない
      if (e.key === 'Enter' && e.target.matches('input')) e.preventDefault();
    });
    form.addEventListener('click', function (e) {
      const item = e.target.closest('.app-picker__member');
      if (item && e.target.closest('.js-picker-remove')) remove(item);
      else if (item && e.target.closest('.js-picker-make-primary')) makePrimary(item);
    });
    form.addEventListener('submit', save);
    form.addEventListener('change', function (e) {
      if (e.target.name === 'notify') updateNotify();
    });
    if (!query) {  // 案件リストの付け替え。移す先を選ぶまで「付け替える」は押せない
      const select = form.querySelector('select');
      const button = form.querySelector('.js-picker-save');
      if (select) select.addEventListener('change', function () { button.disabled = !select.value; });
      return;
    }

    query.addEventListener('input', function () {
      clearTimeout(timer);
      searching += 1;
      timer = setTimeout(search, 200);
    });
    query.addEventListener('keydown', function (e) {
      if (e.isComposing || e.keyCode === 229) return;  // 日本語の変換中
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (dropdown.hidden) search();
        else setActive(step(active, e.key === 'ArrowDown' ? 1 : -1));
      } else if (e.key === 'Enter') {
        e.preventDefault();  // 探す欄の Enter では保存しない
        if (!dropdown.hidden && active >= 0) choose(active);
      } else if (e.key === 'Tab') {
        closeResults();
      }
    });
    // 閉じた候補は、言葉が残っている欄を押すと出し直す
    query.addEventListener('click', function () { if (dropdown.hidden) search(); });
    // 候補を押しても探す欄にフォーカスを残す（スクロールバーの操作は妨げない）
    results.addEventListener('mousedown', function (e) { if (e.target !== results) e.preventDefault(); });
  }

  function open(url, narrow) {
    const mine = ++opening;
    trigger = url;
    form = null;
    dropdown = null;
    modal.classList.toggle('is-narrow', narrow);
    title.textContent = '';
    content.textContent = '';
    content.appendChild(el('p', 'app-modal__body app-muted', '読み込み中…'));
    window.appModal.open(modal);
    fetchOk(url)
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.text();
      })
      .then(function (html) {
        if (mine !== opening || modal.hidden) return;
        content.innerHTML = html;
        setUp();
        const first = content.querySelector('.js-picker-query, select');
        if (first) first.focus();
      })
      .catch(function () {
        if (mine !== opening) return;
        content.textContent = '';
        content.appendChild(el('p', 'app-modal__body', '読み込めませんでした。閉じて、画面を読み直してください。'));
      });
  }

  /* ---- プルダウンを閉じる・位置を合わせる ---- */

  // 探す欄と候補の外を押したら閉じる
  document.addEventListener('pointerdown', function (e) {
    if (form && dropdown && e.target !== query && !dropdown.contains(e.target)) closeResults();
  }, true);
  // 候補が出ているときの Esc は、候補だけを閉じる（ダイアログを閉じる処理より先に受ける）
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || e.isComposing || !form || !dropdown || dropdown.hidden) return;
    e.preventDefault();
    closeResults();
    query.focus();
  }, true);
  document.addEventListener('scroll', function (e) { if (form && e.target !== results) placeDropdown(); }, true);
  window.addEventListener('resize', placeDropdown);
  if (window.visualViewport) window.visualViewport.addEventListener('resize', placeDropdown);

  document.addEventListener('click', function (e) {
    const link = e.target.closest('[data-picker]');
    // 行き先のある鉛筆を別のタブで開く操作は、その行き先へ
    if (!link || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    host = link.closest('[data-picker-host]');
    open(link.getAttribute('data-picker'), link.getAttribute('data-picker-size') === 'narrow');
  });

  modal.addEventListener('app:modal-closed', function () {
    opening += 1;
    searching += 1;
    clearTimeout(timer);
    form = null;
    content.textContent = '';
    const back = document.querySelector('[data-picker="' + trigger + '"]');
    if (back) back.focus({ preventScroll: true });
  });
})();

// data-keeps-open のある画面（案件詳細）は、区画の開閉を覚え、「戻る」で戻ったときに元に戻す（HIG 7.6）。
// 一覧などから開き直したときは、いつもの開き方のまま。戻ってきたかはサーバーが data-restore-open で知らせる
(function () {
  function init() {
    const page = document.querySelector('[data-keeps-open]');
    if (!page) return;
    const key = 'fg2OpenSections:' + window.location.pathname;

    function nameOf(node) {
      return node.getAttribute('data-section-key') || node.getAttribute('aria-label');
    }

    function sections() {
      return Array.prototype.filter.call(page.querySelectorAll('.app-collapsible'), nameOf);
    }

    const navigation = window.performance.getEntriesByType('navigation')[0];
    const returning = page.hasAttribute('data-restore-open')
      || (!!navigation && (navigation.type === 'back_forward' || navigation.type === 'reload'));
    if (returning) {
      try {
        const saved = JSON.parse(window.sessionStorage.getItem(key)) || {};
        sections().forEach(function (node) {
          const name = nameOf(node);
          if (!(name in saved)) return;
          node.classList.toggle('is-open', saved[name]);
          const header = node.querySelector('[data-action="toggle-collapsible"]');
          if (header) header.setAttribute('aria-expanded', String(saved[name]));
        });
      } catch (e) { /* 読めなければ、いつもの開き方のまま */ }
    }

    window.addEventListener('pagehide', function () {
      const state = {};
      sections().forEach(function (node) { state[nameOf(node)] = node.classList.contains('is-open'); });
      try {
        window.sessionStorage.setItem(key, JSON.stringify(state));
      } catch (e) { /* 覚えられなくても、操作は続ける */ }
    });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
