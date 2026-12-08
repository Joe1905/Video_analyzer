(() => {
  "use strict";

  const NAV_KEY = "ui-nav-expanded";
  const DESKTOP_QUERY = window.matchMedia("(min-width: 861px)");
  function navCookieExpanded() {
    return document.cookie.split("; ").some((item) => item === `${NAV_KEY}=1`);
  }

  function navExpanded() {
    try {
      const stored = localStorage.getItem(NAV_KEY);
      return stored === null ? navCookieExpanded() : stored === "1";
    } catch (_) {
      return navCookieExpanded();
    }
  }

  function syncNavigation(expanded = navExpanded()) {
    const desktopExpanded = DESKTOP_QUERY.matches && expanded;
    const state = desktopExpanded ? "expanded" : "collapsed";
    document.documentElement.dataset.nav = state;
    document.body.dataset.nav = state;
    document.querySelectorAll(".ui-nav").forEach((nav) => {
      nav.classList.toggle("is-expanded", desktopExpanded);
      const toggle = nav.querySelector(".ui-nav__toggle");
      if (!toggle) return;
      toggle.setAttribute("aria-expanded", String(desktopExpanded));
      toggle.setAttribute("aria-label", desktopExpanded ? "收起导航" : "展开导航");
      toggle.title = desktopExpanded ? "收起导航" : "展开导航";
    });
  }

  function setMobileNavigation(open, restoreFocus = false) {
    const mobileOpen = !DESKTOP_QUERY.matches && Boolean(open);
    const state = mobileOpen ? "open" : "closed";
    document.documentElement.dataset.mobileNav = state;
    document.body.dataset.mobileNav = state;
    document.querySelectorAll(".ui-mobile-nav-trigger").forEach((trigger) => {
      trigger.setAttribute("aria-expanded", String(mobileOpen));
      trigger.setAttribute("aria-label", mobileOpen ? "关闭导航" : "打开导航");
      trigger.title = mobileOpen ? "关闭导航" : "打开导航";
      if (!mobileOpen && restoreFocus) trigger.focus();
    });
    if (mobileOpen) {
      requestAnimationFrame(() => {
        document.querySelector(".ui-nav__mobile-close")?.focus();
      });
    }
  }

  function enhanceTables(root = document) {
    root.querySelectorAll("table").forEach((table) => {
      const labels = [...table.querySelectorAll("thead th")].map((cell) => cell.textContent.trim());
      if (!labels.length) return;
      table.querySelectorAll("tbody tr").forEach((row) => {
        [...row.children].forEach((cell, index) => {
          if (!cell.dataset.label && labels[index]) cell.dataset.label = labels[index];
        });
      });
    });
  }

  function enhanceDialogs(root = document) {
    root.querySelectorAll(".modal, .modal-overlay, .modal-backdrop, .login-backdrop").forEach((modal) => {
      if (!modal.hasAttribute("role")) modal.setAttribute("role", "dialog");
      if (!modal.hasAttribute("aria-modal")) modal.setAttribute("aria-modal", "true");
      const open = modal.classList.contains("open") || modal.classList.contains("show");
      modal.setAttribute("aria-hidden", String(!open));
    });
  }

  function enhanceMessageActions(root = document) {
    const icons = {
      "一键复制": '<rect x="8" y="8" width="11" height="11" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
      "回复": '<path d="m9 17-5-5 5-5"/><path d="M4 12h9a7 7 0 0 1 7 7"/>',
      "导出 PDF": '<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v5h5"/><path d="M10 16h4M12 11v5m-2-2 2 2 2-2"/>',
    };
    root.querySelectorAll(".msg-actions button").forEach((button) => {
      if (button.classList.contains("msg-icon-action") && button.querySelector("svg")) return;
      const label = button.getAttribute("aria-label") || button.textContent.trim();
      if (!icons[label]) return;
      button.classList.add("msg-icon-action");
      button.setAttribute("aria-label", label);
      button.dataset.tooltip = label;
      button.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${icons[label]}</svg>`;
    });
  }

  function bootstrap() {
    syncNavigation();
    setMobileNavigation(false);
    enhanceTables();
    enhanceDialogs();
    enhanceMessageActions();

    document.addEventListener("click", (event) => {
      const mobileTrigger = event.target.closest(".ui-mobile-nav-trigger");
      if (mobileTrigger) {
        setMobileNavigation(true);
        return;
      }

      const mobileClose = event.target.closest(".ui-nav__mobile-close, .ui-nav__backdrop");
      if (mobileClose) {
        setMobileNavigation(false, true);
        return;
      }

      const mobileNavItem = event.target.closest(".ui-nav__item");
      if (mobileNavItem && !DESKTOP_QUERY.matches) {
        setMobileNavigation(false);
      }

      const navToggle = event.target.closest(".ui-nav__toggle");
      if (navToggle) {
        const expanded = document.body.dataset.nav !== "expanded";
        try {
          localStorage.setItem(NAV_KEY, expanded ? "1" : "0");
        } catch (_) {}
        document.cookie = `${NAV_KEY}=${expanded ? "1" : "0"}; Path=/; Max-Age=31536000; SameSite=Lax`;
        syncNavigation(expanded);
        return;
      }

    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && document.body.dataset.mobileNav === "open") {
        setMobileNavigation(false, true);
      }
    });

    DESKTOP_QUERY.addEventListener("change", () => {
      setMobileNavigation(false);
      syncNavigation();
    });

    const observer = new MutationObserver((records) => {
      let tableChanged = false;
      let dialogChanged = false;
      let messagesChanged = false;
      records.forEach((record) => {
        if (record.type === "childList") {
          tableChanged = true;
          messagesChanged = true;
        }
        if (record.type === "attributes") {
          dialogChanged = true;
        }
      });
      if (tableChanged) enhanceTables();
      if (dialogChanged) enhanceDialogs();
      if (messagesChanged) enhanceMessageActions();
    });
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["class"],
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap, { once: true });
  } else {
    bootstrap();
  }
})();
