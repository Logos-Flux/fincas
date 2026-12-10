import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { FEATURED_THEMES } from "../../src/lib/themes";

function luminance(hex: string): number {
  const channels = hex
    .slice(1)
    .match(/.{2}/g)!
    .map((channel) => parseInt(channel, 16) / 255)
    .map((channel) =>
      channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4,
    );
  return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
}

describe("FEATURED_THEMES", () => {
  it("matches each skin's accent and background", () => {
    for (const theme of FEATURED_THEMES) {
      const css = readFileSync(
        new URL(`../../public/themes/${theme.id}.css`, import.meta.url),
        "utf8",
      );
      const accent = css.match(/--color-t-accent:\s*([^;]+);/)?.[1];
      const onAccent = css.match(/--color-t-on-accent:\s*([^;]+);/)?.[1];
      const background = css.match(/--color-t-deep:\s*([^;]+);/)?.[1];

      expect({ id: theme.id, accent, onAccent, background }).toEqual({
        id: theme.id,
        accent: theme.accent,
        onAccent: theme.onAccent,
        background: theme.background,
      });
      expect(theme.isDark, theme.id).toBe(luminance(theme.background) < 0.5);
    }
  });
});
