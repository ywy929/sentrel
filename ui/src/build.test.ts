// @vitest-environment node
import { build } from "vite";
import type { Rollup } from "vite";
import { FIXTURE_MARKERS } from "./preview/fixtures";

const root = decodeURIComponent(new URL("..", import.meta.url).pathname);

test("preview_not_in_build", async () => {
  // The production build, held in memory: same config as `vite build`, nothing written to ui/dist.
  const result = await build({ root, configFile: `${root}vite.config.ts`, logLevel: "silent", build: { write: false } });
  const output = (Array.isArray(result) ? result : [result as Rollup.RollupOutput]).flatMap((r) => r.output);
  const names = output.map((item) => item.fileName);
  expect(names).toContain("index.html");
  expect(names.filter((name) => /preview|fixture/i.test(name))).toEqual([]);
  const text = output.map((item) => (item.type === "chunk" ? item.code : String(item.source))).join("\n");
  expect(FIXTURE_MARKERS.length).toBeGreaterThan(0);
  for (const marker of FIXTURE_MARKERS) expect(text).not.toContain(marker);
}, 60_000);
