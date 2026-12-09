// A JSON integer token outside the safe JS range travels through the editor
// as decimal text. Match whole strings and number tokens so quoted text,
// fractions and exponent notation keep their ordinary JSON meaning.
const jsonToken = /"(?:[^"\\]|\\[\s\S])*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
const decimal = /^-?(?:0|[1-9]\d*)(?![\s\S])/;
const maxSafeInteger = (1n << 53n) - 1n;
const minInt64 = -(1n << 63n);
const maxInt64 = (1n << 63n) - 1n;

export function parseExactJSON(text: string): unknown {
  return JSON.parse(text.replace(jsonToken, token => {
    if (token.length < 16 || !decimal.test(token)) return token;
    const digits = token.startsWith('-') ? token.slice(1) : token;
    const unsafe = digits.length > 16 || (digits.length === 16 && digits > '9007199254740991');
    return unsafe ? '"' + token + '"' : token;
  }));
}

export async function readExactJSON<T>(response: Response): Promise<T> {
  return parseExactJSON(await response.text()) as T;
}

function decimalInt64(value: string): bigint | undefined {
  if (value.length > 20 || !decimal.test(value)) return undefined;
  const integer = BigInt(value);
  return integer >= minInt64 && integer <= maxInt64 ? integer : undefined;
}

export function int64Value(value: unknown): bigint | undefined {
  if (typeof value === 'number' && Number.isSafeInteger(value)) return BigInt(value);
  if (typeof value !== 'string') return undefined;
  const integer = decimalInt64(value);
  return integer !== undefined && (integer < -maxSafeInteger || integer > maxSafeInteger) ? integer : undefined;
}

export function integerInputValue(text: string): string | number {
  const integer = decimalInt64(text);
  if (integer === undefined) return text;
  return integer >= -maxSafeInteger && integer <= maxSafeInteger ? Number(integer) : integer.toString();
}
