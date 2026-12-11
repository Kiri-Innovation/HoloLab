import { useState } from "react";

/** Persist explicit dock choices without writing a default into old sessions. */
export function useDockPreference<T extends string>(key: string, choices: readonly T[], fallback: T) {
  const [value, setValue] = useState(() => {
    try {
      const stored = window.localStorage.getItem(key);
      return choices.find(choice => choice === stored) ?? fallback;
    } catch {
      return fallback;
    }
  });
  const choose = (next: T) => {
    setValue(next);
    try {
      window.localStorage.setItem(key, next);
    } catch {
      // The dock still works when storage is unavailable.
    }
  };
  return [value, choose] as const;
}
