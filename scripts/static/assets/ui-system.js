(() => {
  "use strict";

  const nav = document.querySelector("#ui-nav");
  const openButton = document.querySelector(".ui-nav-open");
  const closeButton = nav.querySelector(".ui-nav-close");
  const toggle = nav.querySelector(".ui-nav-toggle");
  const backdrop = document.querySelector(".ui-nav-backdrop");
  const desktop = window.matchMedia("(min-width: 861px)");
  const storageKey = "ui-nav-expanded";
  let expanded = false;
  try {
    expanded = localStorage.getItem(storageKey) === "1";
  } catch {
    // Navigation remains available when storage is disabled.
  }

  function updateDesktop() {
    document.body.dataset.nav = desktop.matches && expanded ? "expanded" : "collapsed";
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.setAttribute("aria-label", expanded ? "收起主导航" : "展开主导航");
  }

  function setDrawer(open, restoreFocus = true) {
    document.body.dataset.mobileNav = open ? "open" : "closed";
    openButton.setAttribute("aria-expanded", String(open));
    backdrop.hidden = !open;
    nav.inert = !desktop.matches && !open;
    if (open) closeButton.focus();
    else if (restoreFocus && !desktop.matches) openButton.focus();
  }

  toggle.addEventListener("click", () => {
    expanded = !expanded;
    updateDesktop();
    try {
      localStorage.setItem(storageKey, expanded ? "1" : "0");
    } catch {
      // Keep the preference for the current page.
    }
  });
  openButton.addEventListener("click", () => setDrawer(true));
  closeButton.addEventListener("click", () => setDrawer(false));
  backdrop.addEventListener("click", () => setDrawer(false));
  desktop.addEventListener("change", () => {
    updateDesktop();
    setDrawer(false, false);
  });
  document.addEventListener("keydown", (event) => {
    if (document.body.dataset.mobileNav !== "open") return;
    if (event.key === "Escape") {
      event.preventDefault();
      setDrawer(false);
    } else if (event.key === "Tab") {
      const last = nav.querySelector(".ui-nav-links a:last-child");
      if (event.shiftKey && document.activeElement === closeButton) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        closeButton.focus();
      }
    }
  });

  const reportHistory = document.querySelector(".report-history-toggle");
  reportHistory?.addEventListener("click", () => {
    const open = reportHistory.getAttribute("aria-expanded") === "true";
    reportHistory.setAttribute("aria-expanded", String(!open));
    reportHistory.textContent = open ? "展开" : "收起";
  });

  updateDesktop();
  setDrawer(false, false);
})();
