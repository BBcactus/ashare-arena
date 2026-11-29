import assert from "node:assert/strict";
import test from "node:test";
import { sourceFields } from "./agent-output-utils.ts";

test("source fields preserve both paths and distinguish their roles", () => {
  const source = "outputs/research/2026-11-27-研究.md";
  const content = "data/outputs/3/42/content.md";
  assert.deepEqual(sourceFields({ source_path: source, content_path: content }), [
    { key: "source_path", label: "来源路径", path: source },
    { key: "content_path", label: "正文落盘", path: content },
  ]);
});

test("inline output only shows its source path", () => {
  assert.deepEqual(sourceFields({ source_path: "outputs/note/note.md", content_path: null }), [
    { key: "source_path", label: "来源路径", path: "outputs/note/note.md" },
  ]);
});

test("disk output without a source only shows its content path", () => {
  assert.deepEqual(sourceFields({ source_path: null, content_path: "3/42/content.md" }), [
    { key: "content_path", label: "正文落盘", path: "3/42/content.md" },
  ]);
});

test("absent or empty paths produce no source fields", () => {
  assert.deepEqual(sourceFields({ source_path: null, content_path: null }), []);
  assert.deepEqual(sourceFields({ source_path: "", content_path: "" }), []);
});

test("long paths stay intact for the full-path title", () => {
  const path = `outputs/research/${"长路径".repeat(150)}.md`;
  assert.equal(sourceFields({ source_path: path, content_path: null })[0].path, path);
});
