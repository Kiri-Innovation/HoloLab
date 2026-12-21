/** Lightweight, dependency-free Python tokenizer for CodeEditor syntax highlighting. */

export type PythonTokenKind =
  | "plain"
  | "keyword"
  | "boolean"
  | "number"
  | "string"
  | "comment"
  | "operator"
  | "punctuation"
  | "identifier";

export interface PythonToken {
  kind: PythonTokenKind;
  text: string;
}

const BOOLEANS = new Set(["True", "False", "None"]);

const KEYWORDS = new Set([
  "and", "or", "not", "in", "is",
  "if", "elif", "else", "for", "while", "break", "continue", "pass",
  "def", "return", "yield", "lambda", "class",
  "import", "from", "as",
  "try", "except", "finally", "raise", "with", "assert",
  "del", "global", "nonlocal", "async", "await",
]);

const TWO_CHAR_OPS = new Set([
  "==", "!=", "<=", ">=", "//", "**", "->", ":=", "+=", "-=", "*=", "/=", "%=", "<<", ">>",
]);

const ONE_CHAR_OPS = new Set(["+", "-", "*", "/", "%", "<", ">", "=", "&", "|", "^", "~", "@"]);
const PUNCTUATION = new Set(["(", ")", "[", "]", "{", "}", ",", ":", ".", ";"]);

function isIdentStart(ch: string): boolean {
  return (ch >= "a" && ch <= "z") || (ch >= "A" && ch <= "Z") || ch === "_";
}

function isIdentPart(ch: string): boolean {
  return isIdentStart(ch) || (ch >= "0" && ch <= "9");
}

function isDigit(ch: string): boolean {
  return ch >= "0" && ch <= "9";
}

export function tokenizePython(source: string): PythonToken[] {
  const tokens: PythonToken[] = [];
  const len = source.length;
  let i = 0;

  const push = (kind: PythonTokenKind, text: string) => {
    if (!text) return;
    const prev = tokens[tokens.length - 1];
    if (prev && prev.kind === kind) {
      prev.text += text;
    } else {
      tokens.push({ kind, text });
    }
  };

  while (i < len) {
    const ch = source[i];

    // Comment
    if (ch === "#") {
      let end = i + 1;
      while (end < len && source[end] !== "\n") end++;
      push("comment", source.slice(i, end));
      i = end;
      continue;
    }

    // String (with optional single/double prefix like r, f, b, u, rb, fr)
    let strPrefixEnd = i;
    while (
      strPrefixEnd < len &&
      strPrefixEnd - i < 2 &&
      "rRbBuUfF".includes(source[strPrefixEnd])
    ) {
      strPrefixEnd++;
    }
    const quoteChar = source[strPrefixEnd];
    if (quoteChar === "'" || quoteChar === '"') {
      const triple =
        source[strPrefixEnd + 1] === quoteChar && source[strPrefixEnd + 2] === quoteChar;
      const delimLen = triple ? 3 : 1;
      let end = strPrefixEnd + delimLen;
      while (end < len) {
        if (source[end] === "\\" && end + 1 < len) {
          end += 2;
          continue;
        }
        if (triple) {
          if (
            source[end] === quoteChar &&
            source[end + 1] === quoteChar &&
            source[end + 2] === quoteChar
          ) {
            end += 3;
            break;
          }
        } else if (source[end] === quoteChar) {
          end += 1;
          break;
        } else if (source[end] === "\n") {
          break;
        }
        end++;
      }
      push("string", source.slice(i, end));
      i = end;
      continue;
    }

    // Numbers
    if (isDigit(ch) || (ch === "." && i + 1 < len && isDigit(source[i + 1]))) {
      let end = i + 1;
      if (ch === "0" && end < len && "xXbBoO".includes(source[end])) {
        end++;
        while (end < len && /[0-9a-fA-F_]/.test(source[end])) end++;
      } else {
        while (end < len && (isDigit(source[end]) || source[end] === "_")) end++;
        if (end < len && source[end] === ".") {
          end++;
          while (end < len && (isDigit(source[end]) || source[end] === "_")) end++;
        }
        if (end < len && (source[end] === "e" || source[end] === "E")) {
          let expEnd = end + 1;
          if (expEnd < len && (source[expEnd] === "+" || source[expEnd] === "-")) expEnd++;
          if (expEnd < len && isDigit(source[expEnd])) {
            end = expEnd + 1;
            while (end < len && (isDigit(source[end]) || source[end] === "_")) end++;
          }
        }
      }
      push("number", source.slice(i, end));
      i = end;
      continue;
    }

    // Identifiers & keywords
    if (isIdentStart(ch)) {
      let end = i + 1;
      while (end < len && isIdentPart(source[end])) end++;
      const word = source.slice(i, end);
      if (BOOLEANS.has(word)) push("boolean", word);
      else if (KEYWORDS.has(word)) push("keyword", word);
      else push("identifier", word);
      i = end;
      continue;
    }

    // Operators
    if (i + 1 < len && TWO_CHAR_OPS.has(source.slice(i, i + 2))) {
      push("operator", source.slice(i, i + 2));
      i += 2;
      continue;
    }
    if (ONE_CHAR_OPS.has(ch)) {
      push("operator", ch);
      i += 1;
      continue;
    }

    // Punctuation
    if (PUNCTUATION.has(ch)) {
      push("punctuation", ch);
      i += 1;
      continue;
    }

    // Whitespace / other
    push("plain", ch);
    i += 1;
  }

  return tokens;
}
