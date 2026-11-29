"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {within, sameTerrain} = require("../middleware/dashboard-placeables.js");

test("placeable points must be inside the game-reported terrain", () => {
  const bounds = [0, 0, 12800, 12800];
  assert.ok(within(bounds, 4893, 8000));
  assert.ok(!within(bounds, -1, 8000));
  assert.ok(!within(bounds, 12800, 8000));
  assert.ok(!within(bounds, 4893, NaN));
  assert.ok(!within([], 4893, 8000));
});

test("a drag or map pick needs matching calibration and an active game geometry", () => {
  const view = {ready: true, calibrated: true, terrainId: "everon", span: 12800};
  const catalog = {map_id: "everon", bounds: [0, 0, 12800, 12800]};
  assert.ok(sameTerrain(view, catalog));
  assert.ok(!sameTerrain({...view, ready: false}, catalog));
  assert.ok(!sameTerrain({...view, terrainId: "arland"}, catalog));
  assert.ok(!sameTerrain({...view, span: 18000}, catalog));
  assert.ok(!sameTerrain(view, {...catalog, bounds: [100, 0, 12800, 12800]}));
});
