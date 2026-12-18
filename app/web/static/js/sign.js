/* Signature mode: draw, clear, submit. The server validates the image and the point count again. */
(function () {
  "use strict";

  var MAX_WIDTH = 1600; // exported PNG stays well below the upload limit

  document.addEventListener("DOMContentLoaded", function () {
    var canvas = document.getElementById("signature-pad");
    var form = document.getElementById("sign-form");
    if (!canvas || !form || !window.SignaturePad) return;

    var pad = new window.SignaturePad(canvas, { penColor: "#16201d", minWidth: 1.2, maxWidth: 3.2 });
    var errorBox = document.getElementById("sign-error");
    var minPoints = parseInt(form.dataset.minPoints, 10) || 1;

    function resize() {
      var strokes = pad.toData();
      var cssWidth = canvas.offsetWidth;
      var ratio = Math.min(window.devicePixelRatio || 1, MAX_WIDTH / cssWidth);
      canvas.width = Math.round(cssWidth * ratio);
      canvas.height = Math.round(canvas.offsetHeight * ratio);
      canvas.getContext("2d").scale(ratio, ratio);
      pad.clear();
      pad.fromData(strokes); // keep what was drawn when the tablet is rotated
    }
    window.addEventListener("resize", resize);
    resize();

    function showError(message) {
      errorBox.textContent = message;
      errorBox.hidden = false;
      errorBox.scrollIntoView({ block: "center" });
    }

    pad.addEventListener("beginStroke", function () { errorBox.hidden = true; });

    document.getElementById("signature-clear").addEventListener("click", function () {
      pad.clear();
      errorBox.hidden = true;
    });

    form.addEventListener("submit", function (event) {
      var strokes = pad.toData();
      var points = strokes.reduce(function (sum, stroke) { return sum + stroke.points.length; }, 0);
      if (!document.getElementById("confirm").checked) {
        event.preventDefault();
        showError("Bitte die Bestätigung ankreuzen.");
        return;
      }
      if (pad.isEmpty() || points < minPoints) {
        event.preventDefault();
        showError(pad.isEmpty() ? "Bitte im Feld unterschreiben." : "Die Unterschrift ist zu kurz. Bitte noch einmal unterschreiben.");
        return;
      }
      document.getElementById("signature-data").value = pad.toDataURL("image/png");
      document.getElementById("signature-strokes").value = JSON.stringify(strokes);
    });

    // The back button must not lead out of signature mode (the server enforces the lock anyway).
    history.pushState(null, "", location.href);
    window.addEventListener("popstate", function () { history.pushState(null, "", location.href); });
  });
})();
