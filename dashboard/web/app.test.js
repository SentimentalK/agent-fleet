"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const { pickDefaultMobileStatus } = require("./app.js");

test("planned opens first when needs_you is empty", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 3 }, undefined), "planned");
});

test("in_progress wins over waiting", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, in_progress: 2, waiting: 5 }, null), "in_progress");
});

test("waiting precedes planned", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, waiting: 5, planned: 9 }, ""), "waiting");
});

test("needs_you wins when it has items", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 2, planned: 30 }, undefined), "needs_you");
});

test("empty board falls back to needs_you", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, in_progress: 0, waiting: 0, planned: 0, done: 0 }, undefined), "needs_you");
});

test("stored explicit tab wins even when its column is empty", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 0 }, "done"), "done");
});
