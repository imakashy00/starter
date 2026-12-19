// Account page: Paddle checkout + subscription actions (pause, resume,
// cancel, undo cancel, switch monthly <-> yearly).
// State is only ever changed by the server; the page reloads to show it.
(() => {
  "use strict";
  const config = JSON.parse(document.getElementById("billing-config").textContent);
  const status = document.getElementById("billing-status");
  const buttons = Array.from(document.querySelectorAll("[data-billing-action], [data-buy-plan], [data-change-plan]"));
  let busy = false;
  let paddleReady = false;
  let checkoutCompleted = false;

  function announce(message, error = false) {
    status.textContent = message;
    status.className = `text-sm ${error ? "text-red" : "text-gray-600"}`;
    status.setAttribute("role", error ? "alert" : "status");
    if (error) status.focus();
  }

  function setBusy(value) {
    busy = value;
    buttons.forEach((button) => {
      button.disabled = value || (button.hasAttribute("data-buy-plan") && !config.checkoutEnabled);
    });
    document.getElementById("page-account").setAttribute("aria-busy", String(value));
  }

  async function post(path, body) {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": config.csrfToken },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || response.redirected) {
      throw new Error(typeof data.detail === "string" ? data.detail : "Billing request failed. Reload the page and try again.");
    }
    return data;
  }

  // After payment, wait for Paddle's signed webhook (not the browser event)
  // to activate the subscription, then reload to show the real state.
  async function waitForConfirmation() {
    const deadline = Date.now() + 90000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      try {
        const response = await fetch("/billing/status", { credentials: "same-origin", cache: "no-store" });
        if (response.ok) {
          const state = await response.json();
          if (state.has_subscription && state.status !== "canceled") {
            announce("Payment confirmed. Loading your subscription…");
            window.location.reload();
            return;
          }
        }
      } catch (_) {
        // Network blip: keep waiting until the deadline.
      }
    }
    announce("Payment received. Confirmation is taking longer than usual; refresh in a minute. You won't be charged twice.");
  }

  function initializePaddle() {
    if (!config.checkoutEnabled || !window.Paddle) return;
    try {
      if (config.paddleEnvironment === "sandbox") Paddle.Environment.set("sandbox");
      else if (config.paddleEnvironment !== "production") throw new Error("Invalid billing environment");
      Paddle.Initialize({
        token: config.paddleClientToken,
        eventCallback(event) {
          if (event.name === "checkout.completed") {
            checkoutCompleted = true;
            announce("Checkout completed. Confirming your subscription…");
            setBusy(true);
            waitForConfirmation();
          } else if (event.name === "checkout.closed") {
            setBusy(checkoutCompleted);
          } else if (event.name === "checkout.payment.failed" || event.name === "checkout.error") {
            announce("Checkout could not complete. Check your payment details or close checkout to try again.", true);
          }
        },
      });
      paddleReady = true;
    } catch (_) {
      announce("Checkout is temporarily unavailable. Please refresh or contact support.", true);
    }
  }

  const confirmations = {
    pause: ["Pause subscription?", "Pausing takes effect immediately and removes access until you resume. Your data is not deleted.", "Pause", "dark"],
    resume: [
      "Resume subscription?",
      "Resuming starts a new billing period, and your saved payment method may be charged immediately (plus applicable taxes).",
      "Resume",
      "dark",
    ],
    cancel: [
      "Cancel subscription?",
      config.subscriptionStatus === "paused"
        ? "Your paused subscription will be canceled immediately. Your data is not deleted."
        : "Your subscription will end at the end of the current billing period. You keep access until then.",
      "Cancel subscription",
      "danger",
    ],
    "cancel/undo": ["Keep your subscription?", "Remove the scheduled cancellation and continue billing as before.", "Keep subscription", "dark"],
  };

  async function run(action, path, body) {
    setBusy(true);
    announce("Updating subscription…");
    try {
      const result = await post(path, body);
      announce(result.message || "Done.");
      window.location.assign("/account");
    } catch (error) {
      setBusy(false);
      announce(error.message, true);
    }
  }

  async function buy(plan) {
    if (!paddleReady) {
      announce("Checkout could not load. Please refresh or check your connection.", true);
      return;
    }
    setBusy(true);
    announce("Preparing secure checkout…");
    try {
      const data = await post("/billing/checkout", { plan });
      Paddle.Checkout.open({ transactionId: data.transaction_id, settings: { displayMode: "overlay", allowLogout: false } });
      announce("Review the price and terms in checkout before paying.");
    } catch (error) {
      setBusy(false);
      announce(error.message, true);
    }
  }

  async function changePlan(plan) {
    setBusy(true);
    announce("Calculating the price difference…");
    let preview;
    try {
      preview = await post("/billing/change-plan/preview", { plan });
    } catch (error) {
      setBusy(false);
      announce(error.message, true);
      return;
    }
    setBusy(false);
    announce("");
    const description =
      preview.action === "charge"
        ? `You'll be charged ${preview.amount_display} now for the prorated difference, then billed ${plan}.`
        : `You'll receive a credit of ${preview.amount_display}, then be billed ${plan}.`;
    const ok = await window.confirmDialog({ title: `Switch to ${plan} billing?`, description, confirmLabel: "Switch plan" });
    if (ok) await run("change-plan", "/billing/change-plan", { plan });
  }

  buttons.forEach((button) =>
    button.addEventListener("click", async () => {
      if (busy) return;
      if (button.dataset.buyPlan) return buy(button.dataset.buyPlan);
      if (button.dataset.changePlan) return changePlan(button.dataset.changePlan);
      const action = button.dataset.billingAction;
      const [title, description, confirmLabel, tone] = confirmations[action];
      const ok = await window.confirmDialog({ title, description, confirmLabel, tone });
      if (!ok) return;
      const body = action === "resume" ? { on_resume: "start_new_billing_period" } : undefined;
      await run(action, `/billing/${action}`, body);
    }),
  );
  initializePaddle();
})();
