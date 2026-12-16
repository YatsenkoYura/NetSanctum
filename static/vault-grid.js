/* Vault masonry: where every card goes.
 *
 * A pure function, so it can be tested without a page. Cards come in DOM order;
 * each goes into the shortest column, a wide one into the lowest pair of
 * neighbouring columns. `heights` are pixels, `wide` says which cards want two
 * columns. Returns one { column, row, width, rows } per card (1-based grid lines).
 */
(function (root) {
  'use strict';

  function vaultPlaceCards(heights, wide, columns, rowHeight, rowGap) {
    var filled = [];
    for (var i = 0; i < columns; i++) filled.push(1);
    return heights.map(function (height, index) {
      var width = wide[index] && columns > 1 ? 2 : 1;
      var rows = Math.max(1, Math.ceil((height + rowGap) / (rowHeight + rowGap)));
      var column = 0;
      var top = Infinity;
      for (var c = 0; c + width <= columns; c++) {
        var level = Math.max.apply(null, filled.slice(c, c + width));
        if (level < top) { top = level; column = c; }
      }
      for (var k = column; k < column + width; k++) filled[k] = top + rows;
      return { column: column + 1, row: top, width: width, rows: rows };
    });
  }

  if (typeof module !== 'undefined' && module.exports) module.exports = { vaultPlaceCards: vaultPlaceCards };
  else root.vaultPlaceCards = vaultPlaceCards;
})(typeof window !== 'undefined' ? window : this);
