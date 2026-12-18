/* Review screen behaviour. Everything here is convenience; the server validates all of it. */
(function () {
  "use strict";

  function setConditionEnabled(row, enabled) {
    var fieldset = row.querySelector("[data-condition]");
    if (!fieldset) return;
    fieldset.disabled = !enabled;
    if (!enabled) {
      fieldset.querySelectorAll("input").forEach(function (input) { input.checked = false; });
    }
  }

  // Swap: one asset cannot be issued and taken back at the same time.
  function syncCounterpart(checkbox) {
    var form = checkbox.closest("form[data-review='SWAP']");
    if (!form) return;
    var other = checkbox.dataset.pick === "out" ? "in" : "out";
    form.querySelectorAll("input[data-pick='" + other + "'][value='" + checkbox.value + "']")
      .forEach(function (counterpart) {
        counterpart.disabled = checkbox.checked;
        if (checkbox.checked) {
          counterpart.checked = false;
          setConditionEnabled(counterpart.closest(".asset"), false);
        }
      });
  }

  document.addEventListener("change", function (event) {
    var target = event.target;
    if (target.matches("input[data-pick]")) {
      if (target.dataset.pick === "in") setConditionEnabled(target.closest(".asset"), target.checked);
      syncCounterpart(target);
    }
    if (target.matches("[data-return-status] input")) {
      setConditionEnabled(target.closest(".asset"), target.value === "RETURNED" && target.checked);
    }
  });

  document.addEventListener("click", function (event) {
    var all = event.target.closest("[data-all-returned]");
    if (all) {
      document.querySelectorAll("[data-return-status] input[value='RETURNED']").forEach(function (radio) {
        radio.checked = true;
        setConditionEnabled(radio.closest(".asset"), true);
      });
      return;
    }
    // Swap: move a search hit into the take-back list.
    var add = event.target.closest("[data-add-asset]");
    if (add) {
      var row = add.closest(".asset");
      var list = document.getElementById("take-back-list");
      var existing = Array.prototype.find.call(list.children, function (item) {
        return item.dataset.asset === row.dataset.asset;
      });
      var checkbox;
      if (existing) {
        row.remove();
        checkbox = existing.querySelector("input[data-pick='in']");
        existing.scrollIntoView({ block: "center" });
      } else {
        add.remove();
        list.appendChild(row);
        checkbox = row.querySelector("input[data-pick='in']");
      }
      if (checkbox && !checkbox.disabled) {
        checkbox.checked = true;
        checkbox.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
  });

  // Initial state for swap rows rendered by the server.
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("form[data-review='SWAP'] input[data-pick]:checked").forEach(syncCounterpart);
  });

  // No double submits on slow connections.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (event.defaultPrevented) return; // e.g. the signature check stopped this attempt
    if (form.dataset.submitted) { event.preventDefault(); return; }
    if (form.hasAttribute("hx-post")) return;
    form.dataset.submitted = "1";
    window.setTimeout(function () { delete form.dataset.submitted; }, 8000);
  });
})();
