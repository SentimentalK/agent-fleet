"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const { pickDefaultMobileStatus } = require("./app.js");

test("planned opens first when needs_you is empty", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 3 }, undefined, false), "planned");
});

test("in_progress wins over waiting", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, in_progress: 2, waiting: 5 }, null, false), "in_progress");
});

test("waiting precedes planned", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, waiting: 5, planned: 9 }, "", false), "waiting");
});

test("needs_you wins when it has items", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 2, planned: 30 }, undefined, false), "needs_you");
});

test("empty board falls back to needs_you", () => {
  assert.equal(
    pickDefaultMobileStatus({ needs_you: 0, in_progress: 0, waiting: 0, planned: 0, done: 0 }, undefined, false),
    "needs_you",
  );
});

test("stored explicit tab wins even when its column is empty", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 0 }, "done", true), "done");
});

test("legacy payload without explicit marker does not pin its stored status", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 3 }, "needs_you", undefined), "planned");
});

test("legacy payload with explicit false does not pin its stored status", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30 }, "needs_you", false), "planned");
});

test("explicit tab outside the status order falls back to the first non-empty column", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, waiting: 4, planned: 30 }, "bogus", true), "waiting");
});

test("explicit unknown tab on an empty board still leaves an active tab", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 0 }, "bogus", true), "needs_you");
});
