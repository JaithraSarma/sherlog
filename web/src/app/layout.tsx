import type { Metadata, Viewport } from "next";
import { GeistMono } from "geist/font/mono";
import { GeistSans } from "geist/font/sans";
import { cookies } from "next/headers";
import Link from "next/link";
import type { ReactNode } from "react";

import { ThemeSwitch } from "@/components/ThemeSwitch";
import { THEME_COOKIE, themeFromCookie } from "@/lib/theme";

import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Sherlog", template: "%s | Sherlog" },
  description: "Investigation timelines: the verdict, the findings and every tool call behind them.",
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
};

export default async function RootLayout({ children }: { children: ReactNode }) {
  const theme = themeFromCookie((await cookies()).get(THEME_COOKIE)?.value);
  return (
    <html
      lang="en"
      className={`${GeistSans.variable} ${GeistMono.variable}`}
      {...(theme === "system" ? {} : { "data-theme": theme })}
    >
      <body>
        <a className="skip-link" href="#main">
          Skip to content
        </a>
        <header className="topbar">
          <div className="topbar-inner">
            <Link className="wordmark" href="/">
              Sherlog
            </Link>
            <ThemeSwitch initial={theme} />
          </div>
        </header>
        <main id="main">{children}</main>
      </body>
    </html>
  );
}
