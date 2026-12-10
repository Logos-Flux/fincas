import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

const THEMES = ["solar-industrial", "sakura", "issue-tracker"];
const ROUTES = ["/", "/products/1", "/cart", "/design-specs"];

for (const theme of THEMES) {
  for (const route of ROUTES) {
    test(`${route} has no contrast violations in ${theme}`, async ({
      page,
    }) => {
      await page.addInitScript(
        (id) => localStorage.setItem("golden_theme", id),
        theme,
      );
      await page.goto(route);
      await expect(page.locator("#theme-css")).toHaveAttribute(
        "data-theme",
        theme,
      );
      await page.waitForFunction(() => {
        const style = document.getElementById(
          "theme-css",
        ) as HTMLStyleElement;
        const rule = style.sheet?.cssRules[0];
        return (
          rule instanceof CSSImportRule &&
          (rule.styleSheet?.cssRules.length ?? 0) > 0 &&
          getComputedStyle(document.documentElement)
            .getPropertyValue("--color-t-text")
            .trim() !== ""
        );
      });
      await page.evaluate(() =>
        Promise.all(
          document
            .getAnimations()
            .filter((animation) => animation instanceof CSSTransition)
            .map((animation) => animation.finished.catch(() => undefined)),
        ),
      );

      const results = await new AxeBuilder({ page })
        .withRules(["color-contrast"])
        .analyze();
      const violations = results.violations.map((violation) => ({
        id: violation.id,
        nodes: violation.nodes.map((node) => ({
          target: node.target,
          summary: node.failureSummary,
        })),
      }));
      expect(violations).toEqual([]);
    });
  }
}
