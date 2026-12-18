(function () {
  var topBar = document.getElementById('qpub-top-bar');
  var header = document.querySelector('.qpub-header');
  if (topBar && header) {
    var setTopBarVisible = function (visible) {
      topBar.classList.toggle('is-visible', visible);
      topBar.setAttribute('aria-hidden', visible ? 'false' : 'true');
    };
    if ('IntersectionObserver' in window) {
      var observer = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            setTopBarVisible(!entry.isIntersecting);
          });
        },
        { threshold: 0 }
      );
      observer.observe(header);
    } else {
      var onScroll = function () {
        setTopBarVisible(window.scrollY > 120);
      };
      window.addEventListener('scroll', onScroll, { passive: true });
      onScroll();
    }
  }

  var tbody = document.getElementById('qpub-items-tbody');
  if (!tbody) return;

  var collapsedIds = new Set();

  function buildMaps() {
    var byId = {};
    var hasChildren = new Set();
    var rows = Array.from(tbody.querySelectorAll('tr[data-row-id]'));
    rows.forEach(function (tr) {
      var rid = tr.getAttribute('data-row-id') || '';
      if (rid) byId[rid] = tr;
      var pid = tr.getAttribute('data-parent-id') || '';
      if (pid) hasChildren.add(pid);
    });
    return { rows: rows, byId: byId, hasChildren: hasChildren };
  }

  function refresh() {
    var maps = buildMaps();
    maps.rows.forEach(function (tr) {
      var rid = tr.getAttribute('data-row-id') || '';
      if (tr.getAttribute('data-item-type') === 'heading') {
        var btn = tr.querySelector('.qpub-collapse-btn');
        if (btn) {
          if (rid && maps.hasChildren.has(rid)) {
            var isCollapsed = collapsedIds.has(rid);
            btn.hidden = false;
            btn.classList.toggle('is-open', !isCollapsed);
            btn.title = isCollapsed ? '開く' : '閉じる';
            btn.setAttribute('aria-label', isCollapsed ? '開く' : '閉じる');
            btn.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
          } else {
            btn.hidden = true;
          }
        }
      }

      var shouldHide = false;
      var curPid = tr.getAttribute('data-parent-id') || '';
      var guard = 0;
      while (curPid && guard < 20) {
        guard += 1;
        if (collapsedIds.has(curPid)) {
          shouldHide = true;
          break;
        }
        var parentTr = maps.byId[curPid];
        curPid = parentTr ? (parentTr.getAttribute('data-parent-id') || '') : '';
      }
      tr.hidden = shouldHide;
    });
  }

  tbody.addEventListener('click', function (ev) {
    var btn = ev.target.closest('.qpub-collapse-btn');
    if (!btn) return;
    var tr = btn.closest('tr');
    var rid = tr ? (tr.getAttribute('data-row-id') || '') : '';
    if (!rid) return;
    if (collapsedIds.has(rid)) {
      collapsedIds.delete(rid);
    } else {
      collapsedIds.add(rid);
    }
    refresh();
  });

  var expandAllBtn = document.getElementById('qpub-expand-all');
  if (expandAllBtn) {
    expandAllBtn.addEventListener('click', function () {
      collapsedIds.clear();
      refresh();
    });
  }

  var collapseAllBtn = document.getElementById('qpub-collapse-all');
  if (collapseAllBtn) {
    collapseAllBtn.addEventListener('click', function () {
      var maps = buildMaps();
      maps.rows.forEach(function (tr) {
        var rid = tr.getAttribute('data-row-id') || '';
        if (rid && tr.getAttribute('data-item-type') === 'heading' && maps.hasChildren.has(rid)) {
          collapsedIds.add(rid);
        }
      });
      refresh();
    });
  }

  refresh();
})();
