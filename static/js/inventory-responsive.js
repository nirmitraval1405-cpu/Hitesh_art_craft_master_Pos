document.addEventListener("DOMContentLoaded", () => {
  const mobileQuery = window.matchMedia("(max-width: 767.98px)");
  const menus = Array.from(document.querySelectorAll(
    ".inventory-action-more, .products-toolbar-overflow, .catalog-action-menu",
  ));
  const filterPanels = Array.from(document.querySelectorAll(".inventory-filter-fields, .product-filter-fields"));

  const setResponsiveState = () => {
    menus.forEach((menu) => { menu.open = !mobileQuery.matches; });
    filterPanels.forEach((panel) => {
      panel.hidden = mobileQuery.matches;
      const toggle = document.querySelector(`[aria-controls="${panel.id}"]`);
      if (toggle) toggle.setAttribute("aria-expanded", String(!mobileQuery.matches));
    });
  };

  setResponsiveState();
  mobileQuery.addEventListener("change", setResponsiveState);

  document.querySelectorAll(".inventory-filter-toggle, .product-filter-toggle").forEach((toggle) => {
    toggle.addEventListener("click", () => {
      const panel = document.getElementById(toggle.getAttribute("aria-controls"));
      if (!panel) return;
      panel.hidden = !panel.hidden;
      toggle.setAttribute("aria-expanded", String(!panel.hidden));
    });
  });

  document.addEventListener("click", (event) => {
    menus.forEach((menu) => {
      if (mobileQuery.matches && menu.open && !menu.contains(event.target)) menu.open = false;
    });
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    menus.forEach((menu) => {
      if (menu.open) {
        menu.open = false;
        const summary = menu.querySelector("summary");
        if (summary) summary.focus();
      }
    });
  });
});
