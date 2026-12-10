"use client";

import { useState } from "react";

import { THEME_COOKIE, type ThemeChoice } from "@/lib/theme";

const CHOICES: { value: ThemeChoice; label: string }[] = [
  { value: "system", label: "System" },
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
];

export function ThemeSwitch({ initial }: { initial: ThemeChoice }) {
  const [choice, setChoice] = useState(initial);

  function choose(value: ThemeChoice) {
    setChoice(value);
    const root = document.documentElement;
    if (value === "system") {
      delete root.dataset["theme"];
      document.cookie = `${THEME_COOKIE}=; Path=/; Max-Age=0; SameSite=Lax`;
    } else {
      root.dataset["theme"] = value;
      document.cookie = `${THEME_COOKIE}=${value}; Path=/; Max-Age=31536000; SameSite=Lax`;
    }
  }

  return (
    <div className="theme" role="group" aria-label="Theme">
      {CHOICES.map((c) => (
        <button key={c.value} type="button" aria-pressed={choice === c.value} onClick={() => choose(c.value)}>
          {c.label}
        </button>
      ))}
    </div>
  );
}
