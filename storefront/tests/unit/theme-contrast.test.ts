import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { expect, test } from "vitest";

const storefront = fileURLToPath(new URL("../..", import.meta.url));

test("all theme text and muted tokens pass WCAG AA on their surfaces", () => {
  const output = execFileSync(
    "python3",
    ["scripts/derive-theme-contrast-tokens.py", "--check"],
    { cwd: storefront, encoding: "utf8" },
  );
  expect(output).toContain(
    "75 theme palettes pass WCAG AA for text and muted tokens",
  );
});
