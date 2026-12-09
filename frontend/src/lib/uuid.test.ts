import assert from "node:assert/strict";
import test from "node:test";

import { newUuid } from "./uuid.ts";

const V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

test("newUuid 用浏览器原生实现", () => {
  const uuid = newUuid();
  assert.match(uuid, V4);
});

test("非安全上下文（crypto.randomUUID 不存在）也能生成合法 UUID", () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "crypto");
  try {
    Object.defineProperty(globalThis, "crypto", {
      configurable: true,
      value: { getRandomValues: undefined },
    });
    const uuid = newUuid();
    assert.match(uuid, V4);
  } finally {
    if (original) Object.defineProperty(globalThis, "crypto", original);
  }
});

test("连 getRandomValues 都没有时退化到 Math.random 仍然合法", () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "crypto");
  try {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: undefined });
    const values = new Set(Array.from({ length: 20 }, () => newUuid()));
    assert.equal(values.size, 20);
    for (const uuid of values) assert.match(uuid, V4);
  } finally {
    if (original) Object.defineProperty(globalThis, "crypto", original);
  }
});
