// The reader's explicit theme choice, kept in a cookie so the server renders the right `data-theme` and the
// page never flashes the wrong theme. No cookie means "follow the system".

export const THEME_COOKIE = "sherlog-theme";
export type ThemeChoice = "system" | "light" | "dark";

export function themeFromCookie(value: string | undefined): ThemeChoice {
  return value === "light" || value === "dark" ? value : "system";
}
