// Shared behaviour for every page. No inline scripts anywhere, so the
// Content-Security-Policy can stay strict (script-src 'self').
(() => {
  "use strict";

  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";

  // --- htmx: send the CSRF token with every request -------------------------
  document.addEventListener("htmx:config:request", (event) => {
    const headers = event.detail?.ctx?.request?.headers;
    if (headers && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  });

  // --- Toasts ---------------------------------------------------------------
  // Server side: `hx_toast_headers("Saved")` (app/core/htmx.py) sends
  // HX-Trigger: {"show-toast": {...}}. Client side: window.showToast("Hi").
  const region = document.getElementById("toast-region");
  function showToast(message, type = "success") {
    if (!region || !message) return;
    const toast = document.createElement("div");
    toast.className = `toast toast-${type}`;
    toast.setAttribute("role", type === "error" ? "alert" : "status");
    toast.textContent = message;
    region.appendChild(toast);
    setTimeout(() => toast.remove(), 4500);
  }
  window.showToast = showToast;
  document.addEventListener("show-toast", (event) => {
    const detail = event.detail || {};
    showToast(detail.value, detail.type || "success");
  });
  document.addEventListener("htmx:error", () => {
    showToast("Something went wrong. Please try again.", "error");
  });

  // --- Confirmation dialog --------------------------------------------------
  // Usage: window.confirmDialog({title, description, confirmLabel, tone}).then(ok => ...)
  // Or declaratively on any form: <form data-confirm="Sign out?" data-confirm-description="...">
  const dialog = document.getElementById("confirm-dialog");
  function confirmDialog({ title, description = "", confirmLabel = "Confirm", tone = "dark" }) {
    if (!dialog || typeof dialog.showModal !== "function") {
      return Promise.resolve(window.confirm(title));
    }
    dialog.querySelector("[data-dialog-title]").textContent = title;
    dialog.querySelector("[data-dialog-description]").textContent = description;
    const confirmButton = dialog.querySelector("[data-dialog-confirm]");
    confirmButton.textContent = confirmLabel;
    confirmButton.className = `btn ${tone === "danger" ? "btn-danger-solid" : "btn-dark"} flex-1`;
    dialog.showModal();
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    });
  }
  window.confirmDialog = confirmDialog;

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.dataset.confirm || form.dataset.confirmed) return;
    event.preventDefault();
    const ok = await confirmDialog({
      title: form.dataset.confirm,
      description: form.dataset.confirmDescription || "",
      confirmLabel: form.dataset.confirmLabel || "Confirm",
      tone: form.dataset.confirmTone || "dark",
    });
    if (ok) {
      form.dataset.confirmed = "true";
      form.requestSubmit();
    }
  });

  // --- Mobile sidebar -------------------------------------------------------
  const sidebar = document.getElementById("sidebar");
  const backdrop = document.getElementById("sidebar-backdrop");
  const toggles = document.querySelectorAll("[data-sidebar-toggle]");
  function setSidebar(open) {
    if (!sidebar) return;
    sidebar.dataset.open = String(open);
    if (backdrop) backdrop.hidden = !open;
    toggles.forEach((button) => button.setAttribute("aria-expanded", String(open)));
  }
  toggles.forEach((button) => button.addEventListener("click", () => setSidebar(sidebar?.dataset.open !== "true")));
  backdrop?.addEventListener("click", () => setSidebar(false));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && sidebar?.dataset.open === "true") setSidebar(false);
  });
})();
