/**
 * 管理后台错误文案：技术错误转成管理员能判断的下一步。
 *
 * 只映射已有证据的几类（401/403/5xx/404/网络/非 JSON），不改权限判定或跳转；
 * 后端明确写了原因（例如校验失败）时原样保留，不吞成一句「操作失败」。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { adminErrorMessage } from "./admin-errors.ts";

function httpError(message: string, status: number) {
  return Object.assign(new Error(message), { status });
}

test("403 说清是权限问题，并给可执行的下一步", () => {
  const message = adminErrorMessage(httpError("无权限执行该操作", 403));
  assert.match(message, /没有这个操作的权限/);
  assert.match(message, /超级管理员|换有权限的账号/);
  assert.doesNotMatch(message, /HTTP|无权限执行该操作/);
});

test("401 提示重新登录，不改鉴权跳转", () => {
  assert.match(adminErrorMessage(httpError("未登录管理后台", 401)), /重新登录/);
});

test("5xx 和未包装的 HTTP 失败都说服务暂不可用", () => {
  assert.match(
    adminErrorMessage(httpError("请求失败：HTTP 502", 502)),
    /服务暂时不可用/
  );
  assert.match(adminErrorMessage(new Error("请求失败：HTTP 500")), /服务暂时不可用/);
});

test("网络失败与非 JSON 响应各自给出可操作提示", () => {
  assert.match(adminErrorMessage(new TypeError("Failed to fetch")), /检查网络/);
  assert.match(adminErrorMessage(new Error("响应不是合法 JSON")), /无法识别的内容/);
});

test("404 说明记录可能已删除", () => {
  assert.match(adminErrorMessage(httpError("not found", 404)), /可能已经被删除/);
});

test("后端已写清的业务错误原样透出，不覆盖成泛化文案", () => {
  assert.equal(
    adminErrorMessage(httpError("单票上限必须小于总仓上限", 400)),
    "单票上限必须小于总仓上限"
  );
});

test("未知错误给一句可重试的话，不泄漏空字符串", () => {
  assert.equal(adminErrorMessage(new Error("")), "操作没有完成，请稍后重试");
  assert.equal(adminErrorMessage(undefined), "操作没有完成，请稍后重试");
});
