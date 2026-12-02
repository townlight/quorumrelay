/* Synthetic test fixture. No third-party content. */
(function (global) {
  "use strict";
  var InPlayer = { paywall: null, version: "synthetic-1" };
  function createPlayer(container, options) {
    return {
      container: container,
      options: options || {},
      state: "ready",
      play: function () { this.state = "playing"; },
      pause: function () { this.state = "paused"; }
    };
  }
  InPlayer.create = createPlayer;
  global.InPlayer = InPlayer;
})(typeof window !== "undefined" ? window : this);
